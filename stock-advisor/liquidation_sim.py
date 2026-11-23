"""清仓模拟：如果某天收盘把全部持仓卖掉，累计盈亏会是多少、比现在好还是差。

口径（2026-11-24 用户裁决 = 系统累计总盈亏，与持仓页「累计总盈亏(系统)」一致）：
    个股累计盈亏(t) = 已实现盈亏(t) + 浮动盈亏(t)
                    = Σ卖出金额 + 持股(t)×价格(t) − Σ买入金额
    （平均成本法；恒等于现金流口径，逐笔可复算，未计佣金/印花税）
    累计(t) = Σ 个股累计盈亏(t) × (港股 ? fx : 1)
    系统没有历史汇率表，两端统一用**当前** fx 折算，不含汇兑损益
    （与 daily_assets / trade_snapshot 的既有 caveat 一致）。

「某天清仓」假设：
    按所选日收盘价一次性卖出全部持仓，之后空仓、不再交易、现金不计息。
    → 清仓后的累计盈亏就冻结在累计(D)，之后不再变化。
    现在累计盈亏 = 用全部真实流水 + 现价算出来的累计(今天)。
    差额 = 现在 − 清仓，正数=清仓更差（少赚/多亏），负数=清仓更好（少亏/多赚）。

差额拆两段（数学恒等，同 fx 下）：
    纯行情 = 清仓日持股 × (现价 − 清仓价)      —— 清仓 vs 一直拿着不动
    后续交易 = 差额 − 纯行情                    —— 清仓后实际发生的买卖相对「一直拿着」的额外盈亏
    「清仓 vs 现在」= −差额 = −纯行情 − 后续交易

本模块不 import app / psycopg2：IO 全部 deps 注入，纯计算可离线测。
deps = {
  "today":        () -> "YYYY-MM-DD",
  "fx":           () -> float,                 # HKD->CNY（当前汇率）
  "query_trades": ("2100-01-01") -> list[dict],# 字段 trade_date/code/side/shares/price/id
  "kline":        (code) -> list[str],         # "YYYY-MM-DD,close" 行
  "quotes":       (codes) -> dict[str, float], # 现价（取不到的不进字典）
  "names":        (codes) -> dict[str, str],
}

诚实边界：
  * 持仓股取不到价格 → 该股 pnl=None、从合计剔除，`complete=False` 并在 missing 点名，
    绝不拿 0 或旧价冒充。
  * 所选日非交易日 → 价格取 <= 该日最后一根收盘（与 daily_assets 同口径），
    `price_date` 回显真实取价日。
  * 历史汇率没有，不伪造：两端都用当前 fx，差额是纯价格/交易效应。
"""
from __future__ import annotations

import re
from bisect import bisect_right
from datetime import date as _date

import daily_assets

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

NOTES = [
    "清仓假设：按所选日收盘价一次性卖出全部持仓，之后空仓、不再交易、现金不计息"
    "（系统本就不计利息与佣金）",
    "累计盈亏 = 已实现 + 浮动，与持仓页「累计总盈亏(系统)」同口径；逐笔流水可复算",
    "这是开户以来的累计盈亏，不是当月盈亏（月度归因看「盈亏日历」）",
    "港股按当前汇率统一折算两端，不含汇兑损益（系统没有历史日汇率表，不伪造）",
    "现在累计用实时价计算；与持仓页在不同秒刷新可能有几元的行情差",
    "「清仓 vs 现在」正数 = 清仓更好（少亏/多赚），负数 = 清仓更差（多亏/少赚）",
]


def _day(v) -> str:
    return str(v or "")[:10]


