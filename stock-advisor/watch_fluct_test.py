"""自选股区间波动对比 watch_fluct.py 离线测试：全 stub，不联网、不碰库、不 import app。

覆盖：代码归一化（去重/上限/中文逗号）、K线解析、基准日回看（周末→前一交易日）、
quote 兜底末根、单码失败不拖垮、A/H 日历并集前向填充、极值带日期，以及
app.py / index.html 的源码级接线断言。
跑法：cd stock-advisor && python watch_fluct_test.py
"""
import sys
from pathlib import Path

import watch_fluct as wf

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


# ---------------- 纯函数 ----------------

def test_ma_last():
    closes = [10, 11, 12, 13, 14]
    ck(wf.ma_last(closes, 5) == 12.0, "MA5 精确均值")
    ck(wf.ma_last(list(range(1, 21)), 20) == 10.5, "MA20 精确均值")
    ck(wf.ma_last(closes, 10) is None, "数据不足 N 根 -> None（不编造）")
    ck(wf.ma_last([], 5) is None, "空序列 None")
    ck(wf.ma_last([1, 2], 0) is None and wf.ma_last([1, 2], -3) is None, "非法 N None")
    ck(wf.ma_last([10.0, 11.0, 12.0], 3) == 11.0, "浮点均值")
    ck(wf.ma_last([1, 2, 3.333333], 3) == 2.1111, "四位舍入")


def test_ma_wiring():
    app = Path("app.py").read_text(encoding="utf-8-sig")
    html = Path("static/index.html").read_text(encoding="utf-8")
    mod = Path("watch_fluct.py").read_text(encoding="utf-8")

    ck("def ma_last" in mod, "ma_last 纯函数在模块")
    ck('@app.get("/api/watchlist-ma")' in app, "均线端点注册")
    ck("watch_fluct.fetch_klines(_da_kline, codes)" in app, "并发复用 _da_kline 缓存")
    ck("watch_fluct.ma_last(closes, n)" in app, "调用纯函数算 MA")
    ck('SELECT code FROM sa_watchlist' in app.split("def watchlist_ma")[1][:400]
       if "def watchlist_ma" in app else False, "端点自选代码来源")
    for th in ('>MA5<', '>MA10<', '>MA20<', '>MA30<', '>MA60<'):
        ck(th in html, f"表头 {th}")
    ck(html.count('class="ma-cell"') == 5, "行模板 5 个均线占位 td")
    ck("_watchItems = items" in html and "async function loadWatchMA" in html,
       "价格缓存与回填函数")
    ck("loadWatchMA();       // 均线列异步回填" in html, "loadWatch 挂回填调用")
    ck("ma' + td.dataset.n" in html, "按 data-n 取对应周期")


def test_normalize_codes():
    ck(wf.normalize_codes("600519, 02513 ,,600519") == ["600519", "02513"],
       "去空白去重保序")
    ck(wf.normalize_codes("600519，02513") == ["600519", "02513"], "中文逗号")
    ck(wf.normalize_codes(["600519", None, "", "600519", "000158"]) ==
       ["600519", "000158"], "list 形式过滤 None/空")
    ck(len(wf.normalize_codes([str(i) for i in range(100)])) == wf.MAX_CODES,
       "截断到上限 30")
    ck(wf.normalize_codes(None) == [], "None -> 空")


def test_parse_series():
    s = wf.parse_series(["2026-11-20,10.5", "bad", "2026-11-21,0", "2026-11-21,11.0", "x,y"])
    ck(s == [("2026-11-20", 10.5), ("2026-11-21", 11.0)], "坏行/非正价跳过")
    s2 = wf.parse_series(["2026-11-21,11.0", "2026-11-20,10.5"])
    ck(s2[0][0] == "2026-11-20", "升序排序")
    ck(wf.parse_series([]) == [], "空输入")


# ---------------- build_comparison 场景 ----------------

def kl(*pairs):
    return [f"{d},{p}" for d, p in pairs]


A_KL = kl(("2026-10-30", 10.0), ("2026-11-02", 11.0), ("2026-11-03", 12.0),
          ("2026-11-06", 9.0), ("2026-11-07", 12.0))
# 港股交易日历不同：11-06 休市、11-10 有而 A 股无
HK_KL = kl(("2026-10-30", 200.0), ("2026-11-02", 210.0), ("2026-11-03", 220.0),
           ("2026-11-07", 200.0), ("2026-11-10", 198.0))


