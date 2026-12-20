# -*- coding: utf-8 -*-
"""intraday_assets 离线测试：纯 stub，不联网不碰库不 import app。

跑法：D:\\Python312\\python.exe intraday_assets_test.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import intraday_assets as IA  # noqa: E402

_PASS = 0
_FAIL = []


def ck(cond, label):
    global _PASS
    if cond:
        _PASS += 1
        print("PASS", label)
    else:
        _FAIL.append(label)
        print("FAIL", label)


def close(a, b, tol=0.02, label=""):
    ck(a is not None and b is not None and abs(a - b) <= tol,
       "%s (%r vs %r)" % (label, a, b))


def deps(**kw):
    d = {
        "trades_on_day": lambda: [],
        "close_positions": lambda: {},
        "close_cash_cny": lambda: 0.0,
        "prev_close_total_cny": lambda: None,
        "minute_prices": lambda code: [],
        "fx": lambda: 0.85,
        "now_hhmm": lambda: None,
    }
    d.update(kw)
    return d


# ---------------- norm_hhmm ----------------
ck(IA.norm_hhmm("09:35") == "09:35", "norm_hhmm 标准格式")
ck(IA.norm_hhmm("09:35:12") == "09:35", "norm_hhmm 带秒")
ck(IA.norm_hhmm("2026-11-28 10:01:00") == "10:01", "norm_hhmm 带日期前缀")
ck(IA.norm_hhmm("") == "09:30" and IA.norm_hhmm(None) == "09:30", "norm_hhmm 空 -> 开盘")
ck(IA.norm_hhmm("00:00") == "09:30" and IA.norm_hhmm("00:00:00") == "09:30",
   "norm_hhmm 00:00 -> 开盘（老成交无时刻）")
ck(IA.norm_hhmm("bad") == "09:30" and IA.norm_hhmm("25:70") == "09:30",
   "norm_hhmm 坏值 -> 开盘")

# ---------------- 场景1：无成交日，单票重演 ----------------
PX1 = [("09:30", 9.5), ("10:00", 10.0), ("10:30", 10.5)]
r = IA.build_intraday(deps(
    close_positions=lambda: {"600001": 100},
    close_cash_cny=lambda: 50000.0,
    prev_close_total_cny=lambda: 49800.0,
    minute_prices=lambda c: PX1,
), "2026-11-27")
ck(r["ready"], "S1 ready")
ck(len(r["points"]) == 3, "S1 三点")
close(r["points"][0]["total_cny"], 100 * 9.5 + 50000, label="S1 09:30 total")
close(r["points"][2]["total_cny"], 100 * 10.5 + 50000, label="S1 10:30 total")
close(r["points"][2]["mv_cny"], 1050, label="S1 mv")
close(r["points"][2]["cash_cny"], 50000, label="S1 cash")
close(r["change_vs_prev_close_cny"], 51050 - 49800, label="S1 较昨收")
close(r["change_vs_open_cny"], 51050 - 50950, label="S1 较开盘")
ck(r["price_complete"] and r["missing_codes"] == [], "S1 缺价清零")
ck(r["peak"]["t"] == "10:30" and r["lowest"]["t"] == "09:30", "S1 峰谷")

# ---------------- 场景2：盘中买入（成交前不计入） ----------------
TRADES2 = [{"code": "600001", "side": "buy", "price": 10.0, "shares": 200,
            "hhmm": "10:00", "is_hk": False}]
r = IA.build_intraday(deps(
    trades_on_day=lambda: TRADES2,
    close_positions=lambda: {"600001": 200},
    close_cash_cny=lambda: 48000.0,
    prev_close_total_cny=lambda: 49800.0,
    minute_prices=lambda c: PX1,
), "2026-11-27")
close(r["points"][0]["total_cny"], 50000, label="S2 09:30 未买入=纯现金50000")
close(r["points"][1]["total_cny"], 200 * 10.0 + 48000, label="S2 10:00 买入后")
close(r["points"][2]["total_cny"], 200 * 10.5 + 48000, label="S2 10:30")
close(r["points"][1]["cash_cny"], 48000, label="S2 现金扣减")
ck(r["change_vs_prev_close_cny"] is not None, "S2 较昨收存在")

# ---------------- 场景3：港股卖出（现金差 ×fx） ----------------
TRADES3 = [{"code": "00100", "side": "sell", "price": 2.0, "shares": 100,
            "hhmm": "11:00", "is_hk": True}]
PX3 = [("09:30", 2.0), ("11:00", 2.2), ("15:00", 2.4)]
r = IA.build_intraday(deps(
    trades_on_day=lambda: TRADES3,
    close_positions=lambda: {},
    close_cash_cny=lambda: 10000.0 + 100 * 2.0 * 0.85,   # 收盘现金含卖出回笼
    minute_prices=lambda c: PX3,
), "2026-11-27")
ck(len(r["codes_used"]) == 1 and r["codes_used"][0] == "00100", "S3 港股参与")
close(r["points"][0]["cash_cny"], 10000.0, label="S3 开盘现金（回退卖出款）")
# 11:00 前：持股 100（开盘有、11:00 卖出）×2.0/2.2 + 10000
close(r["points"][0]["mv_cny"], 100 * 2.0 * 0.85, label="S3 09:30 mv 含港股fx")
close(r["points"][1]["cash_cny"], 10000 + 170, label="S3 11:00 现金回笼×fx")
close(r["points"][2]["mv_cny"], 0.0, label="S3 15:00 卖清后 mv=0")

# ---------------- 场景4：缺价票剔除并点名 ----------------
r = IA.build_intraday(deps(
    close_positions=lambda: {"600001": 100, "00100": 200},
    close_cash_cny=lambda: 50000.0,
    minute_prices=lambda c: PX1 if c == "600001" else [],
), "2026-11-27")
ck(r["ready"] and r["missing_codes"] == ["00100"], "S4 缺价票点名")
ck(r["price_complete"] is False, "S4 price_complete=False")
close(r["points"][0]["mv_cny"], 950.0, label="S4 mv 只含有价票")
ck(any("00100" in n for n in r["notes"]), "S4 notes 提到缺价票")

# ---------------- 场景5：盘中买入又全部卖出（开盘/收盘都是0）缺价也要点名 ----------------
TRADES5 = [{"code": "600002", "side": "buy", "price": 5.0, "shares": 100,
            "hhmm": "10:00", "is_hk": False},
           {"code": "600002", "side": "sell", "price": 5.2, "shares": 100,
            "hhmm": "14:00", "is_hk": False}]
PX5 = [("09:30", 9.5), ("10:00", 10.0), ("10:30", 10.5), ("14:00", 10.5)]
r = IA.build_intraday(deps(
    trades_on_day=lambda: TRADES5,
    close_positions=lambda: {"600001": 100},
    close_cash_cny=lambda: 50020.0,   # 50000 - 500(买) + 520(卖)
    minute_prices=lambda c: PX5 if c == "600001" else [],
), "2026-11-27")
ck("600002" in r["missing_codes"], "S5 日内往返票缺价也点名")
# 现金阶梯：开盘 50000，10:00 -500，14:00 +520
close(r["points"][0]["cash_cny"], 50000.0, label="S5 开盘现金")
p10 = [p for p in r["points"] if p["t"] == "10:00"]
close(p10[0]["cash_cny"], 49500.0, label="S5 10:00 买入扣现")
p14 = [p for p in r["points"] if p["t"] == "14:00"]
close(p14[0]["cash_cny"], 50020.0, label="S5 14:00 卖出回笼")

# ---------------- 场景6：无时刻成交归 09:30 ----------------
TRADES6 = [{"code": "600001", "side": "buy", "price": 9.0, "shares": 100,
            "hhmm": "", "is_hk": False}]
r = IA.build_intraday(deps(
    trades_on_day=lambda: TRADES6,
    close_positions=lambda: {"600001": 100},
    close_cash_cny=lambda: 49100.0,   # 50000 - 900
    minute_prices=lambda c: PX1,
), "2026-11-27")
# 09:30 时已买入（归开盘）：mv=100*9.5? 09:30 价 9.5、持仓 100、现金 49100
close(r["points"][0]["mv_cny"], 950.0, label="S6 09:30 已持有（无时刻->开盘）")
close(r["points"][0]["cash_cny"], 49100.0, label="S6 09:30 现金已扣")

# ---------------- 场景7：前向填充（网格=价格时刻并集，A 的价在 B 的时刻上沿用） ----------------
PX7A = [("09:30", 10.0), ("10:00", 12.0)]
PX7B = [("09:32", 5.0)]
r = IA.build_intraday(deps(
    close_positions=lambda: {"600001": 100, "600002": 100},
    close_cash_cny=lambda: 0.0,
    minute_prices=lambda c: PX7A if c == "600001" else PX7B,
), "2026-11-27")
p0932 = [p for p in r["points"] if p["t"] == "09:32"]
ck(bool(p0932) and abs(p0932[0]["mv_cny"] - (100 * 10.0 + 100 * 5.0)) < 0.02,
   "S7 09:32 A 回填 09:30 价 + B 首价")
p1000 = [p for p in r["points"] if p["t"] == "10:00"]
ck(bool(p1000) and abs(p1000[0]["mv_cny"] - (100 * 12.0 + 100 * 5.0)) < 0.02,
   "S7 10:00 B 前向填充 5.0")

# ---------------- 场景8：坏行忽略 ----------------
r = IA.build_intraday(deps(
    close_positions=lambda: {"600001": 100},
    close_cash_cny=lambda: 0.0,
    minute_prices=lambda c: [("09:30", 10.0), ("09:40", 0), ("09:41", -5),
                             ("09:45", "bad"), ("10:00", 11.0)],
), "2026-11-27")
ck(all(p["t"] in ("09:30", "10:00") for p in r["points"]), "S8 坏价剔除")
ck(r["ready"], "S8 ready")

# ---------------- 场景9：prev_close None / stale_min ----------------
r = IA.build_intraday(deps(
    close_positions=lambda: {"600001": 100},
    close_cash_cny=lambda: 0.0,
    minute_prices=lambda c: PX1,
    now_hhmm=lambda: "11:00",
), "2026-11-27")
ck(r["change_vs_prev_close_cny"] is None, "S9 无昨收基线 -> None")
ck(r["stale_min"] == 30, "S9 stale_min = now - last 点")

# ---------------- 场景10：错误路径 ----------------
r = IA.build_intraday(deps(), "2026-11-31")
ck(not r["ready"] and "日历日" in (r["error"] or ""), "S10 坏日期拒绝")
r = IA.build_intraday(deps(fx=lambda: None), "2026-11-27")
ck(not r["ready"], "S10 fx 异常拒绝")
r = IA.build_intraday(deps(minute_prices=lambda c: [], close_positions=lambda: {"600001": 100}), "2026-11-27")
ck(not r["ready"] and "价格" in (r["error"] or ""), "S10 无任何价格拒绝")
r = IA.build_intraday(deps(close_positions=lambda: {}), "2026-13-01")
ck(not r["ready"], "S10 2026-13-01 过正则过不了 strptime")
r = IA.build_intraday(deps(close_positions=lambda: {}, trades_on_day=lambda: []),
                      "2026-11-27")
ck(not r["ready"], "S10 空仓且无成交 -> 无数据")

# ---------------- 场景11：同刻多笔成交（bisect_right 取累计末值） ----------------
TRADES11 = [{"code": "600001", "side": "buy", "price": 10.0, "shares": 100,
             "hhmm": "10:00", "is_hk": False},
            {"code": "600001", "side": "buy", "price": 10.0, "shares": 100,
             "hhmm": "10:00", "is_hk": False}]
r = IA.build_intraday(deps(
    trades_on_day=lambda: TRADES11,
    close_positions=lambda: {"600001": 200},
    close_cash_cny=lambda: 48000.0,
    minute_prices=lambda c: PX1,
), "2026-11-27")
close(r["points"][1]["mv_cny"], 200 * 10.0, label="S11 同刻两笔合并后 200 股")
close(r["points"][0]["mv_cny"], 0.0, label="S11 09:30 未持有")

# ---------------- 源码接线断言 ----------------
here = os.path.dirname(os.path.abspath(__file__))
app_src = open(os.path.join(here, "app.py"), encoding="utf-8-sig").read()
html_src = open(os.path.join(here, "static", "index.html"), encoding="utf-8").read()
ck('@app.get("/api/intraday-assets")' in app_src, "W1 端点已注册")
ck("intraday_assets.build_intraday" in app_src, "W2 app 调用模块")
ck("fetch_tx_trends" in app_src, "W3 今天走分时源")
def _func_src(src, name):
    """取某个函数的源码片段（按函数边界切，不靠字符窗口 —— 窗口会随文件变长 rotting）。"""
    i = src.find("def %s(" % name)
    if i < 0:
        return ""
    j = src.find("\ndef ", i + 1)
    return src[i:j if j > 0 else len(src)]


ck("kline_candle" in _func_src(app_src, "_intraday_minute_prices"),
   "W4 历史走分钟K")
ck("_intraday_minute_prices" in _func_src(app_src, "intraday_assets_get"),
   "W4b 日内端点用分钟K取价")
ck('id="intraday-view"' in html_src or "loadIntradayAssets" in html_src, "W5 前端日内视图")
ck("drawIntradayCurve" in html_src, "W6 前端日内曲线函数")

print()
print("RESULT: %d/%d passed" % (_PASS, _PASS + len(_FAIL)))
sys.exit(1 if _FAIL else 0)
