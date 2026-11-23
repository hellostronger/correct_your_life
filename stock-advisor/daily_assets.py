"""每日账户总资产（折人民币）曲线 —— 严格沿用账户锚点口径。

口径（与 account_anchors.compute / 项目 MEMORY.md 一致，勿改）：
    真实总资产(t) = 持仓市值(t) + 真实现金(t)
    真实现金(t)  = 锚点现金 + [cum_flow(t) - cum_flow(asof)]
    cum_flow(t)  = Σ_{x <= t} (实盘买卖净现金流 + 银证转账净出入金)，港股按 fx 折 CNY

这样 cash(asof) 精确回到锚点；t > asof 与 _net_trade_flow_cny / net_in_range 的
「严格大于基准日」语义逐字一致；t < asof 是用已录入流水回溯推算（要在 notes 里说明）。
未覆盖缺口 pnl_gap 不进总资产（它是收益口径差额，compute 里也只用于反推本金）。

持仓市值按「当日收盘持股 × 当日（或此前最近一个交易日的）收盘价」，港股 HKD 折 CNY。
统一按当前 HKD/CNY 折算两端，不含汇兑损益（沿用 trade_snapshot.py 的 caveat）。
系统里没有历史日汇率表，故不伪造每日汇率。

本模块不 import app / psycopg2：所有 IO 通过 deps 注入，便于离线单测。
deps = {
  "today":        () -> "YYYY-MM-DD",
  "fx":           () -> float,
  "load_anchors": () -> dict,
  "query_trades": (end_date) -> list[dict],   # 截止 end 的全历史流水
  "list_flows":   () -> list[dict],           # 银证转账全量
  "kline":        (code) -> list[str],        # "YYYY-MM-DD,close" 行
  "today_mv_cny": () -> float | None,         # 可选：账户最新实时持仓市值(CNY)
}
"""
from __future__ import annotations

import calendar
import re
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

_HK_RE = re.compile(r"\d{5}")
NOTES = [
    "真实总资产 = 当日持仓市值（收盘价）+ 当日真实现金；港股按统一 HKD/CNY 折人民币",
    "真实现金以账户锚点为唯一基准，按已录入买卖流水与银证转账逐日回溯/前推",
    "统一用当前汇率折算两端，不含汇兑损益；未计佣金/印花税",
    "只列交易日：非交易日不单独打点，价格沿用此前最近一个交易日收盘价",
]


def is_hk_code(code) -> bool:
    """与 app._market_of 一致：纯 5 位数字是港股，其余按人民币资产。"""
    return bool(_HK_RE.fullmatch(str(code or "")))


def month_range(month: str, today: str) -> tuple[str, str, list[str]]:
    """('YYYY-MM', '今天') -> (月初, min(月末, 今天), 自然日列表)。"""
    y, m = (int(x) for x in month.split("-")[:2])
    last = calendar.monthrange(y, m)[1]
    start = f"{y:04d}-{m:02d}-01"
    end = min(f"{y:04d}-{m:02d}-{last:02d}", today)
    if end < start:
        return start, end, []
    d0 = date.fromisoformat(start)
    d1 = date.fromisoformat(end)
    days = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
    return start, end, days


def parse_klines(lines) -> tuple[list[str], dict[str, float]]:
    """101 /kline 的 'YYYY-MM-DD,close' 行 -> (升序日期, {日期: 收盘})。"""
    px: dict[str, float] = {}
    for line in lines or []:
        try:
            d, _, rest = str(line).partition(",")
            v = float(rest.split(",")[0])
            if len(d) == 10 and v > 0:
                px[d] = v
        except (TypeError, ValueError, IndexError):
            continue
    return sorted(px), px


def _trade_flow_cny(trades, fx: float) -> dict[str, float]:
    """逐日实盘买卖净现金流（卖正买负），港股折 CNY。"""
    out: dict[str, float] = {}
    for t in trades:
        d = str(t.get("date") or t.get("trade_date") or "")[:10]
        if len(d) != 10:
            continue
        try:
            amt = float(t["shares"]) * float(t["price"])
        except (TypeError, ValueError, KeyError):
            continue
        if is_hk_code(t.get("code")):
            amt *= fx
        out[d] = out.get(d, 0.0) + (amt if t.get("side") == "sell" else -amt)
    return out


def _ext_flow_cny(flows, fx: float) -> dict[str, float]:
    """逐日银证转账净出入金（入正出负），HKD 折 CNY。"""
    out: dict[str, float] = {}
    for f in flows or []:
        d = str(f.get("date") or "")[:10]
        if len(d) != 10:
            continue
        try:
            amt = float(f["amount"])
        except (TypeError, ValueError, KeyError):
            continue
        if str(f.get("currency") or "").upper().startswith("HK"):
            amt *= fx
        out[d] = out.get(d, 0.0) + (amt if f.get("side") == "in" else -amt)
    return out


