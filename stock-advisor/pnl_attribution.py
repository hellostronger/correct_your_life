"""月度逐股盈亏归因（2026-11-24）。

口径（用户裁决「期间盈亏，对齐盈亏日历月度合计」）：
    个股本月盈亏 = 期末持仓市值 − 期初持仓市值 + 期间净卖出金额（卖出为正、买入为负）
    该式对每只票恒成立，且所有票加总 = 当月投资盈亏（daily_pnl 的 day_pnl 合计）。
    期初 = 上月末最后一个自然日（价格取 <= 该日的最后一根前复权日K），
    期末 = 本月末最后一个自然日（当月未收官则取今天）。
    港股按「该月冻结的 fx」折人民币（由调用方传入，与 /api/daily-pnl 的落库汇率一致）；
    A 股不折。未计佣金/印花税（沿 daily_pnl 口径）。

拆两段（加总仍等于个股盈亏）：
    价格效应 = 期初持股 × (期末价 − 期初价)        —— 上月末就拿着的那部分随行情漂移
    交易效应 = 个股盈亏 − 价格效应                —— 本月买卖相对期末价的时机影响
              = (期末股数 − 期初股数) × 期末价 + 净卖出
    已清仓（期末 0 股）时价格效应用期末价对照，交易效应 = 卖价相对期末价的超额，
    这正是「9/10 高位卖掉 001309 因此少亏」能被看见的地方。

本模块不 import app / psycopg2：IO 全部 deps 注入，纯计算可离线测。
deps = {
  "today":        () -> "YYYY-MM-DD",
  "fx":           () -> float,                # HKD->CNY（调用方给当月冻结值）
  "query_trades": (end_date) -> list[dict],   # 全历史流水，字段 date/trade_date/code/side/shares/price/id
  "kline":        (code) -> list[str],        # "YYYY-MM-DD,close" 行
  "names":        (codes) -> dict[str, str],
}

诚实边界：
  * 缺价（停牌/新股/接口失败）的票不猜价：该行 pnl=None 并从合计剔除，
    在 missing 里点名，summary.reconciled 会因差额变成 False，不静默吞。
  * 港股汇率用当月冻结值；跨月比较时不要拿今天汇率重算旧月。
  * 期初/期末价是「<= 该日的最后一根日K」，停牌股可能是更早的日期（p0_date/p1_date 已回显）。
"""
from __future__ import annotations

import calendar
from bisect import bisect_right

import daily_assets

NOTES = [
    "口径：个股本月盈亏 = 期末市值 − 期初市值 + 期间净卖出（卖出为正、买入为负）；"
    "所有票加总 = 盈亏日历的当月投资盈亏",
    "价格效应 = 期初持股 ×（期末价 − 期初价）；交易效应 = 个股盈亏 − 价格效应"
    "（本月买入部分按期末价计的浮盈、卖出部分卖价相对期末价的超额）",
    "期初价 = 上月末最后一个交易日的收盘（前复权）；期末价 = 本月末最后一个交易日收盘；"
    "已清仓股也会列出，卖出价与期初价的差额计入盈亏",
    "港股按该月冻结的 HKD/CNY 汇率折人民币；A 股不折；未计佣金/印花税",
]

# 合计与 daily_pnl 的容许误差（分位舍入；超过即视为未对齐，不静默）
RECONCILE_TOL = 1.0


def prev_month_end(month: str) -> str:
    """'2026-09' -> '2026-08-31'；'2026-01' -> '2025-12-31'。"""
    y, m = int(month[:4]), int(month[5:7])
    if m == 1:
        y, m = y - 1, 12
    else:
        m -= 1
    return f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"


def month_bounds(month: str, today: str) -> tuple[str, str, str]:
    """返回 (期初基准日, 期末日, 月份首日)；当月未收官时期末日 = min(月末, 今天)。"""
    y, m = int(month[:4]), int(month[5:7])
    start = f"{y:04d}-{m:02d}-01"
    end = min(f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}", today)
    return prev_month_end(month), end, start


def _day(v) -> str:
    return str(v or "")[:10]


