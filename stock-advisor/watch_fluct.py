"""自选股区间波动对比：指定日期 → 现在，多选对比（2026-11-23）。

口径（勿改）：
    基准价   = 所选日期当日（或此前最近交易日）收盘价 —— 复用
               trade_snapshot.parse_close_on（≤date 回看，周末/节假日自然落到前一交易日）
    现价     = 实时 quote.price（101 /quote）；quote 失败/缺价兜底 K 线末根收盘（不编造）
    涨跌幅   = 现价 / 基准价 - 1
    区间最高/最低 = 窗口 [基准日, 今天] 内日K收盘的极值（带日期）
    对比曲线 = 各码窗口收盘按日期并集对齐 + 前向填充（A/H 交易日历不同、停牌日
               顺延的标准对比画法）；输出原始收盘，前端归一化「基准=100」

deps（与 app 的接线一一对应）：
  "klines": (code) -> ["YYYY-MM-DD,close", ...]      # app._da_kline（250根，30分钟缓存）
  "quotes": (codes) -> {code: {"price": float, ...} 或 {"error": ...}}  # app.fetch_quotes
  "names":  (codes) -> {code: name}                  # app._stock_names

本模块不 import app / psycopg2；只读计算，不建表不落库。
"""
from __future__ import annotations

import re
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor, as_completed

import trade_snapshot

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_CODES = 30     # 一次对比的代码上限（自选 ~35 只，留余量）


def normalize_codes(raw, cap: bool = True) -> list[str]:
    """'a,b,c'（中英文逗号均可）或 list -> 去空白、去重保序；cap=True 截到 MAX_CODES。

    build_comparison 用 cap=False 拿全量做 capped 判定，再自己截。
    """
    if raw is None:
        return []
    parts = raw.replace("，", ",").split(",") if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for p in parts:
        if p is None:
            continue
        c = str(p).strip()
        if c and c not in out:
            out.append(c)
    return out[:MAX_CODES] if cap else out


def parse_series(klines) -> list[tuple[str, float]]:
    """'YYYY-MM-DD,close' 行 -> 升序 [(date, close)]。坏行/非正价跳过。"""
    out: list[tuple[str, float]] = []
    for k in klines or []:
        parts = str(k).split(",")
        if len(parts) < 2:
            continue
        try:
            p = float(parts[1])
        except ValueError:
            continue
        d = parts[0][:10]
        if len(d) == 10 and p > 0:
            out.append((d, p))
    out.sort(key=lambda x: x[0])
    return out


def fetch_klines(kline_fn, codes) -> dict[str, list]:
    """并发取各票 K 线（≤8 workers，仿 daily_assets._fetch_prices）。

    失败/超时的票回 []（build_comparison 里给 ok:false 的理由），不拖垮整批。
    """
    out: dict[str, list] = {}
    if not codes:
        return out
    workers = min(8, len(codes))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(kline_fn, c): c for c in codes}
        try:
            for fut in as_completed(futs, timeout=120):
                c = futs[fut]
                try:
                    out[c] = fut.result() or []
                except Exception:
                    out[c] = []
        except Exception:
            pass
    for c in codes:
        out.setdefault(c, [])
    return out


def forward_fill(series: list[tuple[str, float]], dates: list[str]) -> list:
    """[(date, close)] 对齐到 dates 并前向填充：早于自身首日的为 None（断线），
    之后取 ≤date 的最近收盘（停牌/另一市场休市顺延）。"""
    ds = [d for d, _ in series]
    out: list = []
    for d in dates:
        i = bisect_right(ds, d) - 1
        out.append(series[i][1] if i >= 0 else None)
    return out


def ma_last(closes, n: int):
    """最近 n 个收盘的简单均线（SMA）；数据不足 n 根返回 None（不编造）。

    输入按时间升序的收盘序列（前复权，与 _da_kline 口径一致）。自选表
    MA5/10/20/30/60 列与潜在的对比场景共用这一个实现。
    """
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    if n <= 0 or not closes or len(closes) < n:
        return None
    return round(sum(float(c) for c in closes[-n:]) / n, 4)


def build_comparison(deps: dict, date: str, codes, today: str | None = None) -> dict:
    """区间波动对比主入口。date=YYYY-MM-DD 基准日；codes 已去重的列表。"""
    today = today or date
    all_codes = normalize_codes(codes, cap=False)
    capped = len(all_codes) > MAX_CODES
    codes = all_codes[:MAX_CODES]
    bad = {"ok": False, "date": date, "today": today, "items": [], "dates": [],
           "values": {}, "total_codes": len(all_codes), "capped": capped}
    if not DATE_RE.fullmatch(date or ""):
        return {**bad, "error": "date 格式应为 YYYY-MM-DD"}
    from datetime import datetime as _dt
    try:
        _dt.strptime(date, "%Y-%m-%d")
    except ValueError:
        return {**bad, "error": "date 不是有效日历日期"}
    if not codes:
        return {**bad, "error": "没有指定代码（勾选自选表或传 codes）"}

    kmap = fetch_klines(deps["klines"], codes)
    try:
        quotes = deps["quotes"](codes) or {}
    except Exception:
        quotes = {}
    try:
        names = deps["names"](codes) or {}
    except Exception:
        names = {}

    items: list[dict] = []
    for code in codes:
        raw = kmap.get(code)
        # parse_close_on 吃原始 "date,close" 行（别传解析后的元组——str(tuple) 会
        # 让日期带括号、全部行被静默跳过）；parse_series 负责窗口/极值用的结构化序列。
        base_price, base_date = trade_snapshot.parse_close_on(raw, date)
        series = parse_series(raw)
        if not base_price or not base_date:
            items.append({"code": code, "name": names.get(code, code), "ok": False,
                          "reason": "所选日期之前没有K线数据"})
            continue
        window = [(d, p) for d, p in series if base_date <= d <= today]
        if not window:
            items.append({"code": code, "name": names.get(code, code), "ok": False,
                          "reason": "基准日之后没有K线数据"})
            continue
        mx = max(window, key=lambda x: x[1])
        mn = min(window, key=lambda x: x[1])
        q = quotes.get(code) if isinstance(quotes.get(code), dict) else {}
        qprice = None
        try:
            v = float(q.get("price"))
            qprice = v if v > 0 else None
        except (TypeError, ValueError):
            qprice = None
        now_price = qprice if qprice is not None else window[-1][1]
        items.append({
            "code": code, "name": names.get(code, code), "ok": True,
            "base_price": round(base_price, 4), "base_date": base_date,
            "last_close": window[-1][1], "last_date": window[-1][0],
            "quote_price": qprice, "now_price": round(now_price, 4),
            "change_pct": round((now_price / base_price - 1) * 100, 2),
            "max_price": mx[1], "max_date": mx[0],
            "min_price": mn[1], "min_date": mn[0],
            "series": window,
        })

    ok_items = [it for it in items if it.get("ok")]
    dates = sorted({d for it in ok_items for d, _ in it["series"]})
    values = {it["code"]: forward_fill(it["series"], dates) for it in ok_items}
    for it in ok_items:
        it["series"] = None  # 已对齐进 values，单码原序列不再回传（省 payload）
    return {
        "ok": True, "date": date, "today": today,
        "items": items, "dates": dates, "values": values,
        "ok_count": len(ok_items), "failed_count": len(items) - len(ok_items),
        "total_codes": len(all_codes), "capped": capped,
    }
