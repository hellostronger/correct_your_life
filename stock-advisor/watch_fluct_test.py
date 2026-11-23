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
    test_wiring()
    print()
    if FAILS:
        print(f"watch_fluct_test: {N - len(FAILS)}/{N}，失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print(f"watch_fluct_test: {N}/{N} 全过")


if __name__ == "__main__":
    main()
