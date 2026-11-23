"""tech_patterns.py 离线测试：纯合成 K 线，不联网、不碰库、不 import app。
跑法：cd stock-advisor && python tech_patterns_test.py
"""
import sys
from datetime import date, timedelta

import tech_patterns as tp

N = 0
FAILS = []


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


def _bars(closes, vols=None):
    vols = vols or [1000.0] * len(closes)
    out = []
    d0 = date(2025, 1, 1)
    for i, c in enumerate(closes):
        out.append({"date": (d0 + timedelta(days=i)).isoformat(),
                    "open": c * 0.995, "high": c * 1.01,
                    "low": c * 0.99, "close": c, "vol": vols[i]})
    return out


def _m_head_bars(p2_at=112, n=125):
    closes = []
    for i in range(n):
        if i <= 50:
            closes.append(80 + i * 0.2)
        elif i <= 85:
            closes.append(90 + (i - 50) * 0.57)
        elif i <= 95:
            closes.append(110 - (i - 85) * 1.0)
        elif i <= p2_at:
            closes.append(100 + (i - 95) * (8.0 / max(1, p2_at - 95)))
        else:
            closes.append(108 - (i - p2_at) * 1.0)
    vols = [1000.0] * n
    vols[85] = 2000.0
    vols[p2_at] = 1200.0
    return _bars(closes, vols)


def _w_bottom_bars(n=125):
    closes = []
    for i in range(n):
        if i <= 50:
            closes.append(120 - i * 0.2)
        elif i <= 85:
            closes.append(110 - (i - 50) * 0.57)
        elif i <= 95:
            closes.append(90 + (i - 85) * 1.0)
        elif i <= 112:
            closes.append(100 - (i - 95) * 0.53)
        else:
            closes.append(91 + (i - 112) * 1.5)
    vols = [1000.0] * n
    vols[105] = 1800.0
    return _bars(closes, vols)


def test_boll():
    flat = [100.0] * 60
    st = tp.boll_state(flat)
    ck(st["state"] == "squeeze", "横盘 -> BOLL 收口")
    ck(st["width_pct"] <= 20, "收口分位 <=20")
    up = [100.0] * 50 + [103 + i * 3 for i in range(10)]   # 横盘后加速突破
    st2 = tp.boll_state(up)
    ck(st2["state"] == "expand", "横盘后加速 -> BOLL 开口")
    ck(st2["pos"] == "above_upper", "价格在上轨上方")
    ck(st2["mid_turn"] == "up", "中轨拐头向上")


def test_macd():
    down = [100 - i * 0.5 for i in range(60)]
    up = down + [70 + i * 1.5 for i in range(20)]
    m = tp.macd_state(up, look=20)
    ck(m["cross"] == "golden", "下跌转上涨 -> MACD 金叉")
    ck(m["cross_age"] is not None and 0 <= m["cross_age"] <= 20, "金叉年龄合理")
    down2 = [80 + i * 0.5 for i in range(60)]
    up2 = down2 + [110 - i * 1.5 for i in range(20)]
    m2 = tp.macd_state(up2, look=20)
    ck(m2["cross"] == "death", "上涨转下跌 -> MACD 死叉")


def test_m_head():
    bars = _m_head_bars()
    mh = tp.detect_m_head(bars)
    ck(mh is not None, "合成 M头 能识别")
    if mh:
        ck(mh["state"] == "confirmed", "跌破颈线 -> confirmed")
        ck(abs(mh["p1"] - 112.1) < 3, "第一峰价格")
        ck(abs(mh["p2"] - 108.0) < 3, "第二峰价格")
        ck(mh["confidence"] >= 0.4, "置信度 >=0.4")
        ck(any("跌破颈线" in r for r in mh["reasons"]), "理由含跌破颈线")
        ck(mh["age"] <= 15, "第二峰在最近 15 根内")
    out = tp.analyze(bars)
    ck(out["ok"] and any(w["kind"] == "m_head" for w in out["warnings"]),
       "analyze 输出 M头 warning")


def test_w_bottom():
    bars = _w_bottom_bars()
    wb = tp.detect_w_bottom(bars)
    ck(wb is not None, "合成 W底 能识别")
    if wb:
        ck(wb["state"] in ("b1", "b1_confirmed", "b2"), "W底出现 B1/B2")
        ck(abs(wb["p1"] - 90.0) < 3 and abs(wb["p2"] - 91.0) < 3, "两谷价格")
        ck(wb["confidence"] >= 0.3, "置信度 >=0.3")
        ck(wb["age"] <= 15, "第二谷在最近 15 根内")
    out = tp.analyze(bars)
    ck(out["ok"] and any(s["kind"] == "w_bottom" for s in out["signals"]),
       "analyze 输出 W底 signal")


def test_old_pattern():
    bars = _m_head_bars(p2_at=90, n=125)   # 第二峰在 34 根前
    mh = tp.detect_m_head(bars)
    ck(mh is None or mh["state"] == "old_break", "旧 M头 不当作当前信号")
    out = tp.analyze(bars)
    ck(not any(w["kind"] == "m_head" for w in out["warnings"]),
       "analyze 不把旧 M头 放进 warnings")


def test_no_pattern():
    bars = _bars([60 + i * 0.5 for i in range(100)])
    mh = tp.detect_m_head(bars)
    ck(mh is None, "单边上涨不硬造 M头")
    out = tp.analyze(bars)
    ck(out["ok"] and not any(w["kind"] == "m_head" for w in out["warnings"]),
       "单边上涨无 M头 warning")


def test_short_bars():
    out = tp.analyze(_bars([10.0] * 30))
    ck(out["ok"] is False and "不足" in out["error"], "K线不足明确报错")


def test_invalidation():
    bars = _m_head_bars()
    mh = tp.detect_m_head(bars)
    ck(mh and "重新站上颈线" in mh["invalidation"], "M头失效条件")
    wb = tp.detect_w_bottom(_w_bottom_bars())
    ck(wb and "跌破第二谷" in wb["invalidation"], "W底失效条件")


if __name__ == "__main__":
    for fn in (test_boll, test_macd, test_m_head, test_w_bottom,
               test_old_pattern, test_no_pattern, test_short_bars, test_invalidation):
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{N - len(FAILS)}/{N} 通过")
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