def deps(quotes=None, names=None, klines=None):
    return {
        "klines": lambda code: (klines or {}).get(code, A_KL if code == "600519" else
                                                 HK_KL if code == "02513" else []),
        "quotes": lambda codes: quotes or {},
        "names": lambda codes: names or {},
    }


def test_build_basic():
    q = wf.build_comparison(deps(), "2026-11-02", ["600519"], today="2026-11-10")
    ck(q["ok"] and q["ok_count"] == 1, "基础对比 ok")
    it = q["items"][0]
    ck(it["base_price"] == 11.0 and it["base_date"] == "2026-11-02", "基准价=当日收盘")
    ck(it["now_price"] == 12.0 and it["last_date"] == "2026-11-07",
       "无 quote 兜底末根收盘")
    ck(it["change_pct"] == 9.09, "涨跌幅 = 12/11-1 = 9.09%")
    ck(it["max_price"] == 12.0 and it["max_date"] == "2026-11-03", "区间最高带日期")
    ck(it["min_price"] == 9.0 and it["min_date"] == "2026-11-06", "区间最低带日期")


def test_base_weekend_lookback():
    # 11-01 是周六：基准回看 10-31（周五，K线 10-30 之前无）→ 实际回看 10-30
    q = wf.build_comparison(deps(), "2026-11-01", ["600519"], today="2026-11-10")
    it = q["items"][0]
    ck(it["base_date"] == "2026-10-30" and it["base_price"] == 10.0,
       "周末基准日回看前一交易日")


def test_quote_priority_and_fallback():
    q = wf.build_comparison(
        deps(quotes={"600519": {"price": "13.2"}}), "2026-11-02", ["600519"],
        today="2026-11-10")
    ck(q["items"][0]["quote_price"] == 13.2 and q["items"][0]["change_pct"] == 20.0,
       "实时 quote 优先（字符串价转 float）")
    q2 = wf.build_comparison(
        deps(quotes={"600519": {"error": "行情未返回"}}), "2026-11-02", ["600519"],
        today="2026-11-10")
    ck(q2["items"][0]["quote_price"] is None and q2["items"][0]["now_price"] == 12.0,
       "quote 失败兜底末根收盘")


def test_failed_code_isolated():
    q = wf.build_comparison(deps(), "2026-11-02", ["600519", "999999"], today="2026-11-10")
    ck(q["ok"] and q["ok_count"] == 1 and q["failed_count"] == 1, "坏码不拖垮整批")
    bad = q["items"][1]
    ck(bad["ok"] is False and "没有K线" in bad["reason"], "失败码带理由")
    ck(q["values"].get("999999") is None, "失败码不进对齐曲线")


def test_date_before_all_data():
    q = wf.build_comparison(deps(), "2025-01-01", ["600519"], today="2026-11-10")
    ck(q["items"][0]["ok"] is False, "基准日早于全部K线 -> ok:false")


def test_alignment_forward_fill():
    q = wf.build_comparison(deps(), "2026-11-02", ["600519", "02513"],
                            today="2026-11-10")
    dates = q["dates"]
    ck(dates == ["2026-11-02", "2026-11-03", "2026-11-06", "2026-11-07", "2026-11-10"],
       "A/H 日期并集升序")
    va, vh = q["values"]["600519"], q["values"]["02513"]
    ck(va == [11.0, 12.0, 9.0, 12.0, 12.0], "A股前向填充（11-10 顺延 11-07）")
    ck(vh == [210.0, 220.0, 220.0, 200.0, 198.0], "港股 11-06 休市顺延 11-03")
    ck(q["items"][0].get("series") is None, "原始序列不回传（payload 已对齐进 values）")


def test_max_codes_and_dedup_in_build():
    codes = ["600519"] + [f"{600000 + i}" for i in range(40)]
    q = wf.build_comparison(deps(), "2026-11-02", codes, today="2026-11-10")
    ck(len(q["items"]) == wf.MAX_CODES, "build 内再截到上限")
    ck(q["items"][0]["code"] == "600519", "顺序保留")
    ck(q["capped"] is True and q["total_codes"] == 41, "截断透出（不静默丢）")
    q2 = wf.build_comparison(deps(), "2026-11-02", ["600519"], today="2026-11-10")
    ck(q2["capped"] is False and q2["total_codes"] == 1, "未截断")


def test_bad_inputs():
    ck(wf.build_comparison(deps(), "2026-13-01", ["600519"])["error"], "坏日期格式")
    ck(wf.build_comparison(deps(), "2026-11-02", [])["error"], "空代码列表")


