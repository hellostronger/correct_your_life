"""BOLL / MACD / M头 / W底 形态识别（纯计算，2026-11-24）。

依据用户提供的三篇技术笔记：
  1. BOLL 收口/开口：带宽收窄=方向选择，波动放大/开口=本轮行情结束；
     配合成交量与 K 线形态提高胜率。
  2. M头（双重顶）：两峰、第一峰量更大且常穿上轨、第二峰难到上轨；
     第二峰长上影/三只乌鸦 + MACD 零轴上死叉；S1=跌破中轨，S2=回抽中轨。
  3. W底（双重底）：两谷、第二谷更高/持平/更低三种；BOLL 收口+中轨拐头+
     放量站上中轨=B1，突破上轨确认；回踩中轨=B2；MACD 零轴附近金叉最佳。

本模块只做「形态体检」，不产生交易指令、不改 t_trading 的 action。
输出里每个形态都带 `confidence`（满足了几条文章条件）与 `reasons`，
让上层决定是「提示」还是「忽略」，避免单指标假精确。

纯函数、无 IO、不 import app / psycopg2。bars 统一为
[{date, open, high, low, close, vol}]，按日期升序。
"""
from __future__ import annotations

import math

MIN_BARS = 60
M_HEAD_LOOK = 90
W_BOTTOM_LOOK = 90
RECENT_BARS = 15          # 第二峰/第二谷必须在最近 N 根内，否则只是历史形态
BREAK_RECENT = 5          # 破颈线/确认必须在最近 N 根内


# ---------------- 基础指标 ----------------

