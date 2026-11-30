# -*- coding: utf-8 -*-
"""离线断言：行情代理 data_service.market（不联网，所有 HTTP 都被 Fake 掉）。

跑法（在仓库根目录）：
    python tests/test_market_proxy.py
"""
import importlib.util
import os
import sys
from pathlib import Path

os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

# 仓库根目录**就是** data_service 包的内容（部署时平铺到 /opt/sa-data-service），
# 所以克隆出来的目录名可能不是 data_service。这里显式注册包名，
# 保证与部署环境 `python -m uvicorn data_service.api:app` 的 import 路径一致。
ROOT = Path(__file__).resolve().parents[1]
if "data_service" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "data_service", ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)])
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["data_service"] = _mod
    _spec.loader.exec_module(_mod)

from data_service import market as M  # noqa: E402

PASS = FAIL = 0


def chk(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


class FakeResp:
    def __init__(self, *, text="", content=b"", payload=None):
        self.text = text
        self.content = content
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        return None


# ---------- A. 符号映射 ----------
chk(M.secid_to_tx("1.600519") == "sh600519", "secid 1.")
chk(M.secid_to_tx("0.000158") == "sz000158", "secid 0.")
chk(M.secid_to_tx("116.02513") == "hk02513", "secid 116 补零")
chk(M.secid_to_tx("100.HSI") == "hkHSI", "secid 100 -> 指数")
chk(M.tx_to_secid("sh600519") == "1.600519", "tx sh")
chk(M.tx_to_secid("sz000158") == "0.000158", "tx sz")
chk(M.tx_to_secid("bj830799") == "0.830799", "tx bj -> 0.")
chk(M.tx_to_secid("hk00100") == "116.00100", "tx hk 补零")
chk(M.tx_to_secid("hkHSI") == "100.HSI", "tx hk 指数")
try:
    M.secid_to_tx("83.1")
    chk(False, "未知市场应 ValueError")
except ValueError:
    chk(True, "")
try:
    M.parse_secid("600519")
    chk(False, "裸代码应 ValueError")
except ValueError:
    chk(True, "")
chk(M._is_star("1.688795") is True, "star sh")
chk(M._is_star("0.688795") is True, "star sz")
chk(M._is_star("1.600519") is False, "star 非 688")

# ---------- B. 腾讯日K -> 东财 CSV ----------
BARS = [
    ["2026-10-21", "100", "101", "102", "99", "1000", {}, "1.23", "1010", ""],
    ["2026-10-22", "101", "103", "104", "100", "2000", {}, "2.34", "2060", ""],
]

captured = {}


def fake_get_tx(url, *, params=None, timeout=15, referer=None):
    captured["url"] = url
    captured["params"] = dict(params or {})
    return FakeResp(payload={"code": 0, "data": {"sh600519": {"qfqday": BARS}}})


M._get = fake_get_tx
rows = M._tx_kline("1.600519", 60, "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61", "", "")
chk(len(rows) == 2, "腾讯日K 2 根, got %s" % len(rows))
p0 = rows[0].split(",")
p1 = rows[1].split(",")
chk(p0[0] == "2026-10-21" and p0[1] == "100.00" and p0[2] == "101.00", "首根 OHLC")
chk(p0[5] == "1000.00", "A股 f56 手 原样, got %s" % p0[5])
chk(p0[6] == "10100000.00", "f57 = 万元*1e4, got %s" % p0[6])
chk(p0[10] == "1.23", "f61 换手率, got %s" % p0[10])
chk(p0[8] == "-" and p0[9] == "-", "首根涨跌幅/额无前收应 '-'")
chk(abs(float(p1[8]) - (103 - 101) / 101 * 100) < 0.005, "第二根涨跌幅")
chk(float(p1[9]) == 2.0, "第二根涨跌额")
chk("newfqkline" in captured["url"], "走 newfqkline")
chk(captured["params"]["param"] == "sh600519,day,,,60,qfq", "腾讯 param")

# 科创板：volume 是股 -> f56 手
captured.clear()
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"sh688795": {"qfqday": [
        ["2026-10-22", "10", "11", "12", "9", "12345", {}, "3.0", "0", ""]]}}})