def _cum_lookup(flow_by_day: dict[str, float]):
    """返回 cum_at(date)：<= date 的累计净现金流。"""
    days = sorted(flow_by_day)
    cum, run = {}, 0.0
    for d in days:
        run += flow_by_day[d]
        cum[d] = run

    def cum_at(d: str) -> float:
        i = bisect_right(days, d) - 1
        return cum[days[i]] if i >= 0 else 0.0

    return cum_at


def _daily_positions(trades, days: list[str]):
    """逐自然日的收盘持股：{date: {code: shares}}，只留 >0。"""
    ts = sorted(trades, key=lambda t: (str(t.get("date") or t.get("trade_date") or "")[:10],
                                       int(t.get("id") or 0)))
    pos: dict[str, int] = {}
    out: dict[str, dict] = {}
    i = 0
    for d in days:
        while i < len(ts):
            td = str(ts[i].get("date") or ts[i].get("trade_date") or "")[:10]
            if td > d:
                break
            t = ts[i]
            try:
                n = int(t["shares"])
                pos[t["code"]] = pos.get(t["code"], 0) + (n if t["side"] == "buy" else -n)
            except (TypeError, ValueError, KeyError):
                pass
            i += 1
        out[d] = {c: n for c, n in pos.items() if n > 0}
    return out


def _fetch_prices(codes, kline_fn):
    """并发取各票日K序列；返回 (px_map, failed_codes)。"""
    px_map: dict[str, tuple[list[str], dict[str, float]]] = {}
    failed: list[str] = []
    if not codes:
        return px_map, failed
    workers = min(8, len(codes))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(kline_fn, c): c for c in codes}
        try:
            for fut in as_completed(futs, timeout=120):
                c = futs[fut]
                try:
                    dates, px = parse_klines(fut.result())
                    if px:
                        px_map[c] = (dates, px)
                    else:
                        failed.append(c)
                except Exception:
                    failed.append(c)
        except Exception:
            for fut, c in futs.items():
                if c not in px_map and c not in failed:
                    failed.append(c)
    return px_map, failed