def sma(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(vals)
    run = 0.0
    for i, v in enumerate(vals):
        run += v
        if i >= n:
            run -= vals[i - n]
        if i >= n - 1:
            out[i] = run / n
    return out


def ema(vals: list[float], n: int) -> list[float]:
    k = 2.0 / (n + 1)
    out: list[float] = []
    e = None
    for v in vals:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


def boll_series(closes: list[float], n: int = 20, k: float = 2.0) -> list[dict | None]:
    out: list[dict | None] = [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        mid = sum(w) / n
        var = sum((x - mid) ** 2 for x in w) / n
        sd = math.sqrt(var)
        out[i] = {"mid": mid, "up": mid + k * sd, "lo": mid - k * sd}
    return out


def macd_series(closes: list[float], fast: int = 12, slow: int = 26,
                signal: int = 9) -> dict:
    e12, e26 = ema(closes, fast), ema(closes, slow)
    dif = [a - b for a, b in zip(e12, e26)]
    dea = ema(dif, signal)
    hist = [2 * (a - b) for a, b in zip(dif, dea)]
    return {"dif": dif, "dea": dea, "hist": hist}


def _pct_rank(vals: list[float], v: float) -> float:
    if not vals:
        return 50.0
    return sum(1 for x in vals if x <= v) / len(vals) * 100.0


def _norm_bars(bars) -> list[dict]:
    out = []
    for b in bars or []:
        try:
            o, h, l, c = (float(b["open"]), float(b["high"]),
                          float(b["low"]), float(b["close"]))
        except (TypeError, ValueError, KeyError):
            continue
        if min(o, h, l, c) <= 0 or h < l:
            continue
        try:
            vol = float(b.get("vol") or b.get("volume") or 0.0)
        except (TypeError, ValueError):
            vol = 0.0
        out.append({"date": str(b.get("date") or "")[:10], "open": o, "high": h,
                    "low": l, "close": c, "vol": vol})
    out.sort(key=lambda x: x["date"])
    return out


# ---------------- 状态 ----------------

def boll_state(closes: list[float], look: int = 120, n: int = 20) -> dict | None:
    series = boll_series(closes, n)
    if not series or series[-1] is None:
        return None
    cur = series[-1]
    width = (cur["up"] - cur["lo"]) / cur["mid"] * 100 if cur["mid"] else 0.0
    widths = [((b["up"] - b["lo"]) / b["mid"] * 100)
              for b in series[-look:] if b and b["mid"]]
    if widths and max(widths) - min(widths) < 1e-9:
        pct = 0.0          # 完全横盘：带宽零波动，按收口处理
    else:
        pct = _pct_rank(widths, width)
    if pct <= 20:
        state = "squeeze"
    elif pct >= 80:
        state = "expand"
    else:
        state = "normal"
    c = closes[-1]
    pos = ("above_upper" if c > cur["up"] else "upper_mid" if c > cur["mid"]
           else "mid_lower" if c > cur["lo"] else "below_lower")
    m3 = series[-3]["mid"] if len(series) >= 3 and series[-3] else None
    turn = "flat"
    if m3:
        if cur["mid"] > m3 * 1.001:
            turn = "up"
        elif cur["mid"] < m3 * 0.999:
            turn = "down"
    return {"mid": round(cur["mid"], 4), "up": round(cur["up"], 4),
            "lo": round(cur["lo"], 4), "width": round(width, 2),
            "width_pct": round(pct, 1), "state": state, "pos": pos,
            "mid_turn": turn}


def macd_state(closes: list[float], look: int = 10) -> dict | None:
    m = macd_series(closes)
    dif, dea = m["dif"], m["dea"]
    cross, cross_i = "none", None
    for i in range(max(1, len(closes) - look), len(closes)):
        if dif[i - 1] >= dea[i - 1] and dif[i] < dea[i]:
            cross, cross_i = "death", i
        elif dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]:
            cross, cross_i = "golden", i
    above = (dif[cross_i] + dea[cross_i]) / 2 > 0 if cross_i is not None else None
    return {"dif": round(dif[-1], 4), "dea": round(dea[-1], 4),
            "hist": round(m["hist"][-1], 4), "cross": cross,
            "cross_age": (len(closes) - 1 - cross_i) if cross_i is not None else None,
            "above_zero": above,
            "now_above_zero": (dif[-1] + dea[-1]) / 2 > 0}


# ---------------- 形态 ----------------

def _pivot_highs(vals: list[float], w: int = 3) -> list[int]:
    return [i for i in range(w, len(vals) - w)
            if vals[i] >= max(vals[i - w:i + w + 1])]


def _pivot_lows(vals: list[float], w: int = 3) -> list[int]:
    return [i for i in range(w, len(vals) - w)
            if vals[i] <= min(vals[i - w:i + w + 1])]


def _upper_shadow(b: dict) -> float:
    rng = b["high"] - b["low"]
    if rng <= 0:
        return 0.0
    return (b["high"] - max(b["open"], b["close"])) / rng


def _three_crows(bars: list[dict]) -> bool:
    if len(bars) < 3:
        return False
    last = bars[-3:]
    return (all(b["close"] < b["open"] for b in last)
            and last[0]["close"] > last[1]["close"] > last[2]["close"])


def _three_soldiers(bars: list[dict]) -> bool:
    if len(bars) < 3:
        return False
    last = bars[-3:]
    return (all(b["close"] > b["open"] for b in last)
            and last[0]["close"] < last[1]["close"] < last[2]["close"])


def detect_m_head(bars: list[dict], look: int = M_HEAD_LOOK) -> dict | None:
    """M头（双重顶）。返回 None 或带 state/confidence/reasons 的 dict。"""
    n = len(bars)
    if n < MIN_BARS:
        return None
    base = max(0, n - look)
    seg = bars[base:]
    highs = [b["high"] for b in seg]
    lows = [b["low"] for b in seg]
    closes = [b["close"] for b in seg]
    vols = [b["vol"] for b in seg]
    boll = boll_series(closes)
    macd = macd_series(closes)
    ph = [i for i in _pivot_highs(highs) if 4 <= i <= len(seg) - 3]
    best = None
    for ai in range(len(ph)):
        for bi in range(ai + 1, len(ph)):
            i, j = ph[ai], ph[bi]
            if j - i < 5 or j - i > 45:
                continue
            if len(seg) - 1 - j > RECENT_BARS:
                continue
            p1, p2 = highs[i], highs[j]
            if p1 <= 0 or p2 <= 0 or p2 > p1 * 1.02:
                continue
            if abs(p1 / p2 - 1) > 0.06:
                continue
            trough = min(lows[i:j + 1])
            if trough <= 0 or trough > min(p1, p2) * 0.97:
                continue
            reasons, met = [], 0
            # 1) 第一峰在布林上轨、第二峰到不了上轨
            b1i, b2i = boll[i], boll[j]
            if b1i and b2i and p1 >= b1i["up"] and p2 < b2i["up"]:
                met += 1
                reasons.append("第一峰站上/触及上轨，第二峰未到上轨")
            # 2) 第一峰量 > 第二峰量
            if vols[i] and vols[j] and vols[i] >= vols[j] * 1.1:
                met += 1
                reasons.append("第一峰成交量明显大于第二峰")
            # 3) MACD 死叉（尽量零轴上方）
            cross_i = None
            for k in range(max(1, j - 2), min(len(seg), j + 9)):
                if macd["dif"][k - 1] >= macd["dea"][k - 1] and macd["dif"][k] < macd["dea"][k]:
                    cross_i = k
                    break
            if cross_i is not None:
                met += 1
                above = (macd["dif"][cross_i] + macd["dea"][cross_i]) / 2 > 0
                reasons.append("MACD 死叉" + ("（零轴上方）" if above else "（零轴下方，弱）"))
            # 4) 第二峰长上影或之后三只乌鸦
            if _upper_shadow(seg[j]) >= 0.4 or _three_crows(seg[j + 1:] or seg[-3:]):
                met += 1
                reasons.append("第二峰长上影/随后三只乌鸦")
            # 5) 已跌破颈线
            break_i = None
            for k in range(j + 1, len(seg)):
                if closes[k] < trough:
                    break_i = k
                    break
            if break_i is not None:
                met += 1
                reasons.append("已跌破颈线 %.4f" % trough)
            conf = met / 5.0
            age = len(seg) - 1 - j
            if break_i is not None:
                since = len(seg) - 1 - break_i
                state = "confirmed" if since <= BREAK_RECENT else "old_break"
            elif closes[-1] < p2 * 0.97:
                state = "forming"
                since = None
            else:
                state = "watch"
                since = None
            if state == "watch":
                continue
            item = {
                "state": state, "p1": round(p1, 4), "p2": round(p2, 4),
                "neckline": round(trough, 4), "age": age,
                "bars_since_break": since, "confidence": round(conf, 2),
                "reasons": reasons,
                "invalidation": "收盘重新站上颈线 %.4f 或第二峰 %.4f" % (trough, p2),
                "vol_confirm": vols[i] >= vols[j] * 1.1 if (vols[i] and vols[j]) else False,
            }
            rank = {"confirmed": 3, "forming": 2, "old_break": 1}[state]
            if best is None or (rank, conf, age) > (best["_rank"], best["confidence"], -best["age"]):
                item["_rank"] = rank
                best = item
    if best:
        best.pop("_rank", None)
    return best


def detect_w_bottom(bars: list[dict], look: int = W_BOTTOM_LOOK) -> dict | None:
    """W底（双重底）。返回 None 或带 state/confidence/reasons 的 dict。"""
    n = len(bars)
    if n < MIN_BARS:
        return None
    base = max(0, n - look)
    seg = bars[base:]
    highs = [b["high"] for b in seg]
    lows = [b["low"] for b in seg]
    closes = [b["close"] for b in seg]
    vols = [b["vol"] for b in seg]
    boll = boll_series(closes)
    macd = macd_series(closes)
    pl = [i for i in _pivot_lows(lows) if 4 <= i <= len(seg) - 3]
    best = None
    for ai in range(len(pl)):
        for bi in range(ai + 1, len(pl)):
            i, j = pl[ai], pl[bi]
            if j - i < 5 or j - i > 45:
                continue
            if len(seg) - 1 - j > RECENT_BARS:
                continue
            p1, p2 = lows[i], lows[j]
            if p1 <= 0 or p2 <= 0 or p2 < p1 * 0.98:
                continue
            if abs(p1 / p2 - 1) > 0.06:
                continue
            peak = max(highs[i:j + 1])
            if peak <= max(p1, p2) * 1.03:
                continue
            reasons, met = [], 0
            # 1) 第一谷在下轨、第二谷抬离下轨
            b1i, b2i = boll[i], boll[j]
            if b1i and b2i and p1 <= b1i["lo"] and p2 > b2i["lo"]:
                met += 1
                reasons.append("第一谷触及下轨，第二谷抬离下轨")
            # 2) 放量站上中轨（B1 的量能条件）
            vol_ma20 = sma(vols, 20)
            b1_i = None
            for k in range(j + 1, len(seg)):
                if closes[k] > boll[k]["mid"] and vols[k] and vol_ma20[k] \
                        and vols[k] >= vol_ma20[k] * 1.2:
                    b1_i = k
                    break
            if b1_i is not None:
                met += 1
                reasons.append("放量站上中轨（B1 量能）")
            # 3) 中轨拐头向上
            mid_turn_up = bool(len(seg) >= 3 and boll[-1] and boll[-3]
                               and boll[-1]["mid"] > boll[-3]["mid"] * 1.001)
            if mid_turn_up:
                met += 1
                reasons.append("中轨拐头向上")
            # 4) MACD 金叉（尽量零轴附近）
            cross_i = None
            for k in range(max(1, j - 2), len(seg)):
                if macd["dif"][k - 1] <= macd["dea"][k - 1] and macd["dif"][k] > macd["dea"][k]:
                    cross_i = k
                    break
            if cross_i is not None:
                met += 1
                near_zero = abs((macd["dif"][cross_i] + macd["dea"][cross_i]) / 2) <= closes[-1] * 0.03
                reasons.append("MACD 金叉" + ("（零轴附近）" if near_zero else ""))
            # 5) 已站上中轨/上轨
            cur = closes[-1]
            above_mid = boll[-1] and cur > boll[-1]["mid"]
            above_up = boll[-1] and cur > boll[-1]["up"]
            if above_mid:
                met += 1
                reasons.append("现价站上中轨" + ("并突破上轨" if above_up else ""))
            conf = met / 5.0
            age = len(seg) - 1 - j
            if above_up:
                state = "b1_confirmed"
            elif above_mid and b1_i is not None and mid_turn_up:
                state = "b1"
            elif above_mid and cur >= boll[-1]["mid"] * 0.985 \
                    and max(closes[-10:]) > max((b["up"] for b in boll[-10:] if b), default=0):
                state = "b2"
            elif cur < (boll[-1]["mid"] if boll[-1] else cur):
                state = "forming"
            else:
                state = "watch"
            if state == "watch":
                continue
            item = {
                "state": state, "p1": round(p1, 4), "p2": round(p2, 4),
                "neckline": round(peak, 4), "age": age,
                "confidence": round(conf, 2), "reasons": reasons,
                "invalidation": "收盘跌破第二谷 %.4f" % p2,
            }
            rank = {"b1_confirmed": 4, "b1": 3, "b2": 2, "forming": 1}[state]
            if best is None or (rank, conf, age) > (best["_rank"], best["confidence"], -best["age"]):
                item["_rank"] = rank
                best = item
    if best:
        best.pop("_rank", None)
    return best


def analyze(bars) -> dict:
    """完整形态体检。返回 {ok, bars, boll, macd, m_head, w_bottom, warnings, signals}。"""
    bars = _norm_bars(bars)
    if len(bars) < MIN_BARS:
        return {"ok": False, "error": "K线不足 %d 根（%d）" % (MIN_BARS, len(bars)),
                "bars": len(bars)}
    closes = [b["close"] for b in bars]
    boll = boll_state(closes)
    macd = macd_state(closes)
    mh = detect_m_head(bars)
    wb = detect_w_bottom(bars)
    warnings, signals = [], []
    if mh and mh["state"] in ("confirmed", "forming"):
        warnings.append({
            "kind": "m_head", "state": mh["state"],
            "text": "M头%s（颈线 %.4f，现价 %.4f，置信度 %.0f%%）" % (
                "破颈线" if mh["state"] == "confirmed" else "形成中",
                mh["neckline"], bars[-1]["close"], mh["confidence"] * 100),
            "detail": mh,
        })
    if wb and wb["state"] in ("b1_confirmed", "b1", "b2"):
        signals.append({
            "kind": "w_bottom", "state": wb["state"],
            "text": "W底%s（颈线 %.4f，现价 %.4f，置信度 %.0f%%）" % (
                {"b1_confirmed": "B1确认", "b1": "B1", "b2": "B2"}[wb["state"]],
                wb["neckline"], bars[-1]["close"], wb["confidence"] * 100),
            "detail": wb,
        })
    if boll and boll["state"] == "squeeze":
        warnings.append({"kind": "boll", "state": "squeeze",
                         "text": "BOLL 收口（带宽分位 %.0f%%），方向待选择" % boll["width_pct"],
                         "detail": boll})
    if boll and boll["state"] == "expand" and boll["pos"] in ("above_upper", "upper_mid"):
        warnings.append({"kind": "boll", "state": "expand",
                         "text": "BOLL 开口（带宽分位 %.0f%%），高位波动放大" % boll["width_pct"],
                         "detail": boll})
    return {"ok": True, "bars": len(bars), "boll": boll, "macd": macd,
            "m_head": mh, "w_bottom": wb,
            "warnings": warnings, "signals": signals,
            "close": bars[-1]["close"], "date": bars[-1]["date"]}