r = M._tx_kline("1.688795", 10, "f51,f56,f57", "", "")
chk(r[0].split(",")[1] == "123.45", "科创板 f56 = 股/100, got %s" % r[0])

# 港股：volume 是股，原样
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"hk02513": {"day": [
        ["2026-10-22", "10", "11", "12", "9", "12345", {}, "3.0", "0", ""]]}}})
r = M._tx_kline("116.02513", 10, "f51,f56,f57", "", "")
chk(r[0].split(",")[1] == "12345.00", "港股 f56 原样, got %s" % r[0])
chk(r[0].split(",")[2] == "135795.00", "成交额缺失时 量*价 估算(股), got %s" % r[0])

# beg/end 过滤
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"sh600519": {"qfqday": BARS}}})
r = M._tx_kline("1.600519", 60, "f51,f53", "2026-10-22", "")
chk(len(r) == 1 and r[0].startswith("2026-10-22"), "beg 过滤")
r = M._tx_kline("1.600519", 60, "f51,f53", "", "2026-10-21")
chk(len(r) == 1 and r[0].startswith("2026-10-21"), "end 过滤")

# ---------- C. 实时行情 ----------
def build_tencent(fields_count, overrides):
    f = [""] * fields_count
    for i, v in overrides.items():
        f[i] = str(v)
    return "~".join(f)


a_txt = ('v_sh600519="%s";\n' % build_tencent(60, {
    1: "贵州茅台", 3: "1500.5", 4: "1490", 5: "1495", 6: "12345",
    30: "20261022150000", 31: "10.5", 32: "0.70", 33: "1510", 34: "1488",
    35: "1500/123/185000000", 37: "18500", 45: "18800", 49: "1.25"})
    + 'v_whHKDCNY="%s";\n' % build_tencent(6, {1: "港币人民币", 3: "0.9123"})
    + 'v_usAAPL="%s";\n' % build_tencent(40, {
        1: "苹果", 3: "230.1", 4: "228", 32: "0.92"}))


def fake_get_q(url, *, params=None, timeout=15, referer=None):
    if "hq.sinajs.cn" in url:
        return FakeResp(content='var hq_str_rt_hk00100="00100,MINIMAX-W,25.0,24.0,'
                                '25.5,23.8,25.2,1.2,5.0,25.1,24.9,123456789,'
                                '5000000,,,,,,2026/10/22,15:59:59";'
                                .encode("gbk"))
    return FakeResp(content=a_txt.encode("gbk"))


M._get = fake_get_q
q = M.quotes(["sh600519", "hk00100", "whHKDCNY", "usAAPL", "hkHSI"])
chk(q["quotes"]["sh600519"]["name"] == "贵州茅台", "腾讯 A 名称")
chk(q["quotes"]["sh600519"]["price"] == 1500.5, "腾讯 A 价格")
chk(q["quotes"]["sh600519"]["amount"] == 185000000.0, "f35 第三段=绝对额")
chk(q["quotes"]["sh600519"]["ratio"] == 1.25, "f49 量比")
chk(q["quotes"]["sh600519"]["market"] == "a", "A 市场")
chk(q["quotes"]["whHKDCNY"]["price"] == 0.9123, "汇率短字段可用, got %r"
    % q["quotes"]["whHKDCNY"])
chk(q["quotes"]["whHKDCNY"]["market"] == "fx", "汇率 market=fx")
chk(q["quotes"]["usAAPL"]["price"] == 230.1, "美股价格")
chk(q["quotes"]["usAAPL"]["change_pct"] == 0.92, "美股涨跌幅")
chk(q["quotes"]["usAAPL"]["market"] == "us", "美股 market")
chk(q["quotes"]["hk00100"]["price"] == 25.2, "港股新浪价格")
chk(q["quotes"]["hk00100"]["amount"] == 123456789.0, "港股成交额")
chk(q["quotes"]["hk00100"]["market"] == "hk", "港股 market")
chk(isinstance(q["quotes"]["hkHSI"], dict) and "error" in q["quotes"]["hkHSI"],
    "hkHSI 走腾讯（本 fixture 未给 -> error）")