def replay(trades: list[dict], as_of: str) -> dict[str, dict]:
    """按平均成本法回放 <= as_of 的流水 -> {code: 持仓/已实现汇总}。

    排序与 app.calc_position 完全一致：trade_date 全串 + id。
    卖出超过持股时该股标 error（不抛，避免一只脏票拖死整个模拟）。
    """
    groups: dict[str, list[dict]] = {}
    for t in trades or []:
        d = _day(t.get("trade_date") or t.get("date"))
        if len(d) != 10 or d > as_of:
            continue
        groups.setdefault(t.get("code"), []).append(t)

    out: dict[str, dict] = {}
    for code, ts in groups.items():
        ts.sort(key=lambda x: (str(x.get("trade_date") or x.get("date") or ""),
                               int(x.get("id") or 0)))
        net = 0
        avg = 0.0
        realized = buy = sell = 0.0
        error = None
        for t in ts:
            try:
                n = int(t["shares"])
                p = float(t["price"])
            except (TypeError, ValueError, KeyError):
                continue
            if n <= 0 or p <= 0:
                continue
            if t.get("side") == "buy":
                avg = (avg * net + p * n) / (net + n)
                net += n
                buy += p * n
            else:
                if n > net:
                    error = f"{_day(t.get('trade_date') or t.get('date'))} 卖出 {n} 股超过持股 {net} 股"
                    break
                realized += (p - avg) * n
                net -= n
                sell += p * n
        out[code] = {"net": net,
                     # 与 app.calc_position 的返回口径逐字一致：avg 取 4 位、realized 取 2 位。
                     # 持仓页的浮动盈亏就是拿这个 4 位成本算的，这里不 rounding 会差几十元。
                     "avg": round(avg, 4) if net else 0.0,
                     "realized": round(realized, 2),
                     "buy": buy, "sell": sell, "error": error}
    return out


def _price_series(kline_fn, codes: list[str]):
    px_map, _failed = daily_assets._fetch_prices(codes, kline_fn)
    return px_map


def _close_on(item, d: str):
    if not item:
        return None, None
    dates, px = item
    i = bisect_right(dates, d) - 1
    if i < 0:
        return None, None
    return px[dates[i]], dates[i]


def _pnl_cny(st: dict, price, m: float):
    """与 app._holdings_with_pnl 的逐股累计盈亏逐分一致（先算市值/成本再折 CNY）。"""
    net = int(st.get("net") or 0)
    if net <= 0 or price is None:
        if net > 0:
            return None
        base = float(st.get("realized") or 0.0)
    else:
        mv = round(net * price, 2)
        cost = round(float(st.get("avg") or 0.0) * net, 2)
        base = round(float(st.get("realized") or 0.0) + round(mv - cost, 2), 2)
    return round(base * m, 2)


def _mv_cny(st: dict, price, m: float) -> float:
    if int(st.get("net") or 0) <= 0 or price is None:
        return 0.0
    return round(round(int(st["net"]) * price, 2) * m, 2)


