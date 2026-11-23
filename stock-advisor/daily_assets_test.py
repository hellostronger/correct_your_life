"""每日总资产离线测试：不联网、不连库、不 import app、不写生产侧车。

跑法：D:\\Python312\\python.exe daily_assets_test.py
锚点闭合是核心：cash(asof) 必须精确回到锚点现金，today 覆盖后峰值要重算。
"""
from __future__ import annotations

from pathlib import Path

import daily_assets as DA

BASE = Path(__file__).resolve().parent
N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError(f"#{N} {label}")


def close(a, b, tol=0.02, label=""):
    ck(abs(float(a) - float(b)) <= tol, f"{label} 期望 {b}，实际 {a}")


# ---------------- 基础工具 ----------------
s, e, days = DA.month_range("2026-11", "2026-11-06")
ck(s == "2026-11-01" and e == "2026-11-06", "月度区间：今天截断到 11-06")
ck(len(days) == 6 and days[0] == "2026-11-01" and days[-1] == "2026-11-06", "自然日含月初周日")
ck(DA.month_range("2026-02", "2026-02-10")[1] == "2026-02-10", "非 30 天月份边界")
ck(not DA.month_range("2026-11", "2026-10-31")[2], "未来月不产生日期")

dates, px = DA.parse_klines(["2026-11-02,10.5", "bad", "2026-11-03,11",
                             "2026-11-04,-3", "x,y", "2026-11-03,11.2"])
ck(dates == ["2026-11-02", "2026-11-03"], "K线解析跳过非法行/负价")
ck(px["2026-11-03"] == 11.2, "同日重复取后值")

ck(DA.is_hk_code("00100") and DA.is_hk_code("02513"), "5 位纯数字=港股")
ck(not DA.is_hk_code("600406") and not DA.is_hk_code("00100X"), "6 位/非数字=人民币资产")

# ---------------- 测试场景 ----------------
FX = 0.85
ANCHOR = {"asof_date": "2026-11-04", "cash_cny": 1000.0,
          "reference_pnl_cny": None, "system_pnl_snapshot_cny": None}
TRADES = [
    {"id": 1, "date": "2026-11-02", "code": "600001", "side": "buy", "shares": 100, "price": 10},
    {"id": 2, "date": "2026-11-03", "code": "00100", "side": "buy", "shares": 100, "price": 100},
    {"id": 3, "date": "2026-11-04", "code": "600001", "side": "sell", "shares": 50, "price": 12},
    {"id": 4, "date": "2026-11-05", "code": "00100", "side": "sell", "shares": 50, "price": 120},
    {"id": 5, "date": "2026-11-06", "code": "600001", "side": "buy", "shares": 20, "price": 11},
]
FLOWS = [
    {"date": "2026-11-03 10:00:00", "side": "in", "amount": 20000, "currency": "CNY"},
    {"date": "2026-11-05 10:00:00", "side": "out", "amount": 5000, "currency": "HKD"},
]
KL = {
    "600001": ["2026-11-02,10", "2026-11-03,11", "2026-11-04,12",
               "2026-11-05,12.5", "2026-11-06,11"],
    "00100": ["2026-11-02,100", "2026-11-03,100", "2026-11-04,110",
              "2026-11-05,120", "2026-11-06,130"],
}


def deps(**kw):
    d = {
        "today": lambda: "2026-11-06",
        "fx": lambda: FX,
        "load_anchors": lambda: dict(ANCHOR),
        "query_trades": lambda end: [t for t in TRADES if t["date"] <= end],
        "list_flows": lambda: list(FLOWS),
        "kline": lambda c: KL.get(c, []),
    }
    d.update(kw)
    return d


# ---------------- 现金流与持股 ----------------
tf = DA._trade_flow_cny(TRADES, FX)
close(tf["2026-11-02"], -1000, label="A 股买入为负")
close(tf["2026-11-03"], -100 * 100 * FX, label="港股买入按 HKD×fx 折 CNY")
close(tf["2026-11-05"], 50 * 120 * FX, label="港股卖出为正")
ef = DA._ext_flow_cny(FLOWS, FX)
close(ef["2026-11-03"], 20000, label="CNY 入金为正")
close(ef["2026-11-05"], -5000 * FX, label="HKD 出金为负且折 CNY")