# 港股缺市值 -> 腾讯补（第二次调用）
seen = {}


def fake_get_cap(url, *, params=None, timeout=15, referer=None):
    seen.setdefault("calls", []).append(url)
    if "qt.gtimg.cn" in url:
        return FakeResp(content=('v_hk00100="%s";'
                                 % build_tencent(50, {1: "MINIMAX-W", 45: "780.5"}))
                        .encode("gbk"))
    return fake_get_q(url, params=params, timeout=timeout, referer=referer)


M._get = fake_get_cap
M._hk_cap_cache.clear()
q2 = M.quotes(["hk00100"])
chk(q2["quotes"]["hk00100"]["market_cap"] == 780.5, "港股 f45 市值补齐")
chk(any("qt.gtimg.cn" in u for u in seen["calls"]), "市值确实走了腾讯")

# 空 symbols / 超 300
try:
    M.quotes([])
    chk(True, "")
except Exception:
    chk(False, "空列表不该抛")
try:
    M.quotes(["sh%06d" % i for i in range(301)])
    chk(False, "超 300 应 ValueError")
except ValueError:
    chk(True, "")

# ---------- D. 分时 ----------
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"sh600519": {"data": {
        "date": "20261022",
        "data": ["0930 100.0 10 1000.0", "0931 101.0 20 2020.0"]}}}})
i = M.intraday("sh600519", period="m5", count=10)
chk(i["has_ohlc"] is False or i["has_ohlc"] is True, "intraday 结构")
chk(abs(i["vwap"] - (1000 + 2020) / ((10 + 20) * 100)) < 1e-6, "A 股 VWAP 手*100")
chk(i["vwap_is_true"] is True, "分时 VWAP 可信标记")

# 港股：无 mkline，用分时合成 bars，且量是股
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"hk02513": {"data": {
        "date": "20261022",
        "data": ["0930 10.0 100 1000.0", "0931 12.0 100 1200.0"]}}}})
i = M.intraday("hk02513", period="m5", count=10)
chk(i["is_hk"] is True and i["source"] == "tx_trend", "港股走分时合成")
chk(abs(i["vwap"] - 2200 / 200) < 1e-6, "港股 VWAP 不乘 100, got %r" % i["vwap"])
chk(len(i["bars"]) == 2 and i["bars"][0]["datetime"] == "202610220930", "合成 bar 时间")

# 科创板 VWAP 也不乘 100（volume 已是股）
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"sh688795": {"data": {
        "date": "20261022",
        "data": ["0930 10.0 1000 10000.0", "0931 12.0 1000 12000.0"]}}}})
i = M.intraday("688795", period="m5", count=10)
chk(abs(i["vwap"] - 22000 / 2000) < 1e-6, "科创板 VWAP 不乘 100, got %r" % i["vwap"])

# ---------- F. 新浪分钟K（klt=5/15/30/60，A 股，2026-11-23） ----------
SINA_BARS = [
    {"day": "2026-11-20 15:00:00", "open": "1481.61", "high": "1485.75",
     "low": "1481.61", "close": "1485.75", "volume": "192200", "amount": "285574528.00"},
    {"day": "2026-11-21 09:35:00", "open": "10.00", "high": "11.00",
     "low": "9.00", "close": "10.50", "volume": "12345", "amount": "123456.00"},
    {"day": "2026-11-20 09:35:00", "open": "1450.89", "high": "1459.00",
     "low": "1449.60", "close": "1452.90", "volume": "134600", "amount": "195708378.00"},
]
captured.clear()
M._get = lambda url, *, params=None, timeout=15, referer=None: (
    captured.update(url=url, params=params, referer=referer),
    FakeResp(payload=SINA_BARS))[1]
r = M._sina_mkline("1.600519", 5, 1023)
chk(len(r) == 3, "新浪 3 根, got %d" % len(r))
chk(r[0].startswith("2026-11-20 09:35"), "升序排序")
p0 = r[0].split(",")
chk(p0[0] == "2026-11-20 09:35" and len(p0[0]) == 16, "f51 带时分（秒剥掉）")
chk(p0[1] == "1450.89" and p0[2] == "1452.9" and p0[3] == "1459.0"
    and p0[4] == "1449.6", "CSV 对齐 EM 字段序 f52开/f53收/f54高/f55低")