# ---------------- 区间涨幅列（2026-11-28）：perf_row 纯函数 ----------------

N924 = [{"label": "924以来", "date": "2024-09-24"}]   # 旧 d2 单基准 = 单节点特例


def test_perf_row():
    # 手算全链：date,close,high（f51,f53,f54）
    kl = ["2024-09-23,100.0,102.0",
          "2024-09-24,110.0,112.0",      # d2 基准日（≤date 含当天）
          "2025-12-31,200.0,204.0",      # d1=2026-01-01 的回看基准（上年末收盘）
          "2026-01-02,210.0,215.0",
          "2026-06-01,180.0,230.0",      # 今年最高（盘中 f54=230）
          "2026-11-27,207.0,209.0"]
    r = wf.perf_row(kl, "2026-01-01", N924, price=207.0)
    ck(r["ok"] is True, "perf ok")
    ck(r["chg1"] == 3.5 and r["chg1_date"] == "2025-12-31" and r["chg1_px"] == 200.0,
       "YTD：基准回看上年末收盘，207/200-1=+3.5%")
    ck(r["nodes"][0]["chg"] == 88.18 and r["nodes"][0]["base_date"] == "2024-09-24"
       and r["nodes"][0]["label"] == "924以来", "924 节点：207/110-1=+88.18%，label/基准日透传")
    ck(r["high"] == 230.0 and r["high_date"] == "2026-06-01" and r["gap"] == -10.0,
       "距今年最高点：取窗内盘中 f54=230，207/230-1=-10%")
    # 定投列：窗内 3 个交易日收盘 210/180/207，每日买 100 股
    ck(r["dca_days"] == 3 and r["dca_shares"] == 300, "定投累计 3 日 × 100 股")
    ck(r["dca_start"] == "2026-01-02", "定投起始 = 窗内第一个交易日（非回看基准日）")
    ck(r["dca_cost"] == 59700.0 and r["dca_value"] == 62100.0, "定投投入 59,700 → 现值 62,100")
    ck(r["dca_ret"] == round((207 / 199 - 1) * 100, 2), "定投收益率 = 现价/日均成本-1（=+4.02%）")
    r2 = wf.perf_row(kl, "2026-01-01", N924)
    ck(r2["chg1"] == 3.5, "现价缺 → 退末根收盘（不编造）")
    # 新股：1-8 上市 → 年初基准(≤1-01)与 924 基准都不存在 → 两列 None；gap 窗口正常
    kl_new = ["2026-01-08,300.0,310.0", "2026-11-27,350.0,360.0"]
    r3 = wf.perf_row(kl_new, "2026-01-01", N924, price=350.0)
    ck(r3["nodes"][0]["chg"] is None and r3["nodes"][0]["base_date"] is None, "基准早于上市 → 节点 None 不编造")
    ck(r3["chg1"] is None, "上市晚于年初 → YTD 也 None（诚实显示 —）")
    ck(r3["gap"] == round((350 / 360 - 1) * 100, 2) and r3["high_date"] == "2026-11-27",
       "新股 gap 列正常（窗内最高）")
    ck(r3["dca_days"] == 2 and r3["dca_ret"] == round((350 / 325 - 1) * 100, 2),
       "新股定投列正常（上市日起算 2 日，+7.69%）")
    # 股价同比（主夹具）：末根 2026-11-27 − 365 天 = 2025-11-27，≤该日末根是 2024-09-24
    ck(r["yoy"] == 88.18 and r["yoy_date"] == "2024-09-24" and r["yoy_px"] == 110.0,
       "股价同比 = 现价/一年前同日收盘（回看日期如实透出）")
    ck(r3["yoy"] is None, "上市不足一年 → 同比 None 不编造")
    # 2 字段行（无 f54）→ 区间最高退收盘
    kl2 = ["2025-12-31,200.0", "2026-06-01,220.0", "2026-11-27,210.0"]
    r4 = wf.perf_row(kl2, "2026-01-01", N924, price=210.0)
    ck(r4["high"] == 220.0 and r4["high_date"] == "2026-06-01"
       and r4["gap"] == round((210 / 220 - 1) * 100, 2), "无 f54 → 最高退收盘")
    r5 = wf.perf_row([], "2026-01-01", N924)
    ck(r5["ok"] is False and r5["chg1"] is None and r5["gap"] is None
       and r5.get("dca_ret") is None, "无K线全 None（含定投列）")
    # 定投频率：weekly=每周首个交易日 / monthly=每月首个交易日；股数自定义
    kl_wm = ["2026-01-02,210.0,215.0",   # 周一链：01-02(周五,W1) 01-05(周一,W2) 01-06(周二,W2同周跳过)
             "2026-01-05,220.0,225.0",
             "2026-01-06,230.0,230.0",
             "2026-02-02,180.0,185.0",   # 新月
             "2026-11-27,207.0,209.0"]
    w = wf.perf_row(kl_wm, "2026-01-01", N924, price=207.0, freq="weekly", dca=100)
    ck(w["dca_days"] == 4 and w["dca_start"] == "2026-01-02"
       and w["dca_freq"] == "weekly", "weekly 采样 4 次（01-06 同周被跳过）")
    ck(w["dca_ret"] == round((207 / (817 / 4) - 1) * 100, 2),
       "weekly 收益率 = 207/均值204.25-1")
    m = wf.perf_row(kl_wm, "2026-01-01", N924, price=207.0, freq="monthly")
    ck(m["dca_days"] == 3 and m["dca_start"] == "2026-01-02", "monthly 采样 3 次（1/2/11月各一次）")
    ck(m["dca_ret"] == 4.02, "monthly 收益率 = 207/199-1 = +4.02%")
    w50 = wf.perf_row(kl_wm, "2026-01-01", N924, price=207.0, freq="weekly", dca=50)
    ck(w50["dca_shares"] == 200 and w50["dca_cost"] == 40850.0 and w50["dca_value"] == 41400.0,
       "每次股数自定义：50 股 × 4 次，投入 40,850 → 现值 41,400")
    ck(w50["dca_ret"] == w["dca_ret"], "收益率与每次股数无关（均值口径不变性）")
    for bad, label in [(dict(freq="yearly"), "非法频率拒绝"),
                       (dict(dca=0), "0 股拒绝"),
                       (dict(dca=-5), "负股数拒绝"),
                       (dict(dca="abc"), "非整数股数拒绝")]:
        try:
            wf.perf_row(kl_wm, "2026-01-01", N924, **bad)
            ck(False, label)
        except ValueError:
            ck(True, label)
    try:
        wf.perf_row(kl, "2026-13-01", N924)
        ck(False, "坏日历日期拒绝（过正则不过 strptime 的那族）")
    except ValueError:
        ck(True, "坏日历日期拒绝")


