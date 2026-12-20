# -*- coding: utf-8 -*-
"""提前抛（反T）：预测继续跌 -> 先卖机动仓 -> 跌到位接回来 -> 到期认账。

为什么要有这个模块（2026-12-17 用户要求）
------------------------------------------------
用户原话：「预测他要继续跌了，提前卖，跌到位再接回来这种怎么没用纳入做T引擎，
这种对于降低成本帮助更大呀」。

查完代码，答案是：**纳入了，但被拆成了互不认账的两半**。
- `trend_reduce`（趋势减仓/提前抛）= 单向卖出，**不设接回价**；
- `decide()` 的买回分支 = 锚取自「最近一笔做T成交」（`reasoning LIKE '[做T]%'`），
  而 trend_reduce 的手动卖单**不带 [做T] 标记** -> 不产生锚 -> 卖完之后引擎
  **永远不会给出接回建议**。
生产实测：近 10 天 `t_sell` 5019 条 vs `t_buy` **59** 条（最后一笔 12-14）。
卖方信号管够，买方腿基本没跑 —— 「降成本」需要双边，所以用户的直觉是对的。

这个模块补的正是那一半：**提前抛时就把接回价、接回条件、时间止损一起定下来**，
之后每一轮引擎直接盯这张单，直到接回 / 到期。

三条纪律（与既有引擎一致，不另起一套）
--------------------------------------
1. **只动机动仓**：底仓不动；T+1 锁定照旧（卖的是昨日及更早的份额）。
2. **门槛必须 ≥ 往返成本 × 安全倍数**：接回幅度不够覆盖费用的，提前抛就是白折腾
   （AGENTS.md 2026-10-11 那条「净收益 +0.00 元」的教训）。
3. **接回要止跌确认**：到价 + `stabilizing` 双条件，防「越跌越买」把机动仓打穿。

**纯函数、零依赖注入点自己**：不 import t_trading（会循环）、不 import app。
需要的判据（止跌、取整、成本）由调用方以函数参数传入 —— 与本仓库 deps 风格一致。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

# 动作族：进 ACT_ACTIONS（会被推送），**不进 T_ACTIONS**（模拟盘绝不因此下单）。
EARLY_ACTIONS = ("t_early_sell", "t_early_buy", "t_early_expire", "t_early_fly")
EARLY_LABELS = {
    "t_early_sell": "提前抛（卖出等接回）",
    "t_early_buy": "接回（买回机动仓）",
    "t_early_expire": "提前抛到期（追回或认账）",
    "t_early_fly": "提前抛卖飞（可追回）",
}

# 配置默认值。enabled 默认**关** —— 它会改变真实减仓口径，不能默认生效。
EARLY_DEFAULTS = {
    "enabled": False,
    "refill_pct": 0.0,        # 0 = 自动（往返成本 × 安全倍数）
    "min_refill_pct": 1.2,    # 接回幅度下限 %（再低接回来等于白折腾）
    "deadline_days": 3,       # 时间止损：建议日之后第 N 个交易日
    "max_per_day": 1,         # 单票单日提前抛次数上限
    "deep_dd_pct": 25.0,      # 浮亏超此值只提示不催卖（避免割在坑里）
    "fly_pct": 3.0,           # 现价高于卖出价多少算「卖飞」
    "require_stabilize": True,   # 接回必须止跌确认
    "fresh_low_days": 5,      # 趋势仍在恶化的判据：收盘创近 N 日新低
}


def conf_of(raw: dict | None) -> dict:
    """合并配置子段与默认值（两种形态都认：完整 T 配置 或 已合并好的子段）。"""
    raw = raw or {}
    if "early" in raw and isinstance(raw.get("early"), dict):
        raw = raw.get("early") or {}
    out = dict(EARLY_DEFAULTS)
    for k, v in raw.items():
        if k in out and v is not None:
            out[k] = v
    return out


def _num(v, d=0.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(d)
    return f if f == f else float(d)      # NaN 拒掉


def refill_threshold(cost_pct, conf: dict | None, safety_mult: float = 2.0) -> float:
    """接回幅度门槛 %。

    必须 ≥ 往返成本 × 安全倍数，否则「跌到位接回来」这一趟净收益为负 ——
    与 decide() 里 `thr = max(base_edge, cost * safety_mult)` 同一套口径。
    """
    c = conf_of(conf)
    cost_floor = _num(cost_pct) * max(1.0, _num(safety_mult, 2.0))
    return max(_num(c.get("refill_pct")), _num(c.get("min_refill_pct")), cost_floor)


def fresh_low(bars: list[dict], days: int = 5) -> tuple[bool, str]:
    """最后一根收盘是否创近 N 日新低 —— 「趋势仍在恶化」的客观判据。

    为什么必须要有它：提前抛最怕**卖在坑里**。如果最近已经止跌企稳，
    那么「跌到位接回来」的接回价根本不会出现，这笔提前抛就变成了永久减仓 ——
    那该走 trend_reduce，不该走反T。
    """
    b = [x for x in (bars or []) if x.get("close") is not None]
    if len(b) < 2:
        return False, "日K不足 2 根，判不了是否仍在创新低"
    n = int(days or 5)
    tail = b[-n:] if n > 0 else b
    closes = [_num(x.get("close")) for x in tail]
    if len(closes) < 2:
        return False, "日K不足，判不了是否仍在创新低"
    last = closes[-1]
    lo = min(closes[:-1])
    if last <= lo:
        return True, ("收盘 %.4f 创近 %d 日新低（趋势仍在走坏）" % (last, len(tail)))
    return False, ("收盘 %.4f 未创新低（近 %d 日最低 %.4f，趋势可能在企稳）"
                   % (last, len(tail), lo))


def deadline_from_bars(bars: list[dict], today: str, n_days: int) -> str:
    """时间止损日：today 之后第 n_days 个**交易日**。

    ⚠️ 日K 里只有**历史**日期 —— 靠 bars 找「未来的交易日」是不可能的
    （第一版就是这么写的，结果永远落进自然日兜底，期限口径和配置对不上）。
    正确做法：从历史日K 推断「交易日是哪些星期几」（A股/港股 = 周一~周五），
    再从 today 逐日向前步进，落在交易日上。

    推断不出（历史样本不足）时用自然日兜底 —— 自然日比交易日短 ->
    **提前**到期，方向偏保守（宁可早催决断，不让它拖成永久空仓）。
    """
    n = max(1, int(n_days or 1))
    weekdays = set()
    for x in (bars or []):
        d = str(x.get("date") or "")[:10]
        if len(d) != 10:
            continue
        try:
            weekdays.add(datetime.strptime(d, "%Y-%m-%d").weekday())
        except ValueError:
            continue
    try:
        cur = datetime.strptime(str(today)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        cur = datetime.now()
    if not weekdays:
        return (cur + timedelta(days=n)).strftime("%Y-%m-%d")
    d = cur
    cnt = 0
    for _ in range(400):
        d = d + timedelta(days=1)
        if d.weekday() in weekdays:
            cnt += 1
            if cnt >= n:
                return d.strftime("%Y-%m-%d")
    return (cur + timedelta(days=n)).strftime("%Y-%m-%d")


def order_from_row(row: dict | None) -> dict | None:
    """从 advisory 日志行还原「提前抛单」。row 需含 detail（JSONB）。"""
    if not isinstance(row, dict):
        return None
    det = row.get("detail")
    if isinstance(det, str):
        try:
            det = json.loads(det)
        except ValueError:
            det = None
    if not isinstance(det, dict):
        return None
    o = det.get("early")
    if not isinstance(o, dict) or not o.get("sell_price"):
        return None
    return dict(o)


def open_order_from_rows(rows: list[dict] | None) -> dict | None:
    """该票最近一条 early 日志 -> **未结清**的提前抛单（没有则 None）。

    结清规则：接回（t_early_buy）或到期认账（t_early_expire）之后单子结束；
    **卖飞（t_early_fly）不算结清** —— 卖飞只说明价格反着走，单子还在等人接回。
    rows 必须按时间**倒序**（最新在前）。
    """
    for r in (rows or []):
        act = str((r or {}).get("action") or "")
        if act in ("t_early_buy", "t_early_expire"):
            return None
        if act in ("t_early_sell", "t_early_fly"):
            o = order_from_row(r)
            if o:
                return o
    return None


def _none(why: str, **kw) -> dict:
    out = {"action": "none", "shares": 0, "why": why, "invalidate": ""}
    out.update(kw)
    return out


def early_state(ctx: dict) -> dict:
    """提前抛闭环的**唯一入口**（纯函数）。

    ctx 必需键：
      code / name / held / price / cost / pnl_pct / trend / bars / intraday /
      sellable / today / open_order / today_count / movable / lot /
      cost_pct（往返成本 %）/ safety_mult / conf / stab((ok, why)) / round_lot(fn)
    """
    c = conf_of(ctx.get("conf"))
    if not c.get("enabled"):
        return _none("提前抛未启用（t_trading.early.enabled = false）")
    today = str(ctx.get("today") or "")[:10]
    price = _num(ctx.get("price"))
    order = ctx.get("open_order")
    if order:
        return _followup(ctx, c, order)
    return _open_new(ctx, c)


def _open_new(ctx: dict, c: dict) -> dict:
    """新开一笔提前抛：全部前置条件满足才给。"""
    code = ctx.get("code") or ""
    name = ctx.get("name") or ""
    trend = str(ctx.get("trend") or "")
    price = _num(ctx.get("price"))
    today = str(ctx.get("today") or "")[:10]
    lot = max(1, int(ctx.get("lot") or 1))
    round_lot = ctx.get("round_lot") or (lambda _c, n: int(n))

    if trend != "down":
        return _none("趋势未走坏（均线排列 %s）—— 提前抛只在空头排列下做"
                     % {"up": "多头", "flat": "无方向"}.get(trend, trend or "未知"))
    fl, fl_why = fresh_low(ctx.get("bars"), int(c.get("fresh_low_days") or 5))
    if not fl:
        return _none(fl_why + " —— 已止跌的票不提前抛（接回价不会出现，"
                              "那就不是做T而是永久减仓）")
    pnl = ctx.get("pnl_pct")
    if pnl is not None and _num(pnl) <= -abs(_num(c.get("deep_dd_pct"), 25.0)):
        return _none("浮亏 %.1f%% 已超深亏阈值 %.0f%% —— 只提示不催卖（别割在坑里）"
                     % (abs(_num(pnl)), abs(_num(c.get("deep_dd_pct"), 25.0))))
    mv = int(ctx.get("movable") or 0)
    if mv < lot:
        return _none("机动仓 %d 股不足 1 个申报单位（%d 股）—— 提前抛动不了" % (mv, lot))
    sellable = ctx.get("sellable")
    if sellable is not None and int(sellable) < lot:
        return _none("今日可卖 %d 股不足 1 手（%d 股）—— T+1 锁定，不硬凑"
                     % (int(sellable), lot))
    if int(ctx.get("today_count") or 0) >= int(c.get("max_per_day") or 1):
        return _none("今日提前抛 %d 次已达上限 %d 次"
                     % (int(ctx.get("today_count") or 0), int(c.get("max_per_day") or 1)))
    cost_pct = _num(ctx.get("cost_pct"))
    if cost_pct <= 0:
        return _none("往返成本拿不到，算不出接回门槛 —— 不做（不拿猜的费率下单）")
    thr = refill_threshold(cost_pct, c, _num(ctx.get("safety_mult"), 2.0))
    qty = int(round_lot(code, min(mv, int(sellable) if sellable is not None else mv)))
    if qty < lot:
        return _none("可卖机动仓 %d 股，按 %d 股取整后不足 1 手" % (mv, lot))
    deadline = deadline_from_bars(ctx.get("bars"), today, int(c.get("deadline_days") or 3))
    order = {
        "code": code, "name": name, "sell_price": round(price, 6),
        "refill_price": round(price * (1 - thr / 100.0), 6),
        "refill_pct": round(thr, 4), "shares": qty, "deadline": deadline,
        "created_date": today, "cost_pct": round(cost_pct, 4),
        "safety_mult": _num(ctx.get("safety_mult"), 2.0),
    }
    why = ("提前抛（反T）：均线空头排列 + %s -> 先卖机动仓 %d 股 @ %.4f；"
           "跌到 %.4f（-%.2f%%）接回，接回须**确认止跌**（不接下跌途中的下跌）；"
           "%s 前没跌到位就到期认账。门槛 %.2f%% = 往返成本 %.3f%% × %.1f"
           % (fl_why, qty, price, order["refill_price"], thr,
              deadline, thr, cost_pct, _num(ctx.get("safety_mult"), 2.0)))
    invalidate = ("若出现放量长阳、收盘连续 2 日站回 MA20 —— 趋势判断作废，"
                  "这笔提前抛按「卖飞」处理（追回或认作减仓）")
    return {"action": "t_early_sell", "shares": qty, "why": why,
            "invalidate": invalidate, "order": order,
            "price": price,
            "sell_price": order["sell_price"],
            "refill_price": order["refill_price"],
            "refill_pct": order["refill_pct"], "deadline": deadline}


def _followup(ctx: dict, c: dict, order: dict) -> dict:
    """盯已发出的提前抛单：接回 / 到期 / 卖飞 / 继续等。"""
    today = str(ctx.get("today") or "")[:10]
    price = _num(ctx.get("price"))
    sell_price = _num(order.get("sell_price"))
    refill_price = _num(order.get("refill_price"))
    deadline = str(order.get("deadline") or "")[:10]
    shares = int(order.get("shares") or 0)
    thr = _num(order.get("refill_pct"))
    base = {"shares": shares, "order": dict(order), "price": price,
            "sell_price": sell_price, "refill_price": refill_price,
            "refill_pct": thr, "deadline": deadline}
    if price <= 0 or sell_price <= 0:
        return _none("提前抛单在等，但取不到价格", **base)
    stab_ok, stab_why = (ctx.get("stab") or (False, ""))
    # 1) 到接回位 + 止跌确认 -> 接回（结清）
    if price <= refill_price:
        if c.get("require_stabilize") and not stab_ok:
            return _none("已到接回位 %.4f，但**未确认止跌**（%s）—— 不接下跌途中的下跌"
                         % (refill_price, stab_why or "止跌判据未过"),
                         pending=True, **base)
        why = ("提前抛接回：卖出价 %.4f -> 现价 %.4f（%.2f%%），已到接回位 %.4f "
               "且**确认止跌**（%s）。买回 %d 股机动仓，这笔做T结清。"
               % (sell_price, price, (price / sell_price - 1) * 100.0,
                  refill_price, stab_why or "止跌已确认", shares))
        out = dict(base)
        out.update({"action": "t_early_buy", "shares": shares, "why": why,
                    "invalidate": "若买回后继续放量下跌 —— 按原趋势处理，不追补"})
        return out
    # 2) 到期 -> 认账（追回 or 认作减仓）
    if deadline and today > deadline:
        gap = (price / sell_price - 1) * 100.0
        why = ("提前抛已到期（期限 %s，今天 %s）：卖出价 %.4f，现价 %.4f（%+.2f%%），"
               "**没跌到位**。两条路二选一：① 追回 %d 股（成本抬高 %.4f/股）；"
               "② 认作减仓（仓位永久降低，不再接回）。"
               % (deadline, today, sell_price, price, gap, shares,
                  sell_price - price))
        out = dict(base)
        out.update({"action": "t_early_expire", "shares": shares, "why": why,
                    "invalidate": "——"})
        return out
    # 3) 卖飞（价格反着走超过阈值）
    fly = _num(c.get("fly_pct"), 3.0)
    if price >= sell_price * (1 + fly / 100.0):
        why = ("提前抛卖飞：现价 %.4f 已高于卖出价 %.4f（%+.2f%% > 阈值 %.1f%%）"
               "—— 等回调接回的前提不成立。要追回就按 %.4f 买回 %d 股，"
               "不追就当这笔已完成（仓位永久减少）。"
               % (price, sell_price, (price / sell_price - 1) * 100.0, fly,
                  price, shares))
        out = dict(base)
        out.update({"action": "t_early_fly", "shares": shares, "why": why,
                    "invalidate": "——"})
        return out
    # 4) 继续等
    need = (price / refill_price - 1) * 100.0
    return _none("提前抛单在等：卖出 %.4f / 接回位 %.4f（还差 %.2f%%）/ 期限 %s"
                 % (sell_price, refill_price, need, deadline),
                 pending=True, **base)