chk(float(p0[5]) == 1346.0, "量 股->手 /100, got %s" % p0[5])
chk("sina" in captured["url"] and captured["params"]["scale"] == "5"
    and captured["params"]["symbol"] == "sh600519", "请求参数（symbol/scale）")

# kline() 走 sina + 日期过滤
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(payload=SINA_BARS)
r = M.kline("1.600519", days=1023, klt=5, beg="2026-11-20", end="2026-11-20")
chk(r["source"] == "sina" and r["count"] == 2,
    "klt=5 走新浪并按日期过滤, got %d" % r["count"])
chk(all(k.split(",")[0][:10] == "2026-11-20" for k in r["klines"]), "只留请求日期的行")

# klt=1 / 港股 / source=tx / 非默认 fields -> ValueError
for label, fn in [
    ("klt=1 拒绝", lambda: M.kline("1.600519", klt=1)),
    ("港股无分钟源", lambda: M.kline("116.00700", klt=5)),
    ("source=tx 拒绝", lambda: M.kline("1.600519", klt=5, source="tx")),
    ("fields 非默认拒绝", lambda: M.kline("1.600519", klt=5, fields="f51,f53")),
]:
    try:
        fn()
        chk(False, label + "（竟然没报错）")
    except ValueError as exc:
        chk(True, label + "：%s" % str(exc)[:40])

# 窗口外日期 -> UpstreamError 带窗口说明
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload=[b for b in SINA_BARS if b["day"].startswith("2026-11-20")])
try:
    M.kline("1.600519", klt=5, beg="2026-09-01", end="2026-09-01")
    chk(False, "窗口外应报错")
except M.UpstreamError as exc:
    chk("窗口" in str(exc), "窗口外报错带窗口说明")

# source=em 保留（东财恢复后手动指定）：klt 透传
captured.clear()
M._get = lambda url, *, params=None, timeout=15, referer=None: (
    captured.update(url=url, params=params),
    FakeResp(payload={"data": {"klines": [
        "2026-11-20 09:35,1450.89,1452.90,1459.00,1449.60,1346,195708378.00"]}}))[1]
r = M.kline("1.600519", klt=5, beg="2026-11-20", end="2026-11-20", source="em")
chk(r["source"] == "em" and r["count"] == 1, "source=em 走东财并透传 klt")
chk(str(captured["params"].get("klt")) == "5", "klt=5 传给东财")

# 日K 回归：klt 默认 101 行为不变（auto 先东财失败退腾讯）
M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(
    payload={"data": {"klines": [
        "2026-10-21,100.00,101.00,102.00,99.00,1000,10100000.00"]}})
r = M.kline("1.600519", days=5)
chk(r["source"] == "em" and r["klines"][0].startswith("2026-10-21"), "日K 默认路径不变")


# ---------- I. PE(f39) 解析 + 港股回填 pe + 分红明细（2026-11-28 自选基本面列） ----------
M._hk_cap_cache.clear()
_pe_tx = ('v_sh600519="%s";' % build_tencent(60, {
    1: "贵州茅台", 3: "1472.36", 39: "22.40", 45: "18405.70", 46: "6.79"})
    + 'v_hk00100="%s";' % build_tencent(50, {
        1: "MINIMAX-W", 3: "110.1", 39: "-2.66"})
    + 'v_usIXIC="%s";' % build_tencent(40, {
        1: "纳斯达克", 3: "24129.5"})).encode("gbk")
fake_pe = lambda url, *, params=None, timeout=15, referer=None: (
    FakeResp(content=_pe_tx) if "qt.gtimg.cn" in url
    else fake_get_q(url, params=params, timeout=timeout, referer=referer))