def test_perf_wiring():
    app = Path("app.py").read_text(encoding="utf-8-sig")
    html = Path("static/index.html").read_text(encoding="utf-8")
    ck('@app.get("/api/watchlist-perf")' in app, "perf 端点注册")
    ck("def _da_kline_full" in app and '"f51,f53,f54"' in app,
       "深历史日K一次拿 date,close,high")
    ck("_DA_KLINE_DEEP_CACHE" in app, "深K缓存键含 days（改基准日自动换深度）")
    ck("watch_fluct.perf_row" in app and "freq=freq, dca=int(dca)" in app,
       "端点透传定投频率/股数")
    ck('freq not in ("daily", "weekly", "monthly")' in app
       and '1 <= int(dca) <= 100000' in app, "端点 freq/dca 白名单校验")
    ck('"2024-09-24"' in app and 'node_list' in app and 'datetime.strptime' in app,
       "默认节点 924 + 逐节点 strptime 校验")
    ck('json.loads(nodes)' in app and '应为 JSON 数组' in app, "nodes JSON 解析与错误透出")
    ck("async function loadWatchPerf" in html and "loadWatchPerf();     // 区间涨幅三列" in html,
       "前端回填函数 + loadWatch 尾部挂载")
    ck('class="perf-cell" data-k="chg1"' in html and 'data-k="gap"' in html
       and 'data-k="dca_ret"' in html, "固定占位格（今年/距高点/定投）")
    ck('perf-node-cell" data-ni=' in html or "perf-node-cell" in html, "节点占位格（data-ni 动态）")
    ck('id="perf-d1"' in html and "perfParamsChanged" in html and 'perfNodesDlg' in html,
       "基准日输入框 + 政策日编辑入口 + 改参数重拉")
    ck("localStorage.getItem('perf-d1')" in html and "localStorage.getItem('perf-nodes')" in html,
       "基准日/政策节点 localStorage 持久化恢复")
    ck('id="perf-freq"' in html and 'id="perf-dca"' in html
       and "localStorage.getItem('perf-freq')" in html and "localStorage.getItem('perf-dca')" in html,
       "定投频率下拉 + 每次股数输入 + 持久化")
    ck("&freq=' + encodeURIComponent(perfFreq())" in html and "'&dca=' + perfDca()" in html,
       "请求带 freq/dca")
    ck("PERF_NODES_DEFAULT" in html and "'2024-09-24'" in html
       and "'2025-04-07'" in html and "'2026-01-19'" in html,
       "默认政策节点（924/关税冲击/日内瓦/降两融）")
    ck('id="perf-th-d1"' in html and 'perf-node-th' in html and 'perfSyncHead' in html,
       "表头：今年固定 + 政策节点 th 动态注入")
    ck('colspan="${28 + perfNodes().length}"' in html, "锚定子行 colspan 随节点数动态（28=27固定+破净）")
    ck("/api/watchlist-perf?d1=" in html, "请求带两个基准日")
    ck("年内最高" in html and "现价距其" in html, "tooltip 口径文案")
    ck('data-k="yoy"' in html and "一年前" in html, "股价同比列 + tooltip")
    ck("定投收益" in html and "每周第一个交易日" in html and "每月第一个交易日" in html,
       "定投列表头改名 + tooltip 频率文案")
    ck("p.dca_start || p.chg1_date" in html, "定投起始日优先用窗内首交易日（新股无基准也能显示）")
    ck("fmt(p.high)}<br>${(p.high_date" in html, "距高点列百分比下方挂最高价+日期（用户要求）")
    ck('row["currency"]' in app, "端点附币种（定投投入/现值显示用）")