cum = DA._cum_lookup({"2026-11-02": -1000, "2026-11-04": 600})
close(cum("2026-11-01"), 0, label="区间前累计为 0")
close(cum("2026-11-03"), -1000, label="cum_at 是 <= 日期闭区间")
close(cum("2026-11-04"), -400, label="当日流水计入当天")

pos = DA._daily_positions(TRADES, days)
ck(pos["2026-11-01"] == {}, "月初非交易日尚无持仓")
ck(pos["2026-11-02"] == {"600001": 100}, "当日买入计入当日收盘持股")
ck(pos["2026-11-03"] == {"600001": 100, "00100": 100}, "港股持股按日推进")
ck(pos["2026-11-04"]["600001"] == 50, "卖出后股数减少")
ck(pos["2026-11-06"]["600001"] == 70, "11-06 加仓后 70 股")

# ---------------- 完整序列 ----------------
out = DA.build_series(deps(), month="2026-11", today="2026-11-06")
ck(out["ready"] is True and out["price_complete"] is True, "序列可用且价格齐全")
rows = {r["date"]: r for r in out["rows"]}
ck(len(rows) == 5 and "2026-11-01" not in rows, "只列交易日，周末不打点")
ck(out["trading_days"] == 5, "交易日计数")

for d, cash, mv, total in (
    ("2026-11-02", -11100, 1000, -10100),
    ("2026-11-03", 400, 9600, 10000),
    ("2026-11-04", 1000, 9950, 10950),
    ("2026-11-05", 1850, 5725, 7575),
    ("2026-11-06", 1630, 6295, 7925),
):
    close(rows[d]["cash_cny"], cash, label=f"{d} 现金")
    close(rows[d]["holdings_mv_cny"], mv, label=f"{d} 市值")
    close(rows[d]["total_cny"], total, label=f"{d} 总资产")

close(rows["2026-11-04"]["cash_cny"], ANCHOR["cash_cny"], label="cash(asof) 精确回到锚点")
close(rows["2026-11-06"]["cash_cny"] - rows["2026-11-04"]["cash_cny"], 630,
      label="锚点后现金 = 严格大于基准日的净流")
close(rows["2026-11-05"]["day_change_cny"], -3375, label="日变化 = 相邻两日总资产差")
ck(out["peak"]["date"] == "2026-11-04" and close(out["peak"]["total_cny"], 10950) is None,
   "峰值日与金额")
ck(out["lowest"]["date"] == "2026-11-02", "最低日")
close(out["month_change_cny"], 18025, label="月内变化")
ck(out["negative_cash_days"] == ["2026-11-02"], "月初负现金被打标")
ck(any("回溯现金为负" in n for n in out["notes"]), "负现金有口径说明")
ck(any("不含汇兑损益" in n for n in out["notes"]), "统一汇率 caveat 在 notes 里")

# ---------------- 今日实时市值覆盖 ----------------
o1 = DA.build_series(deps(today_mv_cny=lambda: 7000), month="2026-11", today="2026-11-06")
r1 = o1["rows"][-1]
close(r1["holdings_mv_cny"], 7000, label="今日市值被实时值覆盖")
close(r1["total_cny"], 8630, label="覆盖后总资产重算")
close(r1["day_change_cny"], 1055, label="覆盖后日变化重算")
ck(o1["peak"]["date"] == "2026-11-04", "小幅覆盖不改变峰值")
o2 = DA.build_series(deps(today_mv_cny=lambda: 20000), month="2026-11", today="2026-11-06")
close(o2["rows"][-1]["total_cny"], 21630, label="大幅覆盖后总资产")
ck(o2["peak"]["date"] == "2026-11-06" and close(o2["peak"]["total_cny"], 21630) is None,
   "覆盖后峰值必须重算")
o3 = DA.build_series(deps(today_mv_cny=lambda: None), month="2026-11", today="2026-11-06")
close(o3["rows"][-1]["total_cny"], 7925, label="实时值为 None 时不覆盖")