M._get = fake_pe
q_pe = M.quotes(["sh600519", "hk00100", "usIXIC"])
chk(q_pe["quotes"]["sh600519"]["pe"] == 22.40, "A股 f39 = PE TTM")
chk(q_pe["quotes"]["sh600519"]["pb"] == 6.79, "A股 f46 = PB（破净列数据源）")
chk(q_pe["quotes"]["usIXIC"]["pe"] is None, "指数无 f39 → pe None（诚实）")
chk(q_pe["quotes"]["hk00100"]["market_cap"] is None, "港股基础行情仍无市值")
chk(q_pe["quotes"]["hk00100"]["pe"] == -2.66, "港股腾讯回填 f39 = PE（负=亏损）")

M._hk_cap_cache.clear()
_cap_pe_tx = ('v_hk00100="%s";' % build_tencent(50, {
    1: "MINIMAX-W", 45: "780.5", 39: "-2.66", 46: "3.67"})).encode("gbk")
fake_cap_pe = lambda url, *, params=None, timeout=15, referer=None: (
    FakeResp(content=_cap_pe_tx) if "qt.gtimg.cn" in url
    else fake_get_q(url, params=params, timeout=timeout, referer=referer))
M._get = fake_cap_pe
q3 = M.quotes(["hk00100"])
chk(q3["quotes"]["hk00100"]["market_cap"] == 780.5 and q3["quotes"]["hk00100"]["pe"] == -2.66,
    "港股回填同时带市值与 PE")
chk(q3["quotes"]["hk00100"]["pb"] == 3.67, "港股回填 PB")
chk(M._hk_cap_cache["hk00100"][3] > 0 and len(M._hk_cap_cache["hk00100"]) == 4,
    "缓存四元组 (市值, PE, PB, ts)")

# 分红明细：datacenter RPT_SHAREBONUS_DET → 滚动 12 月 DPS
from data_service import dividend as DD
_events = [
    {"EX_DIVIDEND_DATE": "2026-06-26 00:00:00", "PRETAX_BONUS_RMB": 280.2423},
    {"EX_DIVIDEND_DATE": "2025-12-19 00:00:00", "PRETAX_BONUS_RMB": 239.57},
    {"EX_DIVIDEND_DATE": "2025-06-26 00:00:00", "PRETAX_BONUS_RMB": 276.73},   # 刚好出窗(≤365天窗按日期算)
    {"EX_DIVIDEND_DATE": None, "PRETAX_BONUS_RMB": 999.0},                     # 未除权跳过
    # 港股分支用：金额在 PLAN_EXPLAIN 文本里（HK 走 _fetch_events_hk）
    {"EX_DIVIDEND_DATE": "2026-03-01 00:00:00", "PRETAX_BONUS_RMB": None,
     "PLAN_EXPLAIN": "每股派港币5.3元"},
    {"EX_DIVIDEND_DATE": "2026-09-01 00:00:00", "PRETAX_BONUS_RMB": None,
     "PLAN_EXPLAIN": "每股送1股"},   # 非现金行：HK 解析不了 → 跳过（不编造）
]
DD._get = lambda url, *, params=None, timeout=12, referer=None: FakeResp(payload={
    "result": {"data": _events, "count": 4}})
DD._CACHE.clear()
d1 = DD.trailing_dps("600519", today="2026-11-28")
chk(d1["dps_ttm"] == round((280.2423 + 239.57) / 10, 6), "滚动12月 DPS = (280.2423+239.57)/10")
chk(d1["last_ex_date"] == "2026-06-26" and d1["events"] == 2, "末次除权日与事件数")
chk(d1["error"] is None, "成功无 error")
d2 = DD.trailing_dps("000000", today="2026-11-28")   # 同 fake：窗口内无事件 → 0.0（真零分红）
# _events 首条 2026-06-26 在窗内，换 code 也命中缓存外新拉——用未分红 fake 重打
DD._get = lambda url, *, params=None, timeout=12, referer=None: FakeResp(
    payload={"result": {"data": [], "count": 0}})
