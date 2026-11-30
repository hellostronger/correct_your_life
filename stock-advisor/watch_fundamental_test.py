"""watch_fundamental（自选基本面列：盈利/股息率/PE）离线测试 + 静态接线。

跑法：cd stock-advisor && python watch_fundamental_test.py
"""
import sys
from pathlib import Path

import watch_fundamental as WF

N = 0
FAILS = []


def ck(cond, label):
    global N
    N += 1
    if not cond:
        FAILS.append(label)
        print(f"  ✗ {label}")


# ---------------- 纯计算 ----------------
print("A. fundamental_row")
q_ok = {"pe": 22.40, "price": 1472.36, "currency": "CNY"}
d_ok = {"dps_ttm": 51.98123, "last_ex_date": "2026-06-26", "events": 2}
r = WF.fundamental_row(q_ok, d_ok)
ck(r["profit"] == "盈利" and r["profit_ok"] is True, "PE>0 → 盈利")
ck(r["pe"] == 22.4, "PE 透传")
ck(r["div_yield"] == 3.53, f"股息率 = DPS/现价（51.98/1472.36 = 3.53%）实际 {r['div_yield']}")
ck(r["dps_ttm"] == 51.98123 and r["last_ex_date"] == "2026-06-26", "DPS/除权日透传")
ck(r["note"] is None, "无 note")

r2 = WF.fundamental_row({"pe": -2.66, "price": 110.1, "currency": "HKD"}, {"dps_ttm": None})
ck(r2["profit"] == "亏损" and r2["profit_ok"] is False, "PE<0 → 亏损")
ck(r2["div_yield"] is None, "无 DPS → 股息率 None 不编造")
ck(r2["pe"] == -2.66, "负 PE 保留")

r3 = WF.fundamental_row({"pe": None, "price": 24129.5}, {"note": "美股分红源暂未接入"})
ck(r3["profit"] is None and r3["pe"] is None and r3["div_yield"] is None,
   "指数无 PE/分红 → 全 None 诚实")
ck(r3["note"] == "美股分红源暂未接入", "note 透传")

ck(WF.fundamental_row({"pe": 0, "price": 10.0}, {})["pe"] is None, "PE=0 视为无意义")
ck(WF.fundamental_row({"pe": 22.4}, {})["div_yield"] is None, "现价缺 → 股息率 None")
r0 = WF.fundamental_row({"pe": 22.4, "price": 10.0}, {"dps_ttm": 0})
ck(r0["div_yield"] == 0.0 and r0["dps_ttm"] == 0.0,
   "DPS=0 → 0.00%（真零分红，与缺数据 None 区分——2026-11-29 儒意问句）")
r_hk = WF.fundamental_row({"pe": 9.56, "price": 1.16, "currency": "HKD"},
                          {"dps_ttm": 0.0, "last_ex_date": None})
ck(r_hk["div_yield"] == 0.0, "港股零分红（儒意）→ 0.00%")
# 破净（2026-11-30）：0<PB<1 破净；PB<0 负净资产；PB>=1 正常
ck(WF.fundamental_row({"pb": 0.95, "price": 7.86}, {})["below_bv"] is True, "农行 PB0.95 → 破净")
ck(WF.fundamental_row({"pb": 0.95, "price": 7.86}, {})["negative_equity"] is None, "破净≠负净资产")
ck(WF.fundamental_row({"pb": -0.5, "price": 1.0}, {})["negative_equity"] is True
   and WF.fundamental_row({"pb": -0.5, "price": 1.0}, {})["below_bv"] is None,
   "负 PB → 负净资产（不算破净）")
ck(WF.fundamental_row({"pb": 1.0, "price": 10.0}, {})["below_bv"] is None, "PB=1.0 边界不破净")
ck(WF.fundamental_row({"price": 10.0}, {})["pb"] is None, "无 PB → None 不编造")
ck(WF.fundamental_row({"pb": 6.79, "price": 1472.36}, {})["pb"] == 6.79, "A股腾讯 f46 透传")
ck(WF.fundamental_row({"price": 110.1}, {"pb": 3.67})["pb"] == 3.67, "港股 F10 PB_TTM 优先")
r_g = WF.fundamental_row({"pe": 22.4, "price": 1472.36},
                         {"rev_yoy": 3.002887537637, "rev_qoq": 9.1294907469,
                          "np_yoy": 3.780531087717, "np_qoq": 15.49219106977,
                          "report_date": "2026-09-30", "report_type": "三季报"})
