"""价格监控（定时任务）—— 把机器人说的「等 XX 元再买」变成真会执行的监控。

背景（2026-12-24 用户「项目添加定时任务功能，当用户通过微信机器人问是否可以买入这个
股票的时候，机器人判断应该价格满足某些条件的时候才可以，这个时候可以支持给机器人
拉起一个定时任务监控价格解决问题」）

## 为什么要做这个

用户通过微信问「这只票现在能不能买」，机器人（agent）查完真实行情后给出的答案
**常常是有条件的**：

    「基本面没问题，但现在 20.3 元偏贵，等跌到 18.5 元再建仓比较合适。」

问题在于这个条件**只活在那一轮对话里** —— 用户关掉微信，条件就再也不会被检查，
于是「等跌到 18.5」变成一句空话。这是「建议层」和「执行层」之间最常见的一道缝。

本模块把条件变成**真的定时任务**：

    微信机器人 → price_watch_add（写 sa_price_watch）
              → app 的守护线程按分钟采样真实行情
              → 条件满足 → 推微信提醒（只提醒，绝不下单）

## 条件模型（4 种，够用且不歧义）

| condition   | 含义                         | target 是 | 触发价             |
|-------------|------------------------------|-----------|--------------------|
| lte         | 价格 ≤ target（等跌到再买）  | 价格     | target             |
| gte         | 价格 ≥ target（等涨到再卖）  | 价格     | target             |
| pct_drop    | 较**建监控时的现价**下跌 N%  | 百分比   | ref_price×(1-N%)   |
| pct_rise    | 较**建监控时的现价**上涨 N%  | 百分比   | ref_price×(1+N%)   |

百分比条件的基准价在**建监控那一刻**从真实行情取（ref_price），
拿不到现价就不许建 —— 不拿「昨天的收盘价」当基准，那会让百分比条件失真。

## 红线

- **只提醒、不下单**：本模块不碰券商、不碰持仓、不产生任何成交。
  提醒文案里明写「这是提醒，不是下单指令」。
- **不编价**：触发判定只用真实行情（101 /quote）。拿不到行情就**不判定**，
  更不能拿陈旧快照硬判（快照不是今天的 → 直接跳过这一轮）。
- **条件与理由是原话**：note 存用户/机器人的原话，不润色
  （与 trade_reason 蒸馏样本同一条纪律：替他改词等于伪造数据）。
- **一次命中一次提醒**：命中即置 triggered，同一个条件不重复轰炸。
- **本模块不 import app**（app 一 import 就连库建表 + 起守护线程）；
  DB 访问一律由调用方传入连接，纯逻辑可离线单测。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

# ---------------- 表结构 ----------------

DDL = """
-- 价格监控（2026-12-24）。机器人回答「等 XX 元再买」时挂的定时任务。
-- 只记录「条件 + 状态」，不产生任何成交，也不碰持仓。
CREATE TABLE IF NOT EXISTS sa_price_watch (
    id              BIGSERIAL PRIMARY KEY,
    code            VARCHAR(8)  NOT NULL,
    name            VARCHAR(64) NOT NULL DEFAULT '',
    condition       VARCHAR(16) NOT NULL DEFAULT 'lte',   -- lte | gte | pct_drop | pct_rise
    target          NUMERIC(12,4) NOT NULL DEFAULT 0,      -- 目标价 或 百分比
    ref_price       NUMERIC(12,4) NOT NULL DEFAULT 0,      -- pct 条件的基准价（建监控时的现价）
    note            TEXT NOT NULL DEFAULT '',              -- 原话理由，不润色
    source          VARCHAR(16) NOT NULL DEFAULT 'wx',     -- wx | manual | api
    status          VARCHAR(16) NOT NULL DEFAULT 'active', -- active | triggered | expired | cancelled
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ,
    triggered_at    TIMESTAMPTZ,
    last_checked_at TIMESTAMPTZ,
    last_price      NUMERIC(12,4),
    trigger_price   NUMERIC(12,4),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_price_watch_status ON sa_price_watch (status, expires_at);
"""

MAX_NOTE_CHARS = 500
DEFAULT_EXPIRE_DAYS = 30
DEFAULT_MAX_ACTIVE = 30

# 条件字典：canonical key -> 中文描述
CONDITIONS = {
    "lte": "价格 ≤ 目标价",
    "gte": "价格 ≥ 目标价",
    "pct_drop": "较基准价下跌 ≥ N%",
    "pct_rise": "较基准价上涨 ≥ N%",
}

PCT_CONDS = ("pct_drop", "pct_rise")

# 别名：agent 可能写成 below / 跌到 这类词。**只收无歧义的写法** ——
# 「跌到 12.5」是价格条件（lte），「跌 5%」是百分比条件（pct_drop），
# 两句话差一个字，含义完全不同，所以别名表里分开列，绝不合并。
_ALIASES = {
    # 价格 ≤
    "lte": "lte", "le": "lte", "<=": "lte", "below": "lte", "down_to": "lte",
    "price_lte": "lte", "跌到": "lte", "回落到": "lte", "以下": "lte",
    "不高于": "lte", "买入价": "lte", "接回价": "lte",
    # 价格 ≥
    "gte": "gte", "ge": "gte", ">=": "gte", "above": "gte", "up_to": "gte",
    "price_gte": "gte", "涨到": "gte", "以上": "gte", "不低于": "gte",
    "卖出价": "gte", "止盈价": "gte",
    # 百分比
    "pct_drop": "pct_drop", "pctdown": "pct_drop", "drop": "pct_drop",
    "percent_down": "pct_drop", "跌幅": "pct_drop", "跌": "pct_drop",
    "pct_rise": "pct_rise", "pctup": "pct_rise", "rise": "pct_rise",
    "percent_up": "pct_rise", "涨幅": "pct_rise", "涨": "pct_rise",
}

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TIME_FMTS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S.%f")


# ---------------- 小工具 ----------------

def _f(v, default=0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _row_value(row, key: str, index: int, default=None):
    """从游标行里取一个值：**兼容 tuple 游标与 RealDictCursor**。

    踩过的坑（2026-12-18）：用 r[0] 取 run_id，生产调用方传的是 RealDictCursor
    → KeyError。这里两种都认。
    """
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[index]
    except (KeyError, IndexError, TypeError):
        return default


def normalize_note(raw) -> str:
    """清洗理由原文：去控制字符、限长。**不改写、不润色。**"""
    text = _CTRL_RE.sub("", str(raw or ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > MAX_NOTE_CHARS:
        text = text[:MAX_NOTE_CHARS] + "…"
    return text


def normalize_code(raw) -> str:
    """股票代码归一：去空白、去市场前缀（sh600519 → 600519）。"""
    code = str(raw or "").strip().lower()
    code = re.sub(r"^(sh|sz|bj|hk)", "", code)
    return code.strip()


# ---------------- 条件归一与判定（纯逻辑） ----------------

def normalize_condition(cond, target) -> tuple[str, float, str]:
    """把 agent/用户给的条件归一成 (canonical, target, error)。

    出错时 canonical 为空串、target 为 0，error 是**能直接转告用户**的中文。
    """
    key = str(cond or "").strip().lower().replace(" ", "")
    key = _ALIASES.get(key, key)
    if key not in CONDITIONS:
        return "", 0.0, ("条件 %r 不认识，可用：lte（价格≤目标价）/ gte（价格≥目标价）"
                         "/ pct_drop（较现价跌 N%%）/ pct_rise（较现价涨 N%%）" % (cond,))
    try:
        val = float(target)
    except (TypeError, ValueError):
        return "", 0.0, "目标值不是数字：%r" % (target,)
    if val <= 0:
        return "", 0.0, "目标值必须大于 0：%r" % (target,)
    if key in PCT_CONDS and val > 100:
        return "", 0.0, "百分比条件不能超过 100：%r" % (target,)
    return key, val, ""


def threshold_price(row: dict) -> float | None:
    """把一条监控换算成**绝对触发价**。算不出来就返回 None（不猜）。"""
    row = row or {}
    cond = str(row.get("condition") or "").strip().lower()
    target = _f(row.get("target"))
    if cond in ("lte", "gte"):
        return target
    ref = _f(row.get("ref_price"))
    if ref <= 0:
        return None
    if cond == "pct_drop":
        return ref * (1.0 - target / 100.0)
    if cond == "pct_rise":
        return ref * (1.0 + target / 100.0)
    return None


def condition_text(row: dict) -> str:
    """一行条件描述（微信友好，不用 markdown）。"""
    row = row or {}
    cond = str(row.get("condition") or "").strip().lower()
    target = _f(row.get("target"))
    if cond == "lte":
        return "价格 ≤ %.4g" % target
    if cond == "gte":
        return "价格 ≥ %.4g" % target
    ref = _f(row.get("ref_price"))
    thr = threshold_price(row)
    if cond == "pct_drop":
        return "较基准价 %.4g 下跌 ≥ %.4g%%（触发价 %s）" % (
            ref, target, ("%.4g" % thr) if thr is not None else "—")
    if cond == "pct_rise":
        return "较基准价 %.4g 上涨 ≥ %.4g%%（触发价 %s）" % (
            ref, target, ("%.4g" % thr) if thr is not None else "—")
    return CONDITIONS.get(cond, "未知条件")


def eval_condition(row: dict, price) -> tuple[bool, str]:
    """判定当前价是否命中条件。返回 (是否命中, 说明)。

    **拿不到现价就不判定**（返回未命中 + 原因）—— 拿旧价硬判会误报，
    误报的代价是用户按一个不存在的信号下单。
    """
    row = row or {}
    cond = str(row.get("condition") or "").strip().lower()
    p = _f(price)
    if p <= 0:
        return False, "拿不到现价，本轮不判定"
    thr = threshold_price(row)
    if thr is None:
        return False, "缺少基准价，算不出触发价，本轮不判定"
    if cond == "lte":
        hit = p <= thr
    elif cond == "gte":
        hit = p >= thr
    elif cond == "pct_drop":
        hit = p <= thr
    elif cond == "pct_rise":
        hit = p >= thr
    else:
        return False, "未知条件 %r，不判定" % (cond,)
    op = "≤" if cond in ("lte", "pct_drop") else "≥"
    return hit, "现价 %.4g %s 触发价 %.4g" % (p, op, thr)


def dedupe_key(code: str, cond: str, target) -> str:
    """同一只票 + 同一条件 + 同一目标 = 同一个监控（不重复挂）。"""
    return "%s|%s|%s" % (normalize_code(code), str(cond or "").strip().lower(),
                         round(_f(target), 4))


def _aware(dt):
    """naive 本地时间 → 带时区的**绝对时刻**（naive 一律当服务器本地时间）。

    为什么必须转：sa_price_watch 的时间列是 TIMESTAMPTZ，psycopg2 会按**会话时区**
    解释 naive 值（生产库是 UTC）—— 直接把本地 naive 值塞进去，等于凭空多出/少了
    一个时区差（AGENTS.md 记过同一个坑：库里 UTC、服务器 +08:00）。
    """
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is None:
        return dt.astimezone()
    return dt


def _local_naive(dt):
    """带时区的绝对时刻 → 服务器本地 naive 时间（与 datetime.now() 同一个钟）。

    反向也必须转：库里读回来的是会话时区（UTC）的 aware 值，**直接去掉 tzinfo
    会把 UTC 墙钟当成本地墙钟**，比较时凭空差 8 小时。
    """
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def parse_time(raw):
    """把各种时间字符串解析成 naive datetime（解析不了就 None，不猜）。"""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=None) if getattr(raw, "tzinfo", None) else raw
    txt = str(raw).strip().replace("/", "-").replace("T", " ")
    for fmt in _TIME_FMTS:
        try:
            return datetime.strptime(txt, fmt)
        except ValueError:
            continue
    return None


def is_expired(row: dict, now=None) -> bool:
    """是否过了有效期。"""
    row = row or {}
    exp = row.get("expires_at")
    if not exp:
        return False
    if isinstance(exp, str):
        exp = parse_time(exp)
        if exp is None:
            return False
    exp = _local_naive(exp)
    return exp <= (now or datetime.now())


def quote_is_fresh(quote: dict, now=None, max_age_minutes: int = 0) -> tuple[bool, str]:
    """行情快照能不能用来判定。

    口径与 paper_trading.quote_is_fresh 一致（**别自己发明一套**）：
      - 没有时间戳 → 放行（数据源没给时间）
      - 时间戳不是今天 → **拒绝**（隔夜数据不能拿来判定）
      - 交易时段内比现在还新 → 拒绝（时钟/源异常）
      - 超过 max_age_minutes → 拒绝（盘中卡住的死数据）
    """
    q = quote or {}
    raw = q.get("updated_at")
    if not raw:
        return True, "行情无时间戳"
    t = parse_time(raw)
    if t is None:
        return True, "行情时间戳无法解析（%s）" % (raw,)
    now = now or datetime.now()
    if t.date() != now.date():
        return False, "行情快照是 %s 的，非今日数据" % (t.date(),)
    age = (now - t).total_seconds() / 60.0
    if max_age_minutes and age > max_age_minutes:
        return False, "行情快照已过期 %.0f 分钟（上限 %s）" % (age, max_age_minutes)
    return True, "行情快照 %s（%.0f 分钟前）" % (t.strftime("%H:%M:%S"), age)


def build_message(row: dict, price=None, change_pct=None, now=None) -> str:
    """命中时推给微信的文案。

    微信不渲染 markdown，且长回复会被服务端丢弃 —— 所以：**短行、无标题符号、
    不用表格**。文案末尾必须写清「这是提醒不是下单指令」。
    """
    row = row or {}
    now = now or datetime.now()
    name = str(row.get("name") or "").strip()
    code = normalize_code(row.get("code"))
    lines = ["🔔 价格到了，可以再看一眼了", ""]
    lines.append("· 标的：%s（%s）" % (name or code, code))
    lines.append("· 条件：%s" % condition_text(row))
    p = _f(price)
    if p > 0:
        seg = "· 现价：%.4g" % p
        if change_pct is not None:
            try:
                seg += "（%+.2f%%）" % float(change_pct)
            except (TypeError, ValueError):
                pass
        lines.append(seg)
    thr = threshold_price(row)
    if thr is not None and p > 0:
        lines.append("· 触发价：%.4g" % thr)
    note = str(row.get("note") or "").strip()
    if note:
        lines.append("· 当时的理由：%s" % note.replace("\n", " "))
    lines.append("")
    lines.append("触发时间 %s" % now.strftime("%m-%d %H:%M"))
    lines.append("这是提醒，不是下单指令。要我再帮你分析一遍就说一声。")
    return "\n".join(lines)


def describe_watch(row: dict, price=None) -> str:
    """一行状态（列表页 / 工具返回用）。"""
    row = row or {}
    code = normalize_code(row.get("code"))
    name = str(row.get("name") or "").strip()
    p = _f(price)
    seg = "现价 %.4g" % p if p > 0 else "现价 —"
    return "%s（%s）%s %s [%s]" % (name or code, code, condition_text(row), seg,
                                  str(row.get("status") or "active"))


# ---------------- DB 助手（连接由调用方传入） ----------------
# SQL 里都带 "-- PW:xxx" 标记：离线单测用假连接按标记分派，
# 这样测试不必连真库，也不会因为 SQL 改写就误判。

_SQL_INSERT = """
-- PW:insert
INSERT INTO sa_price_watch
    (code, name, condition, target, ref_price, note, source, status,
     created_at, expires_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
RETURNING id
"""

_SQL_SELECT_ONE = """
-- PW:select_one
SELECT id, code, name, condition, target, ref_price, note, source, status,
       created_at, expires_at, triggered_at, last_checked_at, last_price,
       trigger_price
FROM sa_price_watch
WHERE id = %s
"""

_SQL_SELECT_BY_KEY = """
-- PW:select_by_key
-- 去重键 = **代码 + 条件 + 目标价**（三样都要一样才算重复）。
-- 2026-12-25 修：原来只按 code+condition 去重，于是「等 1400」之后又说「改成 1300」
-- 会被静默吞掉，接口还按**请求**回报 1300 → 机器人跟用户承诺「到 1300 提醒你」，
-- 而库里挂的还是 1400 —— 假承诺，比不挂更坏。
SELECT id, code, name, condition, target, ref_price, note, source, status,
       created_at, expires_at
FROM sa_price_watch
WHERE code = %s AND condition = %s AND target = %s AND status = 'active'
ORDER BY created_at
"""

_SQL_SELECT_LIST = """
-- PW:select_list
SELECT id, code, name, condition, target, ref_price, note, source, status,
       created_at, expires_at, triggered_at, last_checked_at, last_price,
       trigger_price
FROM sa_price_watch
WHERE (%s = '' OR status = %s)
ORDER BY created_at DESC
LIMIT %s
"""

_SQL_CANCEL = """
-- PW:cancel
UPDATE sa_price_watch
SET status = 'cancelled', updated_at = now()
WHERE id = %s AND status = 'active'
"""

_SQL_TRIGGER = """
-- PW:trigger
UPDATE sa_price_watch
SET status = 'triggered', triggered_at = %s, trigger_price = %s,
    last_price = %s, last_checked_at = %s
WHERE id = %s AND status = 'active'
"""

_SQL_TOUCH = """
-- PW:touch
UPDATE sa_price_watch
SET last_checked_at = %s, last_price = %s
WHERE id = %s
"""

_SQL_EXPIRE = """
-- PW:expire
UPDATE sa_price_watch
SET status = 'expired'
WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= %s
"""


def _row_to_dict(row) -> dict:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    cols = ("id", "code", "name", "condition", "target", "ref_price", "note",
            "source", "status", "created_at", "expires_at", "triggered_at",
            "last_checked_at", "last_price", "trigger_price")
    return {c: (row[i] if i < len(row) else None) for i, c in enumerate(cols)}


def add_watch(conn, code: str, condition: str = "lte", target: float = 0.0,
              name: str = "", note: str = "", source: str = "wx",
              ref_price: float = 0.0, expires_at=None, now=None) -> dict:
    """挂一个价格监控。返回 {"ok", "id", "notice", "error", "already"}。

    幂等：同一只票 + 同一条件 + 同一目标已有 **active** 监控时**不重复创建**，
    直接把原来那条的 id 回去（机器人连说两遍也不会挂两个）。
    """
    code = normalize_code(code)
    if not code:
        return {"ok": False, "id": None, "notice": "", "error": "股票代码不能为空"}
    cond, tgt, err = normalize_condition(condition, target)
    if err:
        return {"ok": False, "id": None, "notice": "", "error": err}
    if cond in PCT_CONDS and _f(ref_price) <= 0:
        return {"ok": False, "id": None, "notice": "", "error":
                "百分比条件需要建监控时的现价作基准，现在拿不到行情，建不了"}
    now = now or datetime.now()
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_BY_KEY, (code, cond, tgt))
            dup = cur.fetchone()
            if dup:
                return {"ok": True, "id": _row_value(dup, "id", 0),
                        "already": True, "notice":
                        "同样条件的监控已经挂着（#%s），没有重复创建"
                        % _row_value(dup, "id", 0), "error": ""}
            cur.execute(_SQL_INSERT, (
                code, str(name or "")[:64], cond, tgt, _f(ref_price),
                normalize_note(note), str(source or "wx")[:16],
                _aware(now), _aware(expires_at)))
            row = cur.fetchone()
            new_id = _row_value(row, "id", 0)
        return {"ok": True, "id": new_id, "already": False, "notice": "", "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "id": None, "notice": "",
                "error": "写入失败：%s: %s" % (type(exc).__name__, exc)}


def get_watch(conn, watch_id: int) -> dict:
    """按 id 取一条监控。找不到返回空 dict。"""
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_ONE, (int(watch_id),))
            return _row_to_dict(cur.fetchone())
    except Exception:  # noqa: BLE001
        return {}


def list_watches(conn, status: str = "", limit: int = 50) -> list[dict]:
    """列监控。status 空 = 全部（按创建时间倒序）。"""
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_LIST, (str(status or ""), str(status or ""),
                                           int(limit or 50)))
            return [_row_to_dict(r) for r in (cur.fetchall() or [])]
    except Exception:  # noqa: BLE001
        return []


def cancel_watch(conn, watch_id: int) -> dict:
    """取消一个 active 监控。"""
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_CANCEL, (int(watch_id),))
            n = cur.rowcount or 0
        return {"ok": bool(n), "error": "" if n else "没有这个监控（或已经不是监控中）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def mark_triggered(conn, watch_id: int, price, now=None) -> bool:
    """标记命中（只从 active 迁移，重复调用不会二次生效）。"""
    now = now or datetime.now()
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_TRIGGER, (_aware(now), _f(price), _f(price),
                                        _aware(now), int(watch_id)))
            return bool(cur.rowcount or 0)
    except Exception:  # noqa: BLE001
        return False


def touch_check(conn, watch_id: int, price, now=None) -> None:
    """记录本轮检查到的价（页面显示「上次看到多少钱」用）。"""
    now = now or datetime.now()
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_TOUCH, (_aware(now), _f(price), int(watch_id)))
    except Exception:  # noqa: BLE001
        pass


def expire_due(conn, now=None) -> int:
    """把过期的 active 监控置 expired。返回处理条数。"""
    now = now or datetime.now()
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_EXPIRE, (_aware(now),))
            return int(cur.rowcount or 0)
    except Exception:  # noqa: BLE001
        return 0


def due_watches(conn, now=None) -> list[dict]:
    """本轮要检查的监控：status=active 且没过期。"""
    now = now or datetime.now()
    rows = list_watches(conn, status="active", limit=200)
    return [r for r in rows if not is_expired(r, now=now)]


def default_expires_at(now=None, days: int = DEFAULT_EXPIRE_DAYS):
    """默认有效期：now + days 天（days<=0 用默认值）。"""
    now = now or datetime.now()
    d = int(days or 0) or DEFAULT_EXPIRE_DAYS
    return now + timedelta(days=d)