DD._CACHE.clear()
d3 = DD.trailing_dps("300999", today="2026-11-28")
chk(d3["dps_ttm"] == 0.0 and d3["events"] == 0, "从未分红 → 0.0（不是 None）")
DD._get = lambda url, *, params=None, timeout=12, referer=None: FakeResp(payload={"result": None})
DD._CACHE.clear()
d4 = DD.trailing_dps("300998", today="2026-11-28")
chk(d4["dps_ttm"] is None and d4["error"], "上游失败 → None + error（不冒充 0）")
DD._get = lambda url, *, params=None, timeout=12, referer=None: FakeResp(payload={
    "result": {"data": _events, "count": 4}})          # 恢复正常 fake（d4 的坏 fake 不能残留）
DD._CACHE.clear()
# 港股真实 TTM 盈利（晶泰案例）：最新累计 − 上年同期 + 最近年报
_main_rows = [
    {"REPORT_DATE": "2026-06-30 00:00:00", "HOLDER_PROFIT": -251901000,
     "HOLDER_PROFIT_SQ": 82795000, "EPS_TTM": -0.13, "CURRENCY": "HKD",
     "OPERATE_INCOME": 393627000, "OPERATE_INCOME_YOY": -23.87,
     "OPERATE_INCOME_QOQ": -15.38, "HOLDER_PROFIT_YOY": -404.25,
     "HOLDER_PROFIT_QOQ": -270.47, "REPORT_TYPE": "中期分配"},
    {"REPORT_DATE": "2025-12-31 00:00:00", "HOLDER_PROFIT": 123747000,
     "HOLDER_PROFIT_SQ": -1516606000, "EPS_TTM": 0.08, "CURRENCY": "HKD",
     "REPORT_TYPE": "年度分配"},
]
_main_fake = lambda url, *, params=None, timeout=12, referer=None: FakeResp(
    payload={"result": {"data": _main_rows, "count": 2}})
_saved_get = DD._get
DD._get = _main_fake
m02228 = DD._fetch_hk_main("02228")
chk(m02228["ttm_profit"] == -210949000.0,
    "晶泰 TTM 归母净利 = −2.52−0.83+1.24 = −2.11 亿（亏损）")
chk(m02228["eps_ttm"] == -0.13 and m02228["report_date"] == "2026-06-30", "EPS_TTM/报告期透出")
chk(m02228["error"] is None, "TTM 计算成功")
chk(m02228["rev_yoy"] == -23.87 and m02228["np_yoy"] == -404.25
    and m02228["rev_qoq"] == -15.38 and m02228["np_qoq"] == -270.47,
    "港股主指标表自带同比/环比（零额外请求）")
chk(m02228["cumulative"] is True, "港股口径标记为累计")
chk(m02228["pb"] is None, "F10 无 PB_TTM → None（fake 未给）")
DD._get = _saved_get

# A股单季成长字段（东财 F10 DJD_*）
_a_main = lambda url, *, params=None, timeout=12, referer=None: FakeResp(
    payload={"result": {"data": [{
        "REPORT_DATE": "2026-09-30 00:00:00", "REPORT_DATE_NAME": "三季报",
        "DJD_TOI_YOY": 1.8179, "DJD_TOI_QOQ": -5.2,
        "DJD_DPNP_YOY": -0.2465, "DJD_DPNP_QOQ": 12.3}], "count": 1}})
DD._get = _a_main
am = DD._fetch_a_main("600519")
chk(am["rev_yoy"] == 1.8179 and am["rev_qoq"] == -5.2, "A股单季营收同比/环比")
chk(am["np_yoy"] == -0.2465 and am["np_qoq"] == 12.3, "A股单季净利同比/环比")
chk(am["report_type"] == "三季报", "报告期名透出")
DD._get = _saved_get

multi = DD.dividend_yields(["600519", "00100", "usIXIC"])
chk(multi["usIXIC"].get("note"), "美股代码明确 note 不编造")
chk(multi["00100"]["dps_ttm"] == 5.3, "港股 00100：每股派港币5.3元 → DPS=5.3（每股口径，不÷10）")
chk(multi["00100"]["events"] == 1 and multi["00100"]["last_ex_date"] == "2026-03-01",
    "港股事件数/末次除权日（每股送1股的行被跳过）")
chk("600519" in multi and multi["600519"]["dps_ttm"] is not None, "A股代码正常进表")


print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