# ---------------- 源码级接线 ----------------

def test_wiring():
    app = Path("app.py").read_text(encoding="utf-8-sig")
    html = Path("static/index.html").read_text(encoding="utf-8")
    mod = Path("watch_fluct.py").read_text(encoding="utf-8")

    ck("import watch_fluct" in app, "app 导入 watch_fluct")
    ck('@app.get("/api/watchlist-fluctuation")' in app, "端点注册")
    ck("watch_fluct.build_comparison" in app, "调用模块主入口")
    ck('"klines": _da_kline' in app and '"quotes": fetch_quotes' in app
       and '"names": _stock_names' in app, "deps 接线三件套")
    ck("SELECT code FROM sa_watchlist" in app, "空 codes = 全部自选")
    ck("trade_snapshot.parse_close_on" in mod, "基准价复用 parse_close_on（≤date 回看）")

    ck('id="wf-card"' in html, "对比卡片")
    ck('id="wf-sel-all"' in html and "wfToggleAll" in html, "表头全选三态")
    ck('class="wf-cb"' in html and "wfSelOne" in html, "行勾选")
    ck("_wfSel.has(i.code)" in html, "loadWatch 重渲染后按 Set 回填勾选")
    ck("wfSyncSelInfo()" in html and "_wfSel.size" in html, "已选计数同步")
    ck('id="wf-date"' in html and "wfQuickRange" in html, "日期选择 + 快捷区间")
    ck("loadFluctuation()" in html and "/api/watchlist-fluctuation?date=" in html,
       "对比按钮与请求")
    ck("WF_COLORS" in html and "drawFluctChart" in html, "调色板与归一化曲线")
    ck("(v / base) * 100" in html, "归一化基准=100")
    ck("renderFluctuation(await api(" in html, "渲染接线")
    ck("q.capped" in html and "只对比前 30 只" in html, "截断提示透出")
    # market 的 TAB_LOADERS 不自动跑对比（避免拖慢首屏）
    mline = next((l for l in html.splitlines() if l.strip().startswith("market:")), "")
    ck("loadFluctuation" not in mline, "market loader 不自动拉对比")


def main():
    test_ma_last()
    test_ma_wiring()
    test_normalize_codes()
    test_parse_series()
    test_build_basic()
    test_base_weekend_lookback()
    test_quote_priority_and_fallback()
    test_failed_code_isolated()
    test_date_before_all_data()
    test_alignment_forward_fill()
    test_max_codes_and_dedup_in_build()
    test_bad_inputs()
    test_perf_row()
    test_wiring()
    test_perf_wiring()
    print()
    if FAILS:
        print(f"watch_fluct_test: {N - len(FAILS)}/{N}，失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print(f"watch_fluct_test: {N}/{N} 全过")


if __name__ == "__main__":
    main()
