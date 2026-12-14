"""人工交易理由 + 理由蒸馏（2026-12-15 用户「每条交易记录多加一条人工交易理由，
我可以通过跟微信机器人对话更新这个理由，后续能根据理由蒸馏，实现交易自进化」）。

三件事，本模块各管一段：

1. **存**：每笔实盘交易挂一条「人工交易理由」（`sa_trades.reason`，TEXT）。
   理由是**人**写的（微信里说一句就记上），不是模型猜的 —— 这是后面能蒸馏的前提。
   ⚠️ 不能复用现有 `note` 列：生产 310 笔里 174 笔已被自动备注占用，
   人工/自动混在一列就再也分不清哪些是「人说的」。

2. **配对**：只靠 `sa_trades` 算出每笔的**已实现盈亏**（FIFO），因为蒸馏光有
   「当时为什么买」没有「后来赚没赚」是学不到东西的。
   实盘只有卖出才有结果；买入未平的标「未平仓」，**不假装算过**。

3. **蒸馏**：把「理由 + 结果」喂给 LLM，提炼成可复用的教训，落 `sa_trade_lessons`。
   教训有状态（new → adopted/rejected），只有 **adopted** 才回注到 agent 的上下文
   —— 没被采纳的教训不该去影响以后的决策（否则等于让模型自己给自己发号施令）。

红线
----
- **只写不改成交事实**：本模块只碰 `reason` 列，**不回放账本**、不校验持股、
  不碰价/股数/方向 —— 那些是 `trade_amend` 的活。改理由和改成交事实必须分开。
- **理由原文不改写**：只做去空白/限长/去控制字符，**不"润色"用户的话** ——
  蒸馏要学的是人当时的真实判断，替他改词等于伪造样本。
- **不编结果**：没有真实配对就标「未平仓」，绝不拿浮盈当已实现。
- **不自动下单**：蒸馏产出的教训只是**建议层**，由用户决定要不要采纳。

本模块**不 import app**（app 一 import 就连库建表），纯逻辑可离线单测；
DB 访问用**延迟 import**（`from app import get_conn` 写在函数体内）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

# ---------------- DDL（幂等；app.py 启动时并进 init_db） ----------------

DDL = """
-- 人工交易理由（2026-12-15）。TEXT 不是 VARCHAR：理由会长，且要原样存。
ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS reason TEXT NOT NULL DEFAULT '';
-- 理由蒸馏出的教训。与模拟盘的 sa_paper_reflections 分开：
-- 那张表的 trade_id 指的是**模拟盘**单笔，语义不同，混在一起会算出错的胜率。
CREATE TABLE IF NOT EXISTS sa_trade_lessons (
    id           BIGSERIAL PRIMARY KEY,
    lesson_date  DATE NOT NULL DEFAULT CURRENT_DATE,
    scope        VARCHAR(16) NOT NULL DEFAULT 'general',  -- general | code
    code         VARCHAR(8)  NOT NULL DEFAULT '',
    side         VARCHAR(4)  NOT NULL DEFAULT '',          -- buy | sell | ''
    title        VARCHAR(160) NOT NULL DEFAULT '',
    pattern      TEXT NOT NULL DEFAULT '',   -- 观察到的模式（人话）
    rule         TEXT NOT NULL DEFAULT '',   -- 可执行的规则（下次怎么做）
    evidence     TEXT NOT NULL DEFAULT '',   -- 支撑它的那几笔的理由原文
    sample_count INTEGER NOT NULL DEFAULT 0,
    win_count    INTEGER NOT NULL DEFAULT 0,
    source       VARCHAR(16) NOT NULL DEFAULT 'distill',
    status       VARCHAR(16) NOT NULL DEFAULT 'new',  -- new | adopted | rejected
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_trade_lessons_status ON sa_trade_lessons (status, lesson_date DESC);
"""

MAX_REASON_CHARS = 1000

# 控制字符（除 \n \t）—— 微信/网页都可能塞进不可见字符，存进去会污染蒸馏。
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# ---------------- 理由清洗 ----------------

def normalize_reason(raw) -> tuple[str, str]:
    """清洗人工理由。返回 ``(理由, 错误)``；出错时理由为空串。

    **只清洗，不改写**：去首尾空白、压掉连续空行、去控制字符、限长。
    用户的原话要原样进蒸馏样本 —— 替他"润色"等于伪造训练数据。
    """
    text = _CTRL_RE.sub("", str(raw or ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # 连续空行压成一个（最多留两行），去掉首尾空行
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return "", "理由不能为空"
    if len(text) > MAX_REASON_CHARS:
        text = text[:MAX_REASON_CHARS] + "…"
    return text, ""


# ---------------- 目标笔匹配（微信里「给 386 补理由」/「给建滔那笔补理由」） ----------------

def pick_target(rows: list[dict], trade_id=None, code=None,
                side=None) -> tuple[dict | None, str]:
    """从候选交易里挑出「用户说的是哪一笔」。返回 ``(行, 提示/错误)``。

    **行是 None → 是错误；行不 None 但提示非空 → 是要转告用户的提醒。**
    调用方按 ``row is None`` 判断成败，提示原样转给用户。

    规则（用户 2026-12-15 裁决「id 或代码都能说，agent 自己判断」）：
      1. 给了 **id** → 精确命中；命中不了就如实说没有，**不猜**。
      2. 只给 **代码** → 取该代码**最近**一笔，并把「同代码还有别的笔」当**提醒**
         转告用户（不卡住 —— 他说的通常就是刚发生的那笔）；
         但**绝不默默贴错**：提醒里写清挑的是哪个 id。
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if not rows:
        return None, "没有可用的交易记录"
    if trade_id not in (None, "", 0):
        try:
            tid = int(trade_id)
        except (TypeError, ValueError):
            return None, "交易 id 不是数字：%r" % (trade_id,)
        for r in rows:
            if int(r.get("id") or 0) == tid:
                return r, ""
        return None, "没有 id=%d 这笔交易" % tid
    code = str(code or "").strip()
    if code:
        cand = [r for r in rows if str(r.get("code") or "").strip() == code]
        if side:
            s = str(side).strip().lower()
            cand2 = [r for r in cand if str(r.get("side") or "").lower() == s]
            if cand2:
                cand = cand2
        if not cand:
            return None, "没有代码 %s 的交易记录" % code
        if len(cand) == 1:
            return cand[0], ""
        # 同一天同一价同向 → 同一笔的重影，不算歧义
        cand = sorted(cand, key=lambda r: (str(r.get("trade_date") or ""),
                                          int(r.get("id") or 0)), reverse=True)
        newest = cand[0]
        dup = [r for r in cand[1:]
               if str(r.get("trade_date") or "")[:10] == str(newest.get("trade_date") or "")[:10]
               and str(r.get("side") or "") == str(newest.get("side") or "")
               and int(r.get("shares") or 0) == int(newest.get("shares") or 0)
               and float(r.get("price") or 0) == float(newest.get("price") or 0)]
        if len(cand) - len(dup) <= 1:
            return newest, ""
        return newest, ("代码 %s 有 %d 笔交易，已按**最近的一笔**（#%d）处理；"
                        "如果你指的是另一笔，把那个 id 告诉我。"
                        % (code, len(cand) - len(dup), int(newest.get("id") or 0)))
    return None, "没说清是哪一笔：给个交易 id 或股票代码"


# ---------------- FIFO 配对：算每笔的已实现盈亏 ----------------

def _f(r, key, default=None):
    v = r.get(key, default) if isinstance(r, dict) else default
    return default if v is None else v


def pair_trades(trades: list[dict]) -> dict:
    """FIFO 配对，算每笔的已实现盈亏。返回 ``{trade_id: {...}}``。

    口径（**只认已实现**）：
      - 买入：进未平仓队列；卖出：按 FIFO 消耗队列，卖出笔记已实现盈亏，
        对应的买入笔记"已实现"份额与盈亏（按比例摊）。
      - 买入未平仓 → ``closed=False``，**不给浮盈**（没有行情，凭什么算）。
      - 卖出超出持仓（历史数据里可能有）→ 该卖出笔标记 ``oversold=True``，
        只算能配上的部分，**不假装全平了**。
    """
    rows = [t for t in (trades or []) if isinstance(t, dict)]
    rows = sorted(rows, key=lambda r: (str(_f(r, "trade_date", "")),
                                       int(_f(r, "id", 0) or 0)))
    out: dict[int, dict] = {}
    open_by_code: dict[str, list] = {}
    for t in rows:
        tid = int(_f(t, "id", 0) or 0)
        code = str(_f(t, "code", ""))
        side = str(_f(t, "side", "")).lower()
        shares = int(_f(t, "shares", 0) or 0)
        price = float(_f(t, "price", 0) or 0)
        rec = {"id": tid, "code": code, "side": side, "shares": shares,
               "price": price, "trade_date": str(_f(t, "trade_date", "")),
               "closed": False, "realized_pct": None, "realized": 0.0,
               "oversold": False, "matched_shares": 0,
               # 买入笔的收益率按**配对份额**加权：一笔买入被分两次卖出时，
               # 收益率不能只看第一次卖出。_cost/_proceeds 是内部累加器。
               "_cost": 0.0, "_proceeds": 0.0}
        out[tid] = rec
        if side == "buy":
            open_by_code.setdefault(code, []).append(
                {"id": tid, "shares": shares, "price": price,
                 "cost": shares * price, "realized": 0.0})
        elif side == "sell":
            q = open_by_code.setdefault(code, [])
            remain = shares
            cost = 0.0
            while remain > 0 and q:
                lot = q[0]
                take = min(remain, int(lot["shares"]))
                if take <= 0:
                    q.pop(0)
                    continue
                lot_cost = lot["price"] * take
                cost += lot_cost
                lot["shares"] -= take
                lot["cost"] -= lot_cost
                lot["realized"] += (price - lot["price"]) * take
                buy_rec = out.get(lot["id"])
                if buy_rec is not None:
                    buy_rec["matched_shares"] += take
                    buy_rec["realized"] = lot["realized"]
                    buy_rec["closed"] = True
                    buy_rec["_cost"] += lot_cost
                    buy_rec["_proceeds"] += price * take
                    if buy_rec["_cost"] > 0:
                        buy_rec["realized_pct"] = round(
                            (buy_rec["_proceeds"] - buy_rec["_cost"])
                            / buy_rec["_cost"] * 100, 2)
                remain -= take
                if lot["shares"] <= 0:
                    q.pop(0)
            if remain > 0:
                rec["oversold"] = True
                rec["matched_shares"] = shares - remain
            matched = shares - max(0, remain)
            rec["matched_shares"] = matched
            if matched > 0 and cost > 0:
                rec["realized"] = (price * matched) - cost
                rec["realized_pct"] = round((price * matched - cost) / cost * 100, 2)
    return out


def build_samples(trades: list[dict], reason_field: str = "reason") -> list[dict]:
    """把「有理由的交易」组装成蒸馏样本：``{id, code, side, shares, price,
    trade_date, reason, closed, realized_pct, realized, oversold}``。

    **只取有理由的** —— 没写理由的交易对蒸馏没有样本价值，混进去只会稀释。
    """
    paired = pair_trades(trades)
    out = []
    for t in trades or []:
        if not isinstance(t, dict):
            continue
        reason = str(t.get(reason_field) or "").strip()
        if not reason:
            continue
        tid = int(t.get("id") or 0)
        p = paired.get(tid) or {}
        out.append({
            "id": tid,
            "code": str(t.get("code") or ""),
            "side": str(t.get("side") or ""),
            "shares": int(t.get("shares") or 0),
            "price": float(t.get("price") or 0),
            "trade_date": str(t.get("trade_date") or ""),
            "reason": reason,
            "closed": bool(p.get("closed")),
            "realized_pct": p.get("realized_pct"),
            "realized": round(float(p.get("realized") or 0.0), 2),
            "oversold": bool(p.get("oversold")),
        })
    out.sort(key=lambda s: str(s.get("trade_date") or ""))
    return out


# ---------------- 蒸馏 ----------------

DISTILL_SYSTEM = (
    "你在读一个散户的**实盘交易理由**，找出能复用的决策模式。\n"
    "这些理由都是本人手写的，句子里有口语、有情绪、有事后诸葛亮 —— 那正是真实决策的样子，\n"
    "不要替他把话说得更好听。只提炼**在他自己的样本里能对上**的模式。\n"
)

DISTILL_PROMPT = """以下是本人实盘交易的「人工理由」与配对结果（已实现盈亏）。

{body}

请提炼出 **最多 5 条**可复用的交易教训，输出**严格的 JSON 数组**，每个元素：
{{
  "title": "一句话概括这条教训（20 字以内）",
  "scope": "general 或 code",
  "code": "scope=code 时填股票代码，否则空串",
  "side": "buy 或 sell 或空串",
  "pattern": "观察到的模式：什么情况下他会这么做（人话，80 字以内）",
  "rule": "下次遇到类似情况该怎么做（祈使句，60 字以内）",
  "evidence": "支撑这条教训的 1~3 笔的交易 id 和理由原文摘录（200 字以内）",
  "sample_count": 支撑笔数,
  "win_count": 其中盈利的笔数（没配对结果的算 0）
}}

硬规矩：
1. **只输出 JSON 数组**，不要任何解释文字、不要 Markdown 代码块。
2. 样本不足就别硬凑 —— 可以返回空数组 []。
3. **不得编造**样本里没有的事实；不得引用不存在的 id。
4. 若样本里已实现盈亏普遍为负而理由普遍乐观，要如实指出「理由与结果背离」，
   这类教训比「赚钱心得」值钱。
"""


def build_distill_body(samples: list[dict], max_chars: int = 12000) -> str:
    """把样本拼成给模型看的正文。"""
    lines = []
    for s in samples or []:
        if s.get("closed") and s.get("realized_pct") is not None:
            res = "已实现 %+.2f%%" % float(s["realized_pct"])
        elif s.get("oversold"):
            res = "卖出超出持仓（数据异常，只按配上的部分算）"
        else:
            res = "未平仓（没有已实现结果）"
        lines.append(
            "#%s %s %s %s股 @%s | %s | 理由：%s" % (
                s.get("id"), s.get("code"), s.get("side"),
                s.get("shares"), s.get("price"), res, s.get("reason")))
    body = "\n".join(lines)
    if len(body) > max_chars:
        # 超长时**从后往前砍**（最近的样本更有参考价值），并如实标出砍了多少
        body = body[-max_chars:]
        body = "（前文因过长被截断，只保留最近部分）\n" + body
    return body


def build_distill_prompt(samples: list[dict], max_chars: int = 12000) -> str:
    return DISTILL_PROMPT.format(body=build_distill_body(samples, max_chars))


def parse_lessons(raw) -> list[dict]:
    """解析模型返回的教训数组。容错：容忍 ```json 包裹、前后废话、单个对象。

    校验失败的元素**丢掉**，不硬塞进去 —— 存了半条教训比不存更糟。
    """
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    data = None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        m = re.search(r"\[.*\]", text, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except (ValueError, TypeError):
                data = None
    if data is None:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:160]
        pattern = str(item.get("pattern") or "").strip()
        rule = str(item.get("rule") or "").strip()
        if not title or not pattern:
            continue
        scope = str(item.get("scope") or "general").strip().lower()
        if scope not in ("general", "code"):
            scope = "general"
        side = str(item.get("side") or "").strip().lower()
        if side not in ("buy", "sell"):
            side = ""
        code = str(item.get("code") or "").strip()[:8]
        if scope == "code" and not code:
            scope = "general"
        try:
            sample_count = max(0, int(item.get("sample_count") or 0))
        except (TypeError, ValueError):
            sample_count = 0
        try:
            win_count = max(0, int(item.get("win_count") or 0))
        except (TypeError, ValueError):
            win_count = 0
        out.append({
            "title": title, "scope": scope, "code": code, "side": side,
            "pattern": pattern[:500], "rule": rule[:300],
            "evidence": str(item.get("evidence") or "").strip()[:1000],
            "sample_count": sample_count, "win_count": min(win_count, sample_count),
        })
    return out[:5]


def lessons_for_prompt(rows: list[dict], limit: int = 12) -> str:
    """把**已采纳**的教训拼成注入 agent 上下文的一段话。

    只注入 ``status='adopted'`` 的 —— 没被采纳的教训不该影响决策。
    """
    picked = [r for r in (rows or []) if isinstance(r, dict)
              and str(r.get("status") or "").lower() == "adopted"]
    if not picked:
        return ""
    lines = []
    for r in picked[:max(1, int(limit or 12))]:
        scope = str(r.get("scope") or "general")
        tag = ("[%s%s]" % (r.get("code"), "/" + r.get("side") if r.get("side") else "")) \
            if scope == "code" else "[通用]"
        rule = str(r.get("rule") or r.get("pattern") or "").strip()
        if not rule:
            continue
        lines.append("%s %s" % (tag, rule))
    if not lines:
        return ""
    return ("【历史交易教训（本人自己定的，已采纳）】\n"
            + "\n".join(lines)
            + "\n（这些是他自己的教训，不是系统规定；用在你当前的判断里，冲突时以事实为准。）")


# ---------------- DB 访问（延迟 import，避免 import app 就起守护线程） ----------------

def _conn():
    from app import get_conn  # 延迟导入：app 一 import 就连库建表 + 起线程
    return get_conn()


def list_trades_with_reason(code: str = "", limit: int = 500) -> list[dict]:
    """取交易记录（含人工理由），最新的在前。"""
    sql = ("SELECT id, code, trade_date, side, shares, price, note, reason, img_name "
           "FROM sa_trades")
    args: list = []
    if code:
        sql += " WHERE code = %s"
        args.append(str(code).strip())
    sql += " ORDER BY trade_date DESC, id DESC LIMIT %s"
    args.append(max(1, min(int(limit or 500), 5000)))
    with _conn() as conn, conn.cursor() as cur:
        cur.execute(sql, tuple(args))
        rows = cur.fetchall()
    cols = ["id", "code", "trade_date", "side", "shares", "price", "note",
            "reason", "img_name"]
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        d["trade_date"] = d["trade_date"].strftime("%Y-%m-%d %H:%M:%S") \
            if isinstance(d["trade_date"], datetime) else str(d["trade_date"] or "")
        out.append(d)
    return out


def set_reason(trade_id: int, reason: str) -> dict:
    """写入人工理由。返回 ``{ok, trade_id, reason, before, error}``。

    **不重放账本**：改理由不影响份额/方向/时刻，所以不用校验持股、
    不用查重复、不触发盈亏重算。
    """
    text, err = normalize_reason(reason)
    if err:
        return {"ok": False, "error": err}
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT reason FROM sa_trades WHERE id = %s", (int(trade_id),))
        row = cur.fetchone()
        if not row:
            return {"ok": False, "error": "交易记录 #%s 不存在" % trade_id}
        before = str(row[0] or "")
        if before == text:
            return {"ok": True, "trade_id": int(trade_id), "reason": text,
                    "before": before, "unchanged": True}
        cur.execute("UPDATE sa_trades SET reason = %s WHERE id = %s",
                    (text, int(trade_id)))
        conn.commit()
    return {"ok": True, "trade_id": int(trade_id), "reason": text, "before": before}


def save_lessons(lessons: list[dict], source: str = "distill") -> int:
    """落蒸馏出的教训。返回写入行数。"""
    # lesson_date 显式写**本地日期**，不用库的 CURRENT_DATE 默认值：
    # 库在 UTC、服务器在 +08:00，凌晨跑的蒸馏会被打上「昨天」，
    # 定时器的「今天跑过没有」就判不上 → 同一个晚上可能反复跑、反复写库。
    today = datetime.now().strftime("%Y-%m-%d")
    rows = []
    for l in lessons or []:
        rows.append((l.get("scope", "general"), l.get("code", ""),
                     l.get("side", ""), l.get("title", ""),
                     l.get("pattern", ""), l.get("rule", ""),
                     l.get("evidence", ""), int(l.get("sample_count") or 0),
                     int(l.get("win_count") or 0), str(source or "distill")[:16],
                     today))
    if not rows:
        return 0
    with _conn() as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO sa_trade_lessons (scope, code, side, title, pattern, rule,"
            " evidence, sample_count, win_count, source, lesson_date)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", rows)
        conn.commit()
    return len(rows)


_LESSON_COLS = ["id", "lesson_date", "scope", "code", "side", "title", "pattern",
                "rule", "evidence", "sample_count", "win_count", "source", "status",
                "created_at"]


def list_lessons_conn(conn, status: str = "", limit: int = 50) -> list[dict]:
    """用**外部传入的连接**读教训。

    为什么要这个版本：wx_chat 那边有现成的 deps（含 get_conn），用它读就不必
    `from app import get_conn` —— 而 **import app 会连库建表 + 起守护线程**，
    单测里 import app 是明确禁止的（本模块 docstring 里也写了）。
    """
    sql = ("SELECT id, lesson_date, scope, code, side, title, pattern, rule,"
           " evidence, sample_count, win_count, source, status, created_at"
           " FROM sa_trade_lessons")
    args: list = []
    if status:
        sql += " WHERE status = %s"
        args.append(str(status).strip())
    sql += " ORDER BY lesson_date DESC, id DESC LIMIT %s"
    args.append(max(1, min(int(limit or 50), 500)))
    with conn.cursor() as cur:
        cur.execute(sql, tuple(args))
        rows = cur.fetchall()
    out = []
    for r in rows:
        d = dict(zip(_LESSON_COLS, r))
        for k in ("lesson_date", "created_at"):
            if isinstance(d.get(k), datetime):
                d[k] = d[k].strftime("%Y-%m-%d %H:%M:%S")
        out.append(d)
    return out


def list_lessons(status: str = "", limit: int = 50) -> list[dict]:
    with _conn() as conn:
        return list_lessons_conn(conn, status=status, limit=limit)


def set_lesson_status(lesson_id: int, status: str) -> dict:
    """采纳 / 否决一条教训。只有 adopted 会回注到 agent 上下文。"""
    st = str(status or "").strip().lower()
    if st not in ("new", "adopted", "rejected"):
        return {"ok": False, "error": "status 只能是 new / adopted / rejected"}
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE sa_trade_lessons SET status = %s, updated_at = now()"
                    " WHERE id = %s", (st, int(lesson_id)))
        if cur.rowcount == 0:
            return {"ok": False, "error": "教训 #%s 不存在" % lesson_id}
        conn.commit()
    return {"ok": True, "lesson_id": int(lesson_id), "status": st}