def build_series(deps: dict, month: str | None = None, today: str | None = None) -> dict:
    """构造某月每日总资产序列 + 峰值。纯计算，所有 IO 走 deps。"""
    today = today or deps["today"]()
    month = month or today[:7]
    try:
        start, end, days = month_range(month, today)
    except (ValueError, IndexError):
        return {"ok": False, "ready": False, "error": "month 格式应为 YYYY-MM", "rows": []}

    anchors = deps["load_anchors"]() or {}
    asof = anchors.get("asof_date")
    cash0 = anchors.get("cash_cny")
    meta = {
        "ok": True, "month": month, "start": start, "end": end,
        "asof_date": asof, "anchor_cash_cny": cash0,
        "fx": float(deps["fx"]() or 0), "ready": False,
        "rows": [], "peak": None, "lowest": None, "missing_codes": [],
        "price_complete": True, "notes": list(NOTES),
    }
    if cash0 is None or not asof:
        meta["error"] = "未录入账户锚点（真实现金 / 基准日），无法给出真实总资产"
        return meta
    if not days:
        meta["error"] = "所选月份还没有日期"
        return meta

    cash0 = float(cash0)
    fx = meta["fx"]
    # 现金流基准必须用「全历史」买卖流水，不能用截止 end（当月末）的切片。
    # 原因：cash(t) = cash0 + cum_all(t) - cum_all(asof)，其中 cum_all(asof)
    # 必须对所有月都是同一个固定值（锚点日的累计现金流）。旧的 query_trades(end)
    # 让 6 月的 cum 只算到 6/30、7 月只算到 7/31……每个月的现金基准都不同，
    # 跨月时 cash 出现巨额断层（如 7/1 +19 万、8/3 +44 万），被 daily_pnl
    # 误当成当日投资盈亏，整月盈亏因而完全对不上券商。
    # 修复：现金流取一个足够大的未来日期（today 之后即可，用 2100-01-01），
    # 拿到全历史买卖，cum_all(asof) 对每个月恒定；持仓仍按当月 days 逐日推进
    # （_daily_positions 里 td>d 会 break，未来交易不会污染当月持仓）。
    trades = list(deps["query_trades"]("2100-01-01") or [])
    flows = list(deps["list_flows"]() or [])

    flow_by_day = _trade_flow_cny(trades, fx)
    for d, v in _ext_flow_cny(flows, fx).items():
        flow_by_day[d] = flow_by_day.get(d, 0.0) + v
    cum_at = _cum_lookup(flow_by_day)
    base_cum = cum_at(asof)

    daily_pos = _daily_positions(trades, days)
    codes = sorted({c for dp in daily_pos.values() for c in dp})
    px_map, failed = _fetch_prices(codes, deps["kline"])

    # 交易日 = 月内所有票日K日期的并集（两端市场休市日不同，取并集）
    trading_days = sorted({d for dates, _ in px_map.values()
                           for d in dates if start <= d <= end})

    def price_on(code: str, d: str):
        item = px_map.get(code)
        if not item:
            return None
        dates, px = item
        i = bisect_right(dates, d) - 1
        return px[dates[i]] if i >= 0 else None

    rows, missing = [], set(failed)
    prev_total = None
    for d in trading_days:
        mv = 0.0
        for code, shares in daily_pos.get(d, {}).items():
            p = price_on(code, d)
            if p is None:
                missing.add(code)
                continue
            mv += shares * p * (fx if is_hk_code(code) else 1.0)
        cash = cash0 + cum_at(d) - base_cum
        total = mv + cash
        rows.append({
            "date": d,
            "holdings_mv_cny": round(mv, 2),
            "cash_cny": round(cash, 2),
            "total_cny": round(total, 2),
            "day_change_cny": None if prev_total is None else round(total - prev_total, 2),
            "positions_count": len(daily_pos.get(d, {})),
        })
        prev_total = total

    # 「最近交易日」市值用实时行情覆盖：日K对低价 ETF 只有 2 位小数，实时价有 3 位，
    # 几十只票累计会有十元级价差。覆盖后曲线终点与 /api/account-anchors 逐分一致。
    # 条件是「当前月」而非「末行 == 今天」：跨日 / 周末 / 节假日时，本月最后一个
    # 交易日仍是账户的最新状态，实时行情（收盘后即该日收盘价）依然适用。
    # 历史月绝不能用今天的市值去覆盖；末行之后若已有新成交，实时持仓已变，也跳过。
    override = None
    last_date = rows[-1]["date"] if rows else None
    later_trades = bool(last_date) and any(
        str(t.get("date") or t.get("trade_date") or "")[:10] > last_date for t in trades)
    if (last_date and month == today[:7] and not later_trades
            and callable(deps.get("today_mv_cny"))):
        try:
            v = deps["today_mv_cny"]()
            override = float(v) if v is not None else None
        except (TypeError, ValueError):
            override = None
    if override is not None:
        last = rows[-1]
        last["holdings_mv_cny"] = round(override, 2)
        last["total_cny"] = round(last["cash_cny"] + override, 2)
        last["day_change_cny"] = (round(last["total_cny"] - rows[-2]["total_cny"], 2)
                                  if len(rows) > 1 else None)
        meta["today_mv_overridden"] = True
        meta["latest_override_date"] = last_date

    neg = [r["date"] for r in rows if r["cash_cny"] < 0]
    meta["negative_cash_days"] = neg
    if neg:
        meta["notes"].append(
            "注意：%d 个交易日的回溯现金为负 —— 锚点现金与已录入流水之间存在缺口，"
            "说明月初有未录入资金。该段绝对金额只作同口径趋势比较，"
            "锚点日及其后的现金为真实值。" % len(neg))

    meta["rows"] = rows
    meta["ready"] = True
    meta["missing_codes"] = sorted(missing)
    meta["price_complete"] = not missing
    meta["trading_days"] = len(rows)
    if rows:
        peak = max(rows, key=lambda r: r["total_cny"])
        low = min(rows, key=lambda r: r["total_cny"])
        meta["peak"] = {k: peak[k] for k in ("date", "total_cny", "holdings_mv_cny", "cash_cny")}
        meta["lowest"] = {k: low[k] for k in ("date", "total_cny", "holdings_mv_cny", "cash_cny")}
        meta["month_change_cny"] = round(rows[-1]["total_cny"] - rows[0]["total_cny"], 2)
        meta["month_change_pct"] = round(
            (rows[-1]["total_cny"] / rows[0]["total_cny"] - 1) * 100, 2) if rows[0]["total_cny"] else None
    if end < asof:
        meta["notes"].append("该月早于锚点基准日：真实现金由已录入流水回溯推算")
    if missing:
        meta["notes"].append("缺收盘价的代码：" + "、".join(sorted(missing)) + "（未计入市值）")
    return meta