def build(deps: dict, date: str = "", today: str | None = None) -> dict:
    """某日收盘清仓 vs 现在。返回 {ok, date, at, now, diff, rows, missing, notes, ...}。"""
    today = today or deps["today"]()
    d = (date or today).strip()
    bad = {"ok": False, "date": d, "rows": [], "at": None, "now": None, "notes": []}
    if not _DATE_RE.fullmatch(d):
        return {**bad, "error": "date 格式应为 YYYY-MM-DD"}
    try:
        _date.fromisoformat(d)
    except ValueError:
        return {**bad, "error": "date 不是有效日期"}
    if d > today:
        return {**bad, "error": "未来日期还没有行情，无法模拟"}

    trades = list(deps["query_trades"]("2100-01-01") or [])
    if not trades:
        return {**bad, "error": "还没有任何交易记录"}

    fx = float(deps["fx"]() or 0)
    if fx <= 0:
        return {**bad, "error": "取不到港币汇率，港股无法折算（未用 1.0 冒充）"}

    first_day = min((_day(t.get("trade_date") or t.get("date")) for t in trades
                     if len(_day(t.get("trade_date") or t.get("date"))) == 10),
                    default="")
    if first_day and d < first_day:
        return {**bad, "error": f"所选日早于第一笔交易（{first_day}），无法清仓"}

    at = replay(trades, d)
    now = replay(trades, today)
    codes = sorted(set(at) | set(now))
    names = {}
    if codes:
        try:
            names = dict(deps["names"](codes) or {})
        except Exception:
            names = {}

    held_at = {c for c, s in at.items() if s["net"] > 0}
    held_now = {c for c, s in now.items() if s["net"] > 0}
    px_codes = sorted(held_at | held_now)
    px_map = _price_series(deps["kline"], px_codes) if px_codes else {}
    quotes = {}
    if px_codes:
        try:
            quotes = dict(deps["quotes"](px_codes) or {})
        except Exception:
            quotes = {}

    def quote_price(code):
        v = quotes.get(code)
        try:
            p = float(v)
        except (TypeError, ValueError):
            return None
        return p if p > 0 else None

    after_trades: dict[str, list[dict]] = {}
    for t in trades:
        td = _day(t.get("trade_date") or t.get("date"))
        if d < td <= today:
            after_trades.setdefault(t.get("code"), []).append(t)

    rows = []
    missing = []
    at_total = now_total = 0.0
    at_realized = now_realized = at_mv = now_mv = 0.0
    hold_drift = 0.0
    drift_complete = True
    at_complete = now_complete = True
    at_positions = now_positions = 0

    for code in codes:
        a = at.get(code) or {"net": 0, "avg": 0.0, "realized": 0.0,
                             "buy": 0.0, "sell": 0.0, "error": None}
        n = now.get(code) or {"net": 0, "avg": 0.0, "realized": 0.0,
                              "buy": 0.0, "sell": 0.0, "error": None}
        hk = daily_assets.is_hk_code(code)
        m = fx if hk else 1.0
        q_at, q_now = a["net"], n["net"]

        # 清仓价：所选日 == 今天 -> 用现价（就是「现在清仓」）；否则用当日收盘
        if d == today:
            p_at = quote_price(code)
            p_at_date = today if p_at is not None else None
            if p_at is None:
                p_at, p_at_date = _close_on(px_map.get(code), d)
        else:
            p_at, p_at_date = _close_on(px_map.get(code), d)
        p_now = quote_price(code)
        p_now_date = today if p_now is not None else None
        if p_now is None:
            p_now, p_now_date = _close_on(px_map.get(code), today)

        miss = []
        if q_at > 0 and p_at is None:
            miss.append("清仓价")
        if q_now > 0 and p_now is None:
            miss.append("现价")
        if a.get("error") or n.get("error"):
            miss.append("流水不合法")

        pnl_at = _pnl_cny(a, p_at, m)
        pnl_now = _pnl_cny(n, p_now, m)

        if pnl_at is None:
            at_complete = False
        else:
            at_total += pnl_at
            at_realized += round(a["realized"] * m, 2)
            if q_at > 0:
                at_positions += 1
                if p_at is not None:
                    at_mv += _mv_cny(a, p_at, m)
        if pnl_now is None:
            now_complete = False
        else:
            now_total += pnl_now
            now_realized += round(n["realized"] * m, 2)
            if q_now > 0:
                now_positions += 1
                if p_now is not None:
                    now_mv += _mv_cny(n, p_now, m)

        drift = None
        if q_at > 0:
            if p_at is not None and p_now is not None:
                # 用同一套「市值先取 2 位」的口径，保证纯行情 + 后续交易 = 差额（分级不漂）
                drift = round(_mv_cny(a, p_now, m) - _mv_cny(a, p_at, m), 2)
                hold_drift += drift
            else:
                drift_complete = False

        relevant = (q_at > 0 or q_now > 0 or code in after_trades)
        if not relevant:
            continue   # 所选日前早已清仓：两端口径相同，差额 0，只计入合计不占行

        diff = (round(pnl_now - pnl_at, 2)
                if (pnl_at is not None and pnl_now is not None) else None)
        chg = (round((p_now / p_at - 1) * 100, 2)
               if (p_at and p_now and p_at > 0) else None)
        rows.append({
            "code": code,
            "name": names.get(code, code),
            "currency": "HKD" if hk else "CNY",
            "shares_at": q_at, "avg_cost_at": round(a["avg"], 4) if q_at else 0.0,
            "price_at": round(p_at, 4) if p_at is not None else None,
            "price_at_date": p_at_date,
            "mv_at_cny": _mv_cny(a, p_at, m),
            "realized_at_cny": round(a["realized"] * m, 2),
            "pnl_at_cny": pnl_at,
            "shares_now": q_now, "avg_cost_now": round(n["avg"], 4) if q_now else 0.0,
            "price_now": round(p_now, 4) if p_now is not None else None,
            "price_now_date": p_now_date,
            "mv_now_cny": _mv_cny(n, p_now, m),
            "realized_now_cny": round(n["realized"] * m, 2),
            "pnl_now_cny": pnl_now,
            "diff_cny": diff,             # 现在 − 清仓（负数=清仓更好）
            "benefit_cny": (round(-diff, 2) if diff is not None else None),
            "hold_drift_cny": round(drift, 2) if drift is not None else None,
            "chg_since_pct": chg,
            "trades_after": [{"date": _day(t.get("trade_date") or t.get("date")),
                              "side": t.get("side"),
                              "shares": int(t.get("shares") or 0),
                              "price": float(t.get("price") or 0)}
                             for t in after_trades.get(code, [])],
            "missing": miss,
        })
        if miss:
            missing.append({"code": code, "why": miss})

    at_total = round(at_total, 2)
    now_total = round(now_total, 2)
    diff = round(now_total - at_total, 2)
    benefit = round(-diff, 2)
    hold_drift = round(hold_drift, 2)
    trade_effect = round(diff - hold_drift, 2) if drift_complete else None
    complete = at_complete and now_complete and drift_complete and not missing

    if not complete:
        verdict = "数据不完整，差额仅供参考"
        verdict_word = None
    elif abs(benefit) < 0.005:
        verdict = "基本持平（今天清仓就等于现在）" if d == today else "清仓与现在基本持平"
        verdict_word = "持平"
    elif benefit > 0:
        verdict = f"清仓会少亏 ¥{benefit:,.2f}" if now_total < 0 else f"清仓会多赚 ¥{benefit:,.2f}"
        verdict_word = "少亏" if now_total < 0 else "多赚"
    else:
        verdict = (f"清仓会多亏 ¥{-benefit:,.2f}" if now_total < 0
                   else f"清仓会少赚 ¥{-benefit:,.2f}")
        verdict_word = "多亏" if now_total < 0 else "少赚"

    notes = list(NOTES)
    if d != today:
        notes.append(f"清仓价取 <= {d} 的最后一根收盘（非交易日自动回看）")
    if d == today:
        notes.append("所选日是今天：清仓价用实时价，累计与现在同口径")
    if missing:
        notes.append("缺价/脏数据未计入：" + "、".join(
            f"{m['code']}({'/'.join(m['why'])})" for m in missing))
    if after_trades:
        notes.append("差额已包含所选日之后的真实买卖；若那天清仓，这些交易不会发生")

    rows.sort(key=lambda r: (r["benefit_cny"] is None, -(r["benefit_cny"] or 0), r["code"]))

    return {
        "ok": True,
        "date": d,
        "today": today,
        "is_today": d == today,
        "fx": fx,
        "at": {
            "total_cny": at_total,
            "realized_cny": round(at_realized, 2),
            "float_cny": round(at_total - at_realized, 2),
            "market_value_cny": round(at_mv, 2),
            "positions_count": at_positions,
        },
        "now": {
            "total_cny": now_total,
            "realized_cny": round(now_realized, 2),
            "float_cny": round(now_total - now_realized, 2),
            "market_value_cny": round(now_mv, 2),
            "positions_count": now_positions,
        },
        "diff_cny": diff,
        "benefit_cny": benefit,
        "benefit_word": verdict_word,
        "verdict": verdict,
        "hold_drift_cny": hold_drift,
        "trade_effect_cny": trade_effect,
        "complete": complete,
        "rows": rows,
        "missing": missing,
        "notes": notes,
        "summary": {
            "rows_count": len(rows),
            "missing_count": len(missing),
            "closed_before_date": len([c for c in codes if c not in held_at
                                       and c not in held_now and c not in after_trades]),
        },
    }