def distilled_today() -> bool:
    """今天是否已经蒸馏过（定时任务靠它避免重复跑）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM sa_trade_lessons WHERE lesson_date = %s",
                    (today,))
        row = cur.fetchone()
    return bool(row and int(row[0] or 0) > 0)


def distil_now(ask_fn=None, max_chars: int = 12000) -> dict:
    """跑一次蒸馏：取有理由的交易 → 组 prompt → 调 LLM → 解析 → 落库。

    ``ask_fn(prompt) -> str`` 注入，便于离线测试（不真调 LLM）。
    """
    trades = list_trades_with_reason(limit=1000)
    samples = build_samples(trades)
    if not samples:
        return {"ok": False, "skipped": True,
                "reason": "还没有人工理由，没有可蒸馏的样本",
                "samples": 0, "lessons": 0}
    if ask_fn is None:
        import llm_advisor

        def ask_fn(prompt):  # noqa: E306
            conf = llm_advisor.load_llm_conf()
            out = llm_advisor.ask(DISTILL_SYSTEM, prompt, conf=conf,
                                  task="standard")
            if isinstance(out, tuple):
                out = out[0]
            return str(out or "")
    prompt = build_distill_prompt(samples, max_chars=max_chars)
    try:
        raw = ask_fn(prompt)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "蒸馏调用失败：%s: %s"
                % (type(exc).__name__, exc), "samples": len(samples)}
    lessons = parse_lessons(raw)
    if not lessons:
        return {"ok": False, "samples": len(samples), "lessons": 0,
                "error": "模型没给出可解析的教训（可能样本不足）",
                "raw_head": str(raw or "")[:200]}
    n = save_lessons(lessons)
    return {"ok": True, "samples": len(samples), "lessons": n,
            "titles": [l.get("title") for l in lessons]}