def _price_index(kline_fn, codes: list[str]):
    """并发取各票日K -> {code: (dates, prices)}，失败/空的不进字典（交给 missing）。"""
    px_map, failed = daily_assets._fetch_prices(codes, kline_fn)
    return px_map, set(failed)


def _close_on(item, d: str):
    """<= d 的最后一根收盘 -> (price, price_date)；无则 (None, None)。"""
    if not item:
        return None, None
    dates, px = item
    i = bisect_right(dates, d) - 1
    if i < 0:
        return None, None
    return px[dates[i]], dates[i]


def build(deps: dict, month: str, today: str | None = None,
          reference_total: float | None = None) -> dict:
    """某月逐股盈亏归因。返回 dict（见模块头注释）。

    reference_total = /api/daily-pnl 的当月合计（用于对账与 reconciled 标记）；
    传 None 时只做内部加总，不对账。
    """
    today = today or deps["today"]()
    bad = {"ok": False, "month": month, "rows": [], "summary": None, "notes": []}
    if (len(month) != 7 or month[4] != "-" or not month[:4].isdigit()
            or not month[5:].isdigit() or not 1 <= int(month[5:]) <= 12):
        return {**bad, "error": "month 格式应为 YYYY-MM"}
    if month > today[:7]:
        return {**bad, "error": "未来月份还没有数据"}

    d0, d1, _start = month_bounds(month, today)
    fx = float(deps["fx"]() or 0)
    if fx <= 0:
        return {**bad, "error": "取不到港币汇率，港股无法折算（未用 1.0 冒充）"}

    trades = list(deps["query_trades"]("2100-01-01") or [])
    pos = daily_assets._daily_positions(trades, [d0, d1])
    p0, p1 = pos.get(d0, {}), pos.get(d1, {})

    traded: dict[str, list[dict]] = {}
    buy_amt: dict[str, float] = {}
    sell_amt: dict[str, float] = {}
    for t in trades:
        d = _day(t.get("date") or t.get("trade_date"))
        if not (d0 < d <= d1):
            continue
        code = t.get("code")
        try:
            n = int(t.get("shares"))
            px = float(t.get("price"))
        except (TypeError, ValueError):
            continue
        if n <= 0 or px <= 0:
            continue
        m = fx if daily_assets.is_hk_code(code) else 1.0
        amt = n * px * m
        side = "sell" if t.get("side") == "sell" else "buy"
        traded.setdefault(code, []).append({
            "date": d, "side": side, "shares": n, "price": round(px, 4),
            "amount_cny": round(amt, 2)})
        if side == "sell":
            sell_amt[code] = sell_amt.get(code, 0.0) + amt
        else:
            buy_amt[code] = buy_amt.get(code, 0.0) + amt

    codes = sorted(set(p0) | set(p1) | set(traded))
    names = {}
    if codes:
        try:
            names = dict(deps["names"](codes) or {})
        except Exception:
            names = {}
    px_map, _failed = _price_index(deps["kline"], codes) if codes else ({}, set())

    rows, missing = [], []
    for code in codes:
        q0, q1 = int(p0.get(code, 0)), int(p1.get(code, 0))
        item = px_map.get(code)
        P0, P0d = _close_on(item, d0)
        P1, P1d = _close_on(item, d1)
        m = fx if daily_assets.is_hk_code(code) else 1.0
        miss = []
        if q0 > 0 and P0 is None:
            miss.append("期初价")
        if q1 > 0 and P1 is None:
            miss.append("期末价")
        mv0 = 0.0 if q0 == 0 else (round(q0 * P0 * m, 2) if P0 is not None else None)
        mv1 = 0.0 if q1 == 0 else (round(q1 * P1 * m, 2) if P1 is not None else None)
        net = round(sell_amt.get(code, 0.0) - buy_amt.get(code, 0.0), 2)
        if mv0 is None or mv1 is None:
            pnl = None
        else:
            pnl = round(mv1 - mv0 + net, 2)
        px_eff = (round(q0 * (P1 - P0) * m, 2)
                  if (P0 is not None and P1 is not None) else None)
        trade_eff = (round(pnl - px_eff, 2)
                     if (pnl is not None and px_eff is not None) else None)
        chg_pct = (round((P1 / P0 - 1) * 100, 2)
                   if (P0 and P1 and P0 > 0) else None)
        row = {
            "code": code,
            "name": names.get(code, code),
            "currency": "HKD" if daily_assets.is_hk_code(code) else "CNY",
            "q0": q0, "q1": q1,
            "p0": round(P0, 4) if P0 is not None else None,
            "p1": round(P1, 4) if P1 is not None else None,
            "p0_date": P0d, "p1_date": P1d,
            "chg_pct": chg_pct,
            "mv0_cny": mv0, "mv1_cny": mv1,
            "buy_cny": round(buy_amt.get(code, 0.0), 2),
            "sell_cny": round(sell_amt.get(code, 0.0), 2),
            "net_flow_cny": net,          # 卖出为正（现金流入口径）
            "pnl_cny": pnl,
            "price_effect_cny": px_eff,
            "trade_effect_cny": trade_eff,
            "trades": traded.get(code, []),
            "missing": miss,
        }
        rows.append(row)
        if miss:
            missing.append({"code": code, "why": miss})

    # 合计只吃能算全的票；缺价票单独点名，绝不猜价凑数
    ok_rows = [r for r in rows if r["pnl_cny"] is not None]
    total = round(sum(r["pnl_cny"] for r in ok_rows), 2)
    neg = [r for r in ok_rows if r["pnl_cny"] < 0]
    pos = [r for r in ok_rows if r["pnl_cny"] > 0]
    loss_total = round(sum(r["pnl_cny"] for r in neg), 2)
    gain_total = round(sum(r["pnl_cny"] for r in pos), 2)

    # 占当月净亏损：负贡献票的 pnl / 当月合计（盈利票为负占比，前端只给亏损票画）
    for r in rows:
        r["share_of_loss_pct"] = (
            round(r["pnl_cny"] / total * 100, 1)
            if (r["pnl_cny"] is not None and r["pnl_cny"] < 0 and total < 0) else None)

    rows.sort(key=lambda r: (r["pnl_cny"] is None, r["pnl_cny"] or 0.0, r["code"]))
    top_losers = [{"code": r["code"], "name": r["name"], "pnl_cny": r["pnl_cny"],
                   "share_of_loss_pct": r["share_of_loss_pct"]}
                  for r in sorted(neg, key=lambda x: x["pnl_cny"])[:3]]
    top_gainers = [{"code": r["code"], "name": r["name"], "pnl_cny": r["pnl_cny"]}
                   for r in sorted(pos, key=lambda x: -x["pnl_cny"])[:3]]

    diff = None
    if reference_total is not None:
        diff = round(total - float(reference_total), 2)
    summary = {
        "total_cny": total,
        "reference_total_cny": (round(float(reference_total), 2)
                                if reference_total is not None else None),
        "diff_cny": diff,
        "reconciled": (True if diff is None else abs(diff) <= RECONCILE_TOL),
        "loss_total_cny": loss_total,
        "gain_total_cny": gain_total,
        "loss_count": len(neg),
        "gain_count": len(pos),
        "flat_count": len([r for r in ok_rows if r["pnl_cny"] == 0]),
        "rows_count": len(rows),
        "missing_count": len(missing),
        "top_losers": top_losers,
        "top_gainers": top_gainers,
    }

    notes = list(NOTES)
    if month == today[:7]:
        notes.append("当月未收官：期末价取今天的日K（盘中会变），与盈亏日历的实时合计可能有小幅差异")
    if missing:
        notes.append("缺价未计入：" + "、".join(f"{m['code']}({'/'.join(m['why'])})"
                                            for m in missing))
    if diff is not None and not summary["reconciled"]:
        notes.append(f"逐股合计与盈亏日历差 ¥{diff:+,.2f}，请检查缺价/汇率是否同口径")

    return {
        "ok": True,
        "month": month,
        "today": today,
        "d0": d0,
        "d1": d1,
        "fx": fx,
        "fx_note": "该月冻结汇率（与盈亏日历落库一致）" if month < today[:7]
                   else "实时汇率（当月未收官）",
        "rows": rows,
        "summary": summary,
        "missing": missing,
        "notes": notes,
    }