# ---------------- 跨日 / 历史月 / 末行后新成交 的覆盖条件 ----------------
# 周末（今天 11-08，本月最后交易日仍是 11-06）：末行依旧是账户最新状态，应覆盖
o4 = DA.build_series(deps(today_mv_cny=lambda: 7000), month="2026-11", today="2026-11-08")
close(o4["rows"][-1]["total_cny"], 8630, label="跨日后末行仍用实时市值覆盖")
ck(o4.get("latest_override_date") == "2026-11-06", "覆盖日期记录为最后交易日")
# 历史月（today 已到 12 月）：绝不能拿当前市值去覆盖 11 月的末行
o5 = DA.build_series(deps(today_mv_cny=lambda: 7000), month="2026-11", today="2026-12-01")
close(o5["rows"][-1]["total_cny"], 7925, label="历史月不覆盖")
ck(not o5.get("today_mv_overridden"), "历史月不写覆盖标志")
# 末行之后已有新成交：实时持仓已变，不能用今天的市值标昨天
td = deps(today_mv_cny=lambda: 7000,
          query_trades=lambda end: TRADES + [
              {"id": 6, "date": "2026-11-07", "code": "600001",
               "side": "buy", "shares": 10, "price": 11}])
o6 = DA.build_series(td, month="2026-11", today="2026-11-08")
close(o6["rows"][-1]["total_cny"], 7925, label="末行后有新成交则不覆盖")
ck(not o6.get("today_mv_overridden"), "新成交后不写覆盖标志")

# ---------------- 异常/边界 ----------------
bad = DA.build_series(deps(load_anchors=lambda: {"asof_date": None, "cash_cny": None}),
                      month="2026-11", today="2026-11-06")
ck(not bad["ready"] and "未录入" in bad["error"], "无锚点不拿 0 冒充真实现金")
ck(bad["rows"] == [], "无锚点不产序列")

miss = DA.build_series(deps(kline=lambda c: [] if c == "00100" else KL.get(c, [])),
                       month="2026-11", today="2026-11-06")
ck(miss["missing_codes"] == ["00100"] and not miss["price_complete"], "缺价被标记")
close(miss["rows"][0]["holdings_mv_cny"], 1000, label="缺价代码不计入市值")
ck(any("缺收盘价" in n for n in miss["notes"]), "缺价说明")

ck(DA.build_series(deps(), month="2026-13", today="2026-11-06")["ok"] is False, "非法月份")
ck(DA.build_series(deps(), month="2027-01", today="2026-11-06")["rows"] == [], "未来月空序列")
ck(DA.build_series(deps(), month="2026-10", today="2026-11-06")["start"] == "2026-10-01",
   "可查历史月份")
hist = DA.build_series(deps(), month="2026-10", today="2026-11-06")
ck(any("回溯推算" in n for n in hist.get("notes", [])), "早于锚点的月份有回溯提示")

# ---------------- 源码级接线 ----------------
app = (BASE / "app.py").read_text(encoding="utf-8")
html = (BASE / "static" / "index.html").read_text(encoding="utf-8")
ck("import daily_assets" in app, "app 引入 daily_assets")
ck('@app.get("/api/daily-assets")' in app, "端点注册")
ck("_DA_KLINE_CACHE" in app and '_DA_KLINE_TTL' in app, "在线日K有进程级缓存")
ck('"today_mv_cny"' in app and '"anchor_check"' in app, "实时市值覆盖与锚点对齐校验")
ck("历史月份不与当前账户卡片对齐" in app, "历史月跳过锚点对齐比较")
ck('month == today[:7]' in (BASE / "daily_assets.py").read_text(encoding="utf-8"),
   "覆盖条件按当前月判定而非末行==今天")
ck('_em_kline_fields(_tx_symbol(code), 250, "f51,f53")' in app,
   "统一走在线日K收盘价（2026-11-22 起 250 根，覆盖期初 2026-01 以来全历史）")
ck('id="daily-assets-card"' in html and 'id="daily-assets-cv"' in html, "前端卡片与 canvas")
ck("function loadDailyAssets" in html and "function drawDailyAssetsCurve" in html
   and "function renderDailyAssets" in html, "前端三个函数")
ck("/api/daily-assets?month=" in html and "da-month" in html, "前端月份参数与选择器")
ck("holdings:" in html and "loadDailyAssets()" in html, "持仓 tab 挂载加载器")
ck("da-body" in html and "da-notes" in html, "日表与口径说明容器")

print(f"daily_assets_test: {N}/{N} 全过")
