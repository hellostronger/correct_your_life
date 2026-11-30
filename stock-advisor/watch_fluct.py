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
from datetime import datetime as _dt, timedelta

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


def perf_row(klines, d1: str, nodes=None, price=None, freq: str = "daily",
             dca: int = 100) -> dict:
    """自选表区间涨幅列：今年以来(d1) / 政策节点对比(nodes) / 距 d1 以来最高点 / 定投。

    klines: /kline 的 "date[,close[,high]]" 行（f51,f53,f54，2 字段兼容旧口径）。
    nodes: [{"label","date"}] 政策节点对比列（924行情/关税冲击/降两融…，
           **2026-11-29 用户要求**：924 是政策性救市节点，把重大政策日都加进对比；
           旧 d2 单基准 = nodes 单元素的特殊情形）。节点上限 10。
    口径（勿改）：
    - 基准价 = ≤ 基准日的最后一根**收盘**（周末/节假日自然回看，复用
      trade_snapshot.parse_close_on；d1=年初即「较上年末收盘」的 YTD 惯例）；
    - 区间最高 = date ≥ d1 的最高价（有 f54 用盘中最高，缺 f54 退收盘；
      前复权口径，与涨幅同源）；
    - 定投：自 d1 起，**daily=每个交易日 / weekly=每周第一个交易日 /
      monthly=每月第一个交易日** 按收盘价买 `dca` 股；
      收益率 = 现价 / 定投日均价 − 1（等价 (现值−投入)/投入），未计佣金；
    - 现价优先用实时 quote，缺了退最后一根收盘，绝不编造；
    - 数据不足（新股早于基准日上市 / 无K线）→ 对应项 None，诚实显示 —。
    基准日/节点日非法 / freq 非法 / dca 非正整数 → ValueError（端点层已校验，兜底防脏）。
    """
    for v, name in [(d1, "基准日1")] + [
            (nd.get("date"), f"节点[{nd.get('label')}]") for nd in (nodes or [])]:
        s = str(v or "")
        if not DATE_RE.fullmatch(s):
            raise ValueError(f"{name}格式应为 YYYY-MM-DD：{v}")
        try:
            _dt.strptime(s, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"{name}不是真实日历日期：{v}")
    if len(nodes or []) > 10:
        raise ValueError("政策节点最多 10 个")
    if freq not in ("daily", "weekly", "monthly"):
        raise ValueError(f"定投频率只支持 daily/weekly/monthly：{freq}")
    try:
        per = int(dca)
    except (TypeError, ValueError):
        raise ValueError(f"定投每次股数应为正整数：{dca}")
    if per <= 0 or per > 100000:
        raise ValueError("定投每次股数应在 1~100000")
    rows: list[tuple[str, float, float | None]] = []
    for k in klines or []:
        parts = str(k).split(",")
        if len(parts) < 2:
            continue
        d = parts[0][:10]
        try:
            c = float(parts[1])
        except ValueError:
            continue
        if len(d) != 10 or c <= 0:
            continue
        h = None
        if len(parts) > 2:
            try:
                hv = float(parts[2])
                h = hv if hv > 0 else None
            except ValueError:
                h = None
        rows.append((d, c, h))
    rows.sort(key=lambda x: x[0])
    if not rows:
        return {"ok": False, "reason": "无K线数据",
                "chg1": None, "chg2": None, "gap": None}
    now_px = price if (isinstance(price, (int, float)) and price > 0) else rows[-1][1]
    out: dict = {"ok": True}

    def base(dstr: str):
        cand = [r for r in rows if r[0] <= dstr]
        return cand[-1] if cand else None

    b1 = base(d1)
    out["chg1"] = round((now_px / b1[1] - 1) * 100, 2) if b1 else None
    out["chg1_date"] = b1[0] if b1 else None
    out["chg1_px"] = round(b1[1], 4) if b1 else None
    # 政策节点对比列：每节点独立算「现价较该日收盘涨跌」（口径同 chg1）
    out["nodes"] = []
    for nd in (nodes or []):
        b = base(str(nd.get("date") or ""))
        out["nodes"].append({
            "label": str(nd.get("label") or "")[:12],
            "date": str(nd.get("date") or ""),
            "chg": round((now_px / b[1] - 1) * 100, 2) if b else None,
            "base_date": b[0] if b else None,
            "base_px": round(b[1], 4) if b else None,
        })
    # 股价同比（2026-11-29 用户要求）：现价较「最后一根K线日期 − 365 天」的收盘。
    # 基准日自然回看（≤date 末根）；历史不足一年（新股）→ None 不编造。
    try:
        yoy_target = (_dt.strptime(rows[-1][0], "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
    except ValueError:
        yoy_target = None
    yb = base(yoy_target) if yoy_target else None
    out["yoy"] = round((now_px / yb[1] - 1) * 100, 2) if yb else None
    out["yoy_date"] = yb[0] if yb else None
    out["yoy_px"] = round(yb[1], 4) if yb else None

    win = [r for r in rows if r[0] >= d1]
    if win:
        hi = max(win, key=lambda r: (r[2] if r[2] is not None else r[1]))
        hv = hi[2] if hi[2] is not None else hi[1]
        out["high"] = round(hv, 4)
        out["high_date"] = hi[0]
        out["gap"] = round((now_px / hv - 1) * 100, 2)
        # 定投采样（2026-11-28 用户要求频率/股数可自定义）：金额为该票计价货币
        # （前复权价 × 股数），未计佣金（系统一贯口径）。
        if freq == "daily":
            picks = win
        elif freq == "weekly":
            picks, last_key = [], None
            for r in win:
                key = _dt.strptime(r[0], "%Y-%m-%d").isocalendar()[:2]
                if key != last_key:
                    picks.append(r)
                    last_key = key
        else:   # monthly
            picks, last_key = [], None
            for r in win:
                key = r[0][:7]
                if key != last_key:
                    picks.append(r)
                    last_key = key
        total = sum(r[1] for r in picks)
        n = len(picks)
        out["dca_days"] = n                 # 定投次数
        out["dca_start"] = picks[0][0]      # 实际起始 = 窗内第一个定投日
        out["dca_per"] = per
        out["dca_freq"] = freq
        out["dca_shares"] = n * per
        out["dca_cost"] = round(total * per, 2)
        out["dca_value"] = round(now_px * n * per, 2)
        out["dca_ret"] = round((now_px / (total / n) - 1) * 100, 2)
    else:
        out["high"] = out["high_date"] = out["gap"] = None
        out["dca_days"] = out["dca_shares"] = out["dca_start"] = None
        out["dca_cost"] = out["dca_value"] = out["dca_ret"] = None
    return out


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
    from datetime import datetime as _dt, timedelta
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