ck(r_g["rev_yoy"] == 3.0 and r_g["np_yoy"] == 3.78 and r_g["np_qoq"] == 15.49,
   "增长字段透传 + 两位舍入（茅台 Q3 单季）")
ck(r_g["cumulative"] is False, "A股默认单季口径标记")
ck(WF.fundamental_row({}, {})["profit"] is None, "空行情不炸")
import math
ck(WF.fundamental_row({"pe": float("nan"), "price": 10.0}, {})["pe"] is None, "nan PE → None")

# 港股真实 TTM 优先（2026-11-29 晶泰案例：腾讯 f39 +148 是错的）
r_xt = WF.fundamental_row({"pe": 148.49, "price": 4.735, "currency": "HKD"},
                          {"ttm_profit": -210949000.0, "eps_ttm": -0.049018353964,
                           "currency": "HKD", "report_date": "2026-06-30",
                           "dps_ttm": 0.0})
ck(r_xt["profit"] == "亏损" and r_xt["profit_ok"] is False,
   "晶泰：真实 TTM −2.11 亿 → ✗亏损（f39 +148 被正确否决）")
ck(r_xt["pe"] is None, "eps_ttm<0 → PE 无意义 None（亏损由盈利列标）")
ck(r_xt["ttm_profit"] == -210949000.0 and r_xt["ttm_ccy"] == "HKD", "TTM 金额/币种透传")
ck(r_xt["div_yield"] == 0.0, "晶泰零分红 0.00%")
r_ry = WF.fundamental_row({"pe": 9.56, "price": 1.16, "currency": "HKD"},
                          {"ttm_profit": 1398942000.0, "eps_ttm": 0.083267310873,
                           "currency": "HKD", "report_date": "2026-06-30", "dps_ttm": 0.0})
ck(r_ry["profit"] == "盈利" and r_ry["pe"] == round(1.16 / 0.083267310873, 2),
   "儒意：TTM +13.99 亿 → 盈利，PE=现价/TTM EPS（13.93，比 f39 9.56 真实）")

# ---------------- 静态接线 ----------------
print("B. 接线")
app = Path("app.py").read_text(encoding="utf-8-sig")
html = Path("static/index.html").read_text(encoding="utf-8")
for needle, label in [
        ("import watch_fundamental", "app 导入模块"),
        ('@app.get("/api/watchlist-fundamental")', "端点注册"),
        ('_svc_get("/dividend", {"codes": ",".join(div_codes)}', "分红走 101 /dividend"),
        ('watch_fundamental.fundamental_row', "端点调纯函数"),
        ('re.fullmatch(r"\\d{5,6}", c)', "A股+港股进分红查询（美股除外）"),
        ('if re.fullmatch(r"us[A-Za-z.\\-]{1,6}", code):', "_normalize_code 支持 us 代码"),
        ('if re.fullmatch(r"us[A-Z.\\-]{1,6}", code):', "_tx_symbol us 透传"),
        ('return "us"', "_market_of us 分支")]:
    ck(needle in app, f"app.py: {label}")
for needle, label in [
        ('class="fund-cell" data-k="profit"', "盈利占位格"),
        ('class="fund-cell" data-k="div"', "股息率占位格"),
        ("f.rev_yoy != null ? f.rev_yoy : f.np_yoy", "growth 列判空门（防同名键短路）"),
        ('class="fund-cell" data-k="pe"', "PE 占位格"),
        ("async function loadWatchFundamental", "回填函数"),
        ("loadWatchFundamental();  // 基本面三列", "loadWatch 尾部挂载"),
        ("✓盈利", "盈利文案"),
        ("✗亏损", "亏损文案"),
        ("A股/港股有源", "股息率源边界文案"),
        ("ttm_profit != null", "港股盈利列用真实 TTM tooltip"),
        ('colspan="${28 + perfNodes().length}"', "锚定子行 colspan 随节点数动态（28=27固定+破净）"),
        ('data-k="growth"', "增长占位格"),
        ('data-k="pb"', "破净占位格"),
        ("f.below_bv", "破净判定渲染"),
        ("负净资产", "负净资产单独标注（不混为破净）"),
        ('rev_yoy', "增长字段透传（营收同比）"),
        ('单季口径', "A/H 口径差异标注"),
        ("/api/watchlist-fundamental", "前端调端点")]:
    ck(needle in html, f"index.html: {label}")

print(f"\n===== watch_fundamental_test: {N - len(FAILS)}/{N} =====")
if FAILS:
    for f in FAILS:
        print(" -", f)
    sys.exit(1)
print("ALL PASS")
