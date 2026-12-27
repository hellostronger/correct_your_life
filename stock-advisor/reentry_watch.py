# -*- coding: utf-8 -*-
"""清仓接回监控（2026-12-27 用户当面指出「你害惨我了」）——
把「止损清空之后跌到位提醒我接回去」从**从来没做过**变成**真的在做**。

## 为什么会漏（实测证据，不是猜测）

用户 2026-11-18 把 MiniMax（00100）清掉 2240 股 @115.9~117.6，
11-26 最低跌到 **90.85**，11-27 反弹 +17.19%，之后一路涨到 12-24 的 258.8。

他 2026-12-27 问：「我十一月份把 MIDI MAX 卖完之后，后面跌到八十九的时候
怎么没提醒我买回去？」

查生产库 `sa_price_watch`：**0 行** —— 价格监控功能 12-24 才上线，
而且至今一条都没建过。更根本的是：

- 做 T 引擎的扫描范围是「当前持仓」（`_derive_holdings`），
  **清仓 = 退出扫描范围 = 这只票再也不会产生任何接回建议**；
- 12-17 用户明确说「我473.6卖完了，记得通知我什么时候接回来」，
  机器人回「稍后再问我一次」，然后**再也没提过**（查 `sa_wx_chat` id=331~346）。

所以缺的不是「提醒文案」，是**整条链路**：清仓 → 自动立监控 → 跌到位 → 推微信。

## 三条红线

1. 🔴 **不硬编码价格**（用户 2026-12-27 当面裁决：「不用限制死价格……
   根据系统现有的诊断」）。接回位来自**系统现有诊断**：
   筹码分布的下方支撑区（`nearest_support`）→ 密集区下沿；
   拿不到筹码就退回成本中枢 `cost_core`，再拿不到就**不建监控**（不猜）。
2. 🔴 **到价 ≠ 提醒，必须叠加分时止跌确认**（用户同一轮裁决）。
   复用 `t_trading.stabilizing()` 的口径 —— 与做 T 引擎「下行方向必须先
   确认止跌才接回」完全一致，**不发明第二套**。只在下跌途中接回 = 越接越低。
3. 🔴 **只提醒、不下单**（与 price_watch 同一条纪律）。
   提醒文案必须写明「这是提醒，不是下单指令」。

## 为什么用现有诊断而不是「卖出价 × 0.9」

用户明确否掉了固定系数（「不用限制死价格」）。固定系数的问题很实在：
清仓价 117 现价 258，×0.9 得 105 —— 那是 11-26 的地板价附近，
等到它等于「白等一轮牛熊」。而系统**本来就有**两套能指到具体价位的诊断：

- 筹码分布 `nearest_support`（离现价最近的下方支撑片）—— 2026-12-26
  刚做完口径重构，正是为了「能指到具体价位」；
- 有效成本中枢 `cost_core`（覆盖 60% 筹码的最窄连续段）。

接回位 = 支撑区下沿（拿不到则成本中枢下沿）。跌到那儿 = 系统认为的
「跌到位」，再叠加止跌确认 = 「可以接回」。

## 口径（用户 2026-12-27 裁决）

- **谁进监控**：已清仓（净持仓 = 0）且**已实现亏损 ≥ 2 万**（人民币口径，
  港股按汇率折算）的票。用户原话：「只要一个股票亏损超过 1w 以上的，
  就应该监控后续接回时机」；2026-12-27 当天定的 5 万，**当晚改成 2 万**
  （可随时在配置页 `reentry_watch.min_loss_cny` 调）。
- **什么时候提醒**：现价 ≤ 接回位 **且** 分时止跌确认成立。
- **推给谁**：微信（沿用 `price_watch` 事件通道）。

本模块**不 import app**（app 一 import 就连库建表 + 起守护线程）；
DB 访问一律由调用方传入连接，纯逻辑可离线单测。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

# ---------------- 表结构 ----------------

DDL = """
-- 清仓接回监控（2026-12-27）。止损清空后自动立一条「跌到位接回来」的监控。
-- 只记录「条件 + 状态」，不产生任何成交，也不碰持仓。
CREATE TABLE IF NOT EXISTS sa_reentry_watch (
    id              BIGSERIAL PRIMARY KEY,
    code            VARCHAR(8)  NOT NULL,
    name            VARCHAR(64) NOT NULL DEFAULT '',
    target          NUMERIC(12,4) NOT NULL DEFAULT 0,   -- 接回位（由诊断算出，非硬编码）
    target_low      NUMERIC(12,4) NOT NULL DEFAULT 0,   -- 接回区下沿
    target_high     NUMERIC(12,4) NOT NULL DEFAULT 0,   -- 接回区上沿
    target_src      VARCHAR(32) NOT NULL DEFAULT '',     -- 接回位来源：chip_support|cost_core
    loss_cny        NUMERIC(14,2) NOT NULL DEFAULT 0,    -- 清仓时的已实现亏损（人民币口径）
    clear_price     NUMERIC(12,4) NOT NULL DEFAULT 0,    -- 清仓卖出均价（原币）
    clear_date      VARCHAR(32) NOT NULL DEFAULT '',     -- 清仓日期
    note            TEXT NOT NULL DEFAULT '',           -- 原话理由，不润色
    source          VARCHAR(16) NOT NULL DEFAULT 'auto',-- auto | wx | manual
    status          VARCHAR(16) NOT NULL DEFAULT 'active', -- active | triggered | expired | cancelled
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ,
    triggered_at    TIMESTAMPTZ,
    last_checked_at TIMESTAMPTZ,
    last_price      NUMERIC(12,4),
    trigger_price   NUMERIC(12,4),
    updated_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_reentry_watch_status ON sa_reentry_watch (status, expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_reentry_watch_code_active
    ON sa_reentry_watch (code) WHERE status = 'active';
"""

MAX_NOTE_CHARS = 500
DEFAULT_EXPIRE_DAYS = 90
DEFAULT_MAX_ACTIVE = 20
# 用户口径：已实现亏损 ≥ 2 万（人民币）才进监控
# （2026-12-27 当天定 5 万，当晚用户让改成 2 万；线上 config.yaml 里
#   reentry_watch.min_loss_cny=20000 才是真正生效的值，这里是兜底默认值）
DEFAULT_MIN_LOSS_CNY = 20000.0
# 清仓后多久内有效（默认 90 天 —— 一只票从止损到反弹可能很久）
DEFAULT_TTL_DAYS = 90

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TIME_FMTS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S.%f")

# 风险警示前缀（ST/*ST/SST/S*ST/PT）—— 这类票没有「跌到位就能接回」的前提，
# 推接回提醒等于劝用户在退市风险股上抄底。
# 用户 2026-12-27 的原话：「除非它变 ST 要退市」—— 这就是他给的例外。
_RISK_PREFIX = ("*ST", "S*ST", "ST", "SST", "PT")


def is_risk_warning(name) -> bool:
    """名字是不是风险警示股（ST/*ST/SST/S*ST/PT）。

    ⚠️ 必须避开英文名：港股名可能以 ST 开头（STAR…）⇒ 后面紧跟 ASCII
    字母时**不算** ST（实测 2026-12-27：ST中安 = 是，STAR Holdings = 不是）。
    """
    txt = str(name or "").strip().upper().replace(" ", "")
    if not txt:
        return False
    for p in _RISK_PREFIX:
        if not txt.startswith(p):
            continue
        rest = txt[len(p):]
        if rest and rest[0].isascii() and rest[0].isalpha():
            continue          # 多半是英文名，不是 ST
        return True
    return False


# ---------------- 小工具 ----------------

def _f(v, default=0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _row_value(row, key: str, index: int, default=None):
    """从游标行里取一个值：兼容 tuple 游标与 RealDictCursor。"""
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[index]
    except (KeyError, IndexError, TypeError):
        return default


def normalize_note(raw) -> str:
    """清洗理由原文：去控制字符、限长。不改写、不润色。"""
    text = _CTRL_RE.sub("", str(raw or ""))
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(text) > MAX_NOTE_CHARS:
        text = text[:MAX_NOTE_CHARS] + "…"
    return text


def normalize_code(raw) -> str:
    code = str(raw or "").strip().lower()
    code = re.sub(r"^(sh|sz|bj|hk)", "", code)
    return code.strip()


def _aware(dt):
    """naive 本地时间 → 带时区的绝对时刻（naive 一律当服务器本地时间）。

    为什么必须转：`sa_reentry_watch` 的时间列是 TIMESTAMPTZ，生产库会话时区是 UTC ——
    直接把本地 naive 值塞进去等于凭空多出/少掉一个时区差。
    """
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is None:
        return dt.astimezone()
    return dt


def _local_naive(dt):
    """带时区的绝对时刻 → 服务器本地 naive 时间。"""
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


# ---------------- 核心：清仓事件识别（纯逻辑，可离线单测） ----------------

# 「卖光了」的判定阈值：卖出后净持仓 ≤ 本轮峰值 × 5%
CLEAR_PCT = 0.05


def _clear_threshold(peak: int) -> int:
    """清仓阈值：净持仓 ≤ 峰值 5%（最少 1 股）即算「卖光了」。"""
    return max(1, int(int(peak or 0) * CLEAR_PCT))


def _batch_stats(run: list) -> tuple[float, int]:
    """一批连续卖出的加权均价与总股数。"""
    shs = sum(int(s) for _, s in run)
    if not shs:
        return 0.0, 0
    amt = sum(float(p) * int(s) for p, s in run)
    return round(amt / shs, 4), shs


def _replay(trades: list) -> tuple[list[dict], int, int]:
    """单遍回放流水 → (清仓事件列表, 期末净持仓, 期末本轮峰值)。

    🔴 为什么必须**单遍**：清仓事件的「批次均价/股数」与「本轮已实现盈亏」
    共享同一份回放状态，分两遍算必然对不上。
    2026-12-27 生产库实测踩到：00100 在 11-18 的清仓批次被算成
    **180 股 / 117.6**，实际是 **2240 股 / 116.75**（用户自己记得就是 116.75）。
    ⇒ 批次 = 「上次买入之后的连续卖出」，一次算完，不再回头拼。

    三条判定口径（都以**本轮**为准 —— 一轮 = 上次清仓之后到现在）：

    1. **归零**：卖出后净持仓 = 0 → 清仓（不管之前仓位多大）。
       2026-12-27 实测踩过：00100 在 12-04 卖到 0 股、12-11 又卖到 0 股，
       而峰值 3780 的 5% 阈值是 189 股 —— 老口径要求「卖出前 > 189 股」
       才认 ⇒ **这两次真清仓被漏掉了**。
    2. **打穿**：卖出把净持仓从「阈值以上」打到「阈值以下」→ 清仓
       （11-18 卖到只剩 20 股 = 峰值 3780 的 0.5%，99.5% 卖光）。
    3. **同日买回作废**：清空后**当天**又买回来 ⇒ 那不是止损清空，是日内
       做 T。00100 在 11-10 09:38 卖到只剩 20 股，10:30 又买回 2940 股
       —— 老口径把它当成一次清仓，白白立了一条监控。

    `realized` 是**本轮**（上次清仓以来）的已实现盈亏 —— 用来挑「亏得最狠
    的那一次」。用全局累计会把「8 月小赚、11 月大亏、12 月小赚」这种票
    的清仓点判错。
    """
    net = 0
    avg = 0.0
    peak = 0              # 本轮峰值持仓（清仓后重置）
    round_realized = 0.0  # 本轮已实现盈亏（清仓后重置）
    run: list = []        # 当前连续卖出批次 [(price, shares)]
    events: list[dict] = []
    pending = None        # 待确认的清仓事件（同日买回 → 作废）

    for t in sorted(trades or [], key=lambda x: (str(x.get("trade_date") or ""),
                                                  int(x.get("id") or 0))):
        side = str(t.get("side") or "").strip().lower()
        n = int(t.get("shares") or 0)
        price = float(t.get("price") or 0)
        date = str(t.get("trade_date") or "")[:10]
        if n <= 0:
            continue
        if side == "buy":
            if pending is not None:
                if date == pending["date"] and net + n > _clear_threshold(peak):
                    # 同日买回 → 没走，那一卖是日内做 T，不是止损清空
                    pending = None
                else:
                    events.append(pending)     # 确认：这一轮到此为止
                    pending = None
                    round_realized = 0.0       # 本轮结束，盈亏归零
                    peak = net                  # 峰值重置为当前持仓
            avg = (avg * net + price * n) / (net + n) if (net + n) else price
            net += n
            peak = max(peak, net)
            run = []
        elif side == "sell":
            prev_net = net
            if n > net:
                raise ValueError("卖出 %d 股超过当前持股 %d 股（%s 那笔）"
                                 % (n, net, date))
            round_realized += (price - avg) * n
            run.append((price, n))
            net -= n
            thr = _clear_threshold(peak)
            flat = net <= 0 and prev_net > 0          # 卖光了
            crossed = prev_net > thr and net <= thr   # 这一卖把仓位打穿了
            if pending is None and (flat or crossed):
                bp, bs = _batch_stats(run)
                pending = {"date": date, "price": bp, "shares": bs,
                           "realized": round(round_realized, 2),
                           "net_after": net}
            elif pending is not None:
                # 清空之后还有连续卖出 → 批次与盈亏继续累积（同一批出场）
                bp, bs = _batch_stats(run)
                pending["price"] = bp
                pending["shares"] = bs
                pending["realized"] = round(round_realized, 2)
                pending["net_after"] = net
    if pending is not None:
        events.append(pending)
    return events, net, peak


def clear_events(trades: list) -> list[dict]:
    """从交易流水里找出**每一次清仓事件**（按时间顺序）。

    返回 [{date, price, shares, realized, net_after}]。
    """
    return _replay(trades)[0]


# 🔴 这个「第二遍回放」已删除（2026-12-27）。它跟第一遍各算各的，
# 于是 00100 在 11-18 的清仓批次被算成 180 股 / 117.6（真值 2240 股 / 116.75）。
# 现在批次均价与本轮盈亏都在 _replay 里一次算出。
def worst_clear_event(trades: list) -> dict:
    """挑出**亏得最狠的那次**清仓 —— 接回位按它的日期算。

    为什么不是最近一次：用户 2026-12-27 复盘 MiniMax 时说的是
    「我十一月份割在 116.75 那次」，不是 12 月小赚的那次。
    这个监控要回答「我哪一次割得最疼，跌到哪能接回来」。
    """
    events = clear_events(trades)
    if not events:
        return {}
    return min(events, key=lambda e: _f(e.get("realized")))


def latest_clear_event(trades: list) -> dict:
    """最近一次清仓 —— 用于「刚卖出清仓」这条即时链路。"""
    events = clear_events(trades)
    if not events:
        return {}
    return events[-1]


def position_after(trades: list) -> tuple[int, int]:
    """回放流水 → (期末净持仓, 期末**本轮**峰值持仓)。用于判断「是不是清仓了」。

    「本轮」= 上次清仓之后到现在 —— 与 clear_events 同一口径。
    为什么不用历史峰值：00100 在 12-01 买回 100 股时，历史峰值 3780 会让
    「手上还有 100 股」也算清仓（100 ≤ 189）—— 那是误判；本轮峰值 100
    才是真话（你还有 100 股，不是空仓）。
    """
    _events, net, peak = _replay(trades)
    return net, peak


def is_cleared(net_after: int, peak: int) -> bool:
    """净持仓算不算「卖光了」（≤ 本轮峰值 5%）。口径同 clear_events。"""
    return int(net_after or 0) <= _clear_threshold(peak)

# ---------------- 核心：谁该被监控（清仓 + 亏大钱） ----------------

def qualifies_for_reentry(realized_pnl_cny: float, min_loss_cny: float = DEFAULT_MIN_LOSS_CNY) -> tuple[bool, str]:
    """一只已清仓的票要不要进接回监控。

    口径（用户 2026-12-27 裁决）：已实现亏损 ≥ 门槛（默认 2 万人民币）。
    **亏损才算** —— 赚了钱清仓的票不需要「接回来」，那是另一回事。
    """
    pnl = _f(realized_pnl_cny)
    thr = _f(min_loss_cny, DEFAULT_MIN_LOSS_CNY)
    if thr <= 0:
        return False, "门槛未配置"
    if pnl >= 0:
        return False, "已实现盈亏 %+.0f，不是亏损，不进接回监控" % pnl
    if -pnl < thr:
        return False, "已实现亏损 %.0f，未达门槛 %.0f" % (-pnl, thr)
    return True, "已实现亏损 %.0f ≥ 门槛 %.0f" % (-pnl, thr)


# ---------------- 核心：接回位怎么算（用系统现有诊断，不硬编码） ----------------

def derive_target(chip: dict | None) -> tuple[float, float, float, str, str]:
    """从**系统现有诊断**算出接回位。

    返回 (target, low, high, source, why)。target = 接回区**下沿**。

    口径（用户 2026-12-27 裁决：「不用限制死价格……根据系统现有的诊断」）：

    1. 筹码分布的 `nearest_support`（离现价最近的下方支撑片）→ 取其**下沿**；
    2. 拿不到支撑片 → 用有效成本中枢 `cost_core` 的下沿；
    3. 再拿不到 → **返回 target=0**（调用方不许建监控 —— 不猜价格）。

    为什么取下沿而不是中值：接回监控是「等它跌到**足以支撑**的位置」，
    下沿是这一片支撑的**边界**；跌到下沿说明已经把这一片筹码踩实了，
    风险收益比最划算。取中值会在支撑区上半部就报「到了」，偏早。
    """
    if not isinstance(chip, dict) or not chip.get("ok"):
        err = (chip or {}).get("error") if isinstance(chip, dict) else "无诊断数据"
        return 0.0, 0.0, 0.0, "", "拿不到筹码诊断（%s），不建监控" % (err or "无")

    sup = chip.get("nearest_support")
    if isinstance(sup, dict) and _f(sup.get("low")) > 0:
        lo = _f(sup.get("low"))
        hi = _f(sup.get("high")) or lo
        return (round(lo, 4), round(lo, 4), round(hi, 4), "chip_support",
                "下方最近支撑区 %.4g~%.4g（%.0f%% 筹码），取下沿" % (
                    lo, hi, _f(sup.get("pct"))))

    core = chip.get("cost_core")
    if isinstance(core, dict) and _f(core.get("low")) > 0:
        lo = _f(core.get("low"))
        hi = _f(core.get("high")) or lo
        return (round(lo, 4), round(lo, 4), round(hi, 4), "cost_core",
                "无下方支撑片，退回有效成本中枢 %.4g~%.4g（覆盖 %.0f%% 筹码），取下沿" % (
                    lo, hi, _f(core.get("cover_pct"))))

    return (0.0, 0.0, 0.0, "",
            "筹码诊断里既无下方支撑片也无有效成本中枢，算不出接回位，不建监控")


# ---------------- 核心：判定（到价 + 止跌，两道闸） ----------------

def price_reached(row: dict, price) -> tuple[bool, str]:
    """第一道闸：现价到没到接回位。

    **单独拎出来**是因为它不花钱，而止跌确认要拉分时（网络调用）。
    守护线程每轮对每条监控都判一次 —— 先用这个便宜的闸筛掉
    「还差 30% 才到」的那些，省下无谓的分时请求。
    """
    row = row or {}
    p = _f(price)
    if p <= 0:
        return False, "拿不到现价，本轮不判定"
    target = _f(row.get("target"))
    if target <= 0:
        return False, "没有接回位，本轮不判定"
    if p > target:
        return False, "现价 %.4g 未到接回位 %.4g（还差 %.1f%%）" % (
            p, target, (p / target - 1.0) * 100.0)
    return True, "现价 %.4g ≤ 接回位 %.4g" % (p, target)


def eval_reentry(row: dict, price, stab_ok: bool = False,
                 stab_why: str = "", now=None) -> tuple[bool, str]:
    """判定现在该不该提醒接回。返回 (是否命中, 说明)。

    **两道闸**（缺一不可）：
      1. 现价 ≤ 接回位（跌到位了）；
      2. 分时止跌确认成立（不是下跌途中的下跌）。

    拿不到现价 → 不判定（不拿旧价硬判，误报比漏报更坏）。
    """
    row = row or {}
    p = _f(price)
    target = _f(row.get("target"))
    reached, _why = price_reached(row, price)
    if not reached:
        return False, _why
    if not stab_ok:
        return False, "已到接回位 %.4g，但未确认止跌：%s" % (target, stab_why or "未判定")
    return True, "现价 %.4g ≤ 接回位 %.4g，且已确认止跌（%s）" % (
        p, target, stab_why or "止跌确认")


# ---------------- 文案 ----------------

def describe_watch(row: dict, price=None) -> str:
    """一行状态（列表页 / 工具返回用）。"""
    row = row or {}
    code = normalize_code(row.get("code"))
    name = str(row.get("name") or "").strip()
    p = _f(price)
    seg = "现价 %.4g" % p if p > 0 else "现价 —"
    tgt = _f(row.get("target"))
    tseg = "接回位 %.4g" % tgt if tgt > 0 else "接回位 —"
    return "%s（%s）%s %s [%s]" % (name or code, code, tseg, seg,
                                  str(row.get("status") or "active"))


def build_message(row: dict, price=None, change_pct=None, now=None,
                  stab_why: str = "") -> str:
    """命中时推给微信的文案。

    微信不渲染 markdown，且长回复会被服务端丢弃 —— 所以：短行、无标题符号、
    不用表格。文案末尾必须写清「这是提醒，不是下单指令」。
    """
    row = row or {}
    now = now or datetime.now()
    name = str(row.get("name") or "").strip()
    code = normalize_code(row.get("code"))
    tgt = _f(row.get("target"))
    lo = _f(row.get("target_low")) or tgt
    hi = _f(row.get("target_high")) or tgt
    p = _f(price)
    # 现价已经低于接回区下沿 = 已经跌穿了。这时说「跌到位了」是错的
    # （它早就跌过去了），该说的是「已在接回位下方，等止跌」。
    below = bool(p > 0 and lo > 0 and p <= lo)
    lines = ["🔔 已跌到接回位下方，止跌后可接回" if below
              else "🔔 跌到位了，可以考虑接回", ""]
    lines.append("· 标的：%s（%s）" % (name or code, code))
    if hi > lo:
        lines.append("· 接回区：%.4g~%.4g（触发位 %.4g）" % (lo, hi, tgt))
    elif tgt > 0:
        lines.append("· 接回位：%.4g" % tgt)
    if p > 0:
        seg = "· 现价：%.4g" % p
        if change_pct is not None:
            try:
                seg += "（%+.2f%%）" % float(change_pct)
            except (TypeError, ValueError):
                pass
        lines.append(seg)
    src = str(row.get("target_src") or "").strip()
    if src:
        src_label = {"chip_support": "筹码支撑区", "cost_core": "有效成本中枢"}.get(src, src)
        lines.append("· 依据：%s（系统筹码诊断）" % src_label)
    loss = _f(row.get("loss_cny"))
    if loss < 0:
        lines.append("· 清仓时已实现亏损：%.0f 元" % (-loss))
    cp = _f(row.get("clear_price"))
    cd = str(row.get("clear_date") or "").strip()
    if cp > 0:
        lines.append("· 清仓价：%.4g%s" % (cp, ("（%s）" % cd[:10]) if cd else ""))
        # 现价相对清仓价的偏离 —— 没有它，用户看到「跌到位」也不知道
        # 接回来是比卖时更便宜还是更贵（00100 清仓 117、现价 258 就是差 121%）。
        if p > 0:
            lines.append("· 现价较清仓价 %+.1f%%（接回后能否更便宜，看这一条）"
                         % ((p / cp - 1.0) * 100.0))
    if stab_why:
        lines.append("· 止跌确认：%s" % stab_why)
    note = str(row.get("note") or "").strip()
    if note:
        lines.append("· 当时的理由：%s" % note.replace("\n", " "))
    lines.append("")
    lines.append("触发时间 %s" % now.strftime("%m-%d %H:%M"))
    lines.append("这是提醒，不是下单指令。要我再帮你分析一遍就说一声。")
    return "\n".join(lines)


# ---------------- DB 助手（连接由调用方传入） ----------------

_SQL_INSERT = """
-- RW:insert
INSERT INTO sa_reentry_watch
    (code, name, target, target_low, target_high, target_src, loss_cny,
     clear_price, clear_date, note, source, status, created_at, expires_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
RETURNING id
"""

_SQL_SELECT_ONE = """
-- RW:select_one
SELECT id, code, name, target, target_low, target_high, target_src, loss_cny,
       clear_price, clear_date, note, source, status, created_at, expires_at,
       triggered_at, last_checked_at, last_price, trigger_price
FROM sa_reentry_watch
WHERE id = %s
"""

_SQL_SELECT_BY_CODE = """
-- RW:select_by_code
SELECT id, code, name, target, target_low, target_high, target_src, loss_cny,
       clear_price, clear_date, note, source, status, created_at, expires_at,
       triggered_at, last_checked_at, last_price, trigger_price
FROM sa_reentry_watch
WHERE code = %s AND status = 'active'
ORDER BY created_at DESC
LIMIT 1
"""

_SQL_SELECT_LIST = """
-- RW:select_list
SELECT id, code, name, target, target_low, target_high, target_src, loss_cny,
       clear_price, clear_date, note, source, status, created_at, expires_at,
       triggered_at, last_checked_at, last_price, trigger_price
FROM sa_reentry_watch
WHERE (%s = '' OR status = %s)
ORDER BY created_at DESC
LIMIT %s
"""

_SQL_CANCEL = """
-- RW:cancel
UPDATE sa_reentry_watch
SET status = 'cancelled', updated_at = now()
WHERE id = %s AND status = 'active'
"""

_SQL_TRIGGER = """
-- RW:trigger
UPDATE sa_reentry_watch
SET status = 'triggered', triggered_at = %s, trigger_price = %s,
    last_price = %s, last_checked_at = %s
WHERE id = %s AND status = 'active'
"""

_SQL_TOUCH = """
-- RW:touch
UPDATE sa_reentry_watch
SET last_checked_at = %s, last_price = %s
WHERE id = %s
"""

_SQL_EXPIRE = """
-- RW:expire
UPDATE sa_reentry_watch
SET status = 'expired'
WHERE status = 'active' AND expires_at IS NOT NULL AND expires_at <= %s
"""

_SQL_ACTIVE_CODES = """
-- RW:active_codes
SELECT code FROM sa_reentry_watch WHERE status = 'active'
"""


def _row_to_dict(row) -> dict:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    cols = ("id", "code", "name", "target", "target_low", "target_high",
            "target_src", "loss_cny", "clear_price", "clear_date", "note",
            "source", "status", "created_at", "expires_at", "triggered_at",
            "last_checked_at", "last_price", "trigger_price")
    return {c: (row[i] if i < len(row) else None) for i, c in enumerate(cols)}


def add_watch(conn, code: str, target: float, *, target_low: float = 0.0,
              target_high: float = 0.0, target_src: str = "",
              loss_cny: float = 0.0, clear_price: float = 0.0,
              clear_date: str = "", name: str = "", note: str = "",
              source: str = "auto", expires_at=None, now=None) -> dict:
    """挂一条接回监控。返回 {"ok", "id", "notice", "error", "already"}。

    幂等：同一只票已有 **active** 监控时不重复创建（唯一索引也兜底）。
    **接回位为 0 时拒绝创建** —— 算不出价格就不建，绝不拿猜的价位硬判。
    """
    code = normalize_code(code)
    if not code:
        return {"ok": False, "id": None, "notice": "", "error": "股票代码不能为空"}
    tgt = _f(target)
    if tgt <= 0:
        return {"ok": False, "id": None, "notice": "",
                "error": "接回位为 0，算不出价格，不建监控"}
    now = now or datetime.now()
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_BY_CODE, (code,))
            dup = cur.fetchone()
            if dup:
                return {"ok": True, "id": _row_value(dup, "id", 0),
                        "already": True, "notice":
                        "该票已有接回监控（#%s），没有重复创建" % _row_value(dup, "id", 0),
                        "error": ""}
            cur.execute(_SQL_INSERT, (
                code, str(name or "")[:64], tgt, _f(target_low) or tgt,
                _f(target_high) or tgt, str(target_src or "")[:32], _f(loss_cny),
                _f(clear_price), str(clear_date or "")[:32], normalize_note(note),
                str(source or "auto")[:16], _aware(now), _aware(expires_at)))
            row = cur.fetchone()
            new_id = _row_value(row, "id", 0)
        return {"ok": True, "id": new_id, "already": False, "notice": "", "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "id": None, "notice": "",
                "error": "写入失败：%s: %s" % (type(exc).__name__, exc)}


def get_watch(conn, watch_id: int) -> dict:
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_ONE, (int(watch_id),))
            return _row_to_dict(cur.fetchone())
    except Exception:  # noqa: BLE001
        return {}


def get_by_code(conn, code: str) -> dict:
    """取某只票的 active 接回监控（没有就空 dict）。"""
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_BY_CODE, (normalize_code(code),))
            return _row_to_dict(cur.fetchone())
    except Exception:  # noqa: BLE001
        return {}


def list_watches(conn, status: str = "", limit: int = 50) -> list[dict]:
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_SELECT_LIST, (str(status or ""), str(status or ""),
                                           int(limit or 50)))
            return [_row_to_dict(r) for r in (cur.fetchall() or [])]
    except Exception:  # noqa: BLE001
        return []


def active_codes(conn) -> set:
    """当前已有 active 监控的代码集合（建监控时用来跳过）。"""
    try:
        with conn.cursor() as cur:
            cur.execute(_SQL_ACTIVE_CODES)
            return {normalize_code(r[0]) for r in (cur.fetchall() or []) if r and r[0]}
    except Exception:  # noqa: BLE001
        return set()


def cancel_watch(conn, watch_id: int) -> dict:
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


def default_expires_at(now=None, days: int = DEFAULT_TTL_DAYS):
    """默认有效期：now + days 天。"""
    now = now or datetime.now()
    d = int(days or 0) or DEFAULT_TTL_DAYS
    return now + timedelta(days=d)
