"""watch_anchor（自选股锚定对标）离线测试：纯计算 + 侧车 CRUD + 静态接线。

全 stub 不联网不碰库；跑法：cd stock-advisor && python watch_anchor_test.py
"""
import ast
import json
import math
import sys
import tempfile
from pathlib import Path

import watch_anchor as WA

N = 0
FAILS = []


def ck(cond, label):
    global N
    N += 1
    if not cond:
        FAILS.append(label)
        print(f"  ✗ {label}")
    return cond


def approx(a, b, tol=1e-6):
    return a is not None and b is not None and abs(a - b) <= tol


# ---------------- A. to_cny_yi ----------------
print("A. to_cny_yi 折算")
fx = {"USD": 7.1, "HKD": 0.85, "CNY": None}
ck(WA.to_cny_yi(100, "CNY", fx) == 100, "CNY 恒等")
ck(approx(WA.to_cny_yi(8, "USD", fx), 56.8), "USD×7.1")
ck(approx(WA.to_cny_yi(700, "HKD", fx), 595.0), "HKD×0.85")
ck(WA.to_cny_yi(8, "USD", {"USD": None}) is None, "汇率 None → None 不编造")
ck(WA.to_cny_yi(8, "USD", {}) is None, "fx 空 → None")
ck(WA.to_cny_yi(None, "USD", fx) is None, "金额 None → None")
ck(WA.to_cny_yi(8, "JPY", fx) is None, "未知币种 → None")
ck(WA.to_cny_yi("8.5", "USD", fx) is not None, "字符串金额可解析")
ck(WA.to_cny_yi(float("nan"), "USD", fx) is None, "nan → None")

# ---------------- B. multiples ----------------
print("B. multiples 乘数")
ck(WA.multiples(595, 56.8, None)["p_arr"] == round(595 / 56.8, 4), "P/ARR 正常")
ck(WA.multiples(595, 0, 10)["p_arr"] is None, "ARR=0 → None")
ck(WA.multiples(595, None, 10)["p_arr"] is None, "ARR 缺 → None")
ck(WA.multiples(595, 56.8, 20)["p_pe"] == round(595 / 20, 4), "P/E 盈利正常")
ck(WA.multiples(595, 56.8, -20)["p_pe"] is None, "亏损 → P/E None（不编造）")
ck(WA.multiples(None, 56.8, 20)["p_arr"] is None, "市值缺 → None")

# ---------------- C. 指标行数学恒等式 ----------------
print("C. 指标行恒等式")
row = WA._metric_row("p_arr", 10.47, 15.43, 152.4)
ck(approx(row["chg"], round(15.43 / 10.47 - 1, 4), 1e-9), "chg = 目标/自票 − 1（4 位舍入）")
ck(approx(row["chg_pct"], round((15.43 / 10.47 - 1) * 100, 2), 1e-9), "chg_pct = chg×100（2 位舍入）")
ck(approx(row["implied_price"], 152.4 * (15.43 / 10.47), 0.01),
   "合理价 = 现价×(目标/自票)（3 位舍入容差 0.01）")
ck(WA._metric_row("p_arr", 10.47, None, 152.4) is None, "目标乘数缺 → None")
ck(WA._metric_row("p_pe", -5.0, 10.0, 152.4) is None, "自票负乘数 → None")

# ---------------- D. build_comparison 全链（stub deps） ----------------
print("D. build_comparison")
STORE = {
    "targets": [{"id": "anthropic", "name": "Anthropic", "ticker": "ANT",
                 "currency": "USD", "mcap_manual": None,
                 "arr": 823.3, "arr_ccy": "USD",
                 "profit": -807.0, "profit_ccy": "USD",
                 "as_of": "2026-10", "note": "", "updated_at": None}],
    "bindings": [{"code": "00100", "target_id": "anthropic",
                  "arr": 8.0, "arr_ccy": "USD",
                  "profit": -2.93, "profit_ccy": "USD",
                  "primary": "p_arr", "as_of": "2026-08", "note": "",
                  "updated_at": None},
                 {"code": "02513", "target_id": "anthropic",
                  "arr": 16.0, "arr_ccy": "USD",
                  "profit": -20.72, "profit_ccy": "CNY",
                  "primary": "p_pe", "as_of": "2026-08", "note": "",
                  "updated_at": None}],
}
us_calls = []


def dep_quotes(codes):
    out = {}
    for c in codes:
        if c == "00100":
            out[c] = {"code": c, "name": "MINIMAX-W", "market": "hk",
                      "currency": "HKD", "price": 152.4, "market_cap": 700.0}
        elif c == "02513":
            out[c] = {"code": c, "name": "智谱", "market": "hk",
                      "currency": "HKD", "price": 705.0, "market_cap": 2500.0}
        elif c == "600519":
            out[c] = {"code": c, "name": "贵州茅台", "market": "a",
                      "currency": "CNY", "price": 1485.0, "market_cap": 18654.0}
        else:
            out[c] = {"code": c, "error": "行情未返回"}
    return out


def dep_us(ticker):
    us_calls.append(ticker)
    if ticker == "ANT":
        return {"code": "ANT", "name": "Anthropic", "market": "us",
                "currency": "USD", "price": 111.5, "market_cap": 12700.0}
    return {}


DEPS = {"quotes": dep_quotes, "us_quote": dep_us,
        "fx": {"HKD": 0.85, "USD": 7.1}}
comp = WA.build_comparison(DEPS, STORE)

c = comp["00100"]
# 手算链：mcap 700亿HKD×0.85=595；ARR 8亿USD×7.1=56.8 → P/ARR=10.47...
# 目标：12700亿USD×7.1=90170；ARR 823.3×7.1=5845.43 → P/ARR=15.4245...
s_m = (700 * 0.85) / (8 * 7.1)
t_m = (12700 * 7.1) / (823.3 * 7.1)
ck(approx(c["mcap_cny_yi"], 595.0), "自票市值折 CNY")
ck(approx(c["metrics"]["p_arr"]["stock"], s_m, 1e-3), "自票 P/ARR")
ck(approx(c["metrics"]["p_arr"]["target"], t_m, 1e-3), "目标 P/ARR")
ck(approx(c["metrics"]["p_arr"]["chg"], t_m / s_m - 1, 1e-3), "应涨跌 chg")
ck(approx(c["metrics"]["p_arr"]["implied_price"], 152.4 * (t_m / s_m), 0.05),
   "合理价 00100")
ck(c["target"]["mcap_source"] == "auto", "目标市值来源=auto(ticker)")
ck(us_calls == ["ANT"], "us_quote 按 ticker 调用一次")
ck(c["arr"]["ratio"] == round((823.3 * 7.1) / (8 * 7.1), 3), "ARR 绝对倍数")
ck(c["primary_effective"] == "p_arr", "主指标 p_arr")
# 00100 亏损：p_pe 两边都亏损 → 不适用且 reason 写明
pe = c["metrics"]["p_pe"]
ck(pe["chg"] is None and "本票亏损" in (pe["reason"] or ""), "00100 亏损 P/E 不适用")

c2 = comp["02513"]
ck(c2["metrics"]["p_pe"]["chg"] is None, "02513 亏损 P/E None")
ck(c2["primary_effective"] == "p_arr", "主指标 P/E 不可用回落 p_arr（effective 如实）")
ck(c2["primary"] == "p_pe", "primary 字段保持用户选择")
ck(c2["profit"]["stock_ccy"] == "CNY" and c2["profit"]["stock"] == -20.72, "盈利币种 CNY 保留")

# 双方乘数恰好相等：chg=0/0% 是有效结论「持平」，不能被 falsy 判断
# 误判成「主指标不可用」而回落到另一个指标（2026-11-23 收尾修）。
# 自票 595亿CNY / 56.8亿CNY；目标手填 595亿CNY / 56.8亿CNY → 完全相等。
STORE_FLAT = {"targets": [{"id": "flat", "name": "等乘数目标", "ticker": "",
                           "currency": "CNY", "mcap_manual": 595.0,
                           "arr": 56.8, "arr_ccy": "CNY", "profit": None,
                           "profit_ccy": "CNY", "as_of": "", "note": "",
                           "updated_at": None}],
              "bindings": [{"code": "00100", "target_id": "flat", "arr": 8.0,
                            "arr_ccy": "USD", "profit": None, "profit_ccy": "USD",
                            "primary": "p_arr", "as_of": "", "note": "",
                            "updated_at": None}]}
flat = WA.build_comparison(DEPS, STORE_FLAT)["00100"]
ck(flat["metrics"]["p_arr"]["chg"] == 0.0 and flat["metrics"]["p_arr"]["chg_pct"] == 0.0,
   "乘数相等时 chg/chg_pct 精确为 0（持平）")
ck(flat["primary_effective"] == "p_arr", "持平 0% 不误判不可用、不回落")
ck(approx(flat["metrics"]["p_arr"]["implied_price"], 152.4, 1e-6),
   "持平时合理价 = 现价")

# 缺失场景：行情失败 / 目标不存在 / fx 缺
STORE_BAD = {"targets": [{"id": "x", "name": "目标X", "ticker": "", "currency": "USD",
                          "mcap_manual": 100.0, "arr": 10.0, "arr_ccy": "USD",
                          "profit": None, "profit_ccy": "USD", "as_of": "", "note": "",
                          "updated_at": None}],
             "bindings": [{"code": "999999", "target_id": "x", "arr": 1.0,
                           "arr_ccy": "USD", "profit": None, "profit_ccy": "CNY",
                           "primary": "p_arr", "as_of": "", "note": "", "updated_at": None},
                          {"code": "00100", "target_id": "ghost", "arr": 1.0,
                           "arr_ccy": "USD", "profit": None, "profit_ccy": "CNY",
                           "primary": "p_arr", "as_of": "", "note": "", "updated_at": None}]}
comp_bad = WA.build_comparison(DEPS, STORE_BAD)
ck(any("行情" in m for m in comp_bad["999999"]["missing"]), "坏码行情失败进 missing")
ck(any("不存在" in m for m in comp_bad["00100"]["missing"]), "目标不存在进 missing")
comp_nofx = WA.build_comparison(
    {"quotes": dep_quotes, "us_quote": dep_us, "fx": {"HKD": None, "USD": None}}, STORE)
ck(comp_nofx["00100"]["mcap_cny_yi"] is None, "汇率缺 → 市值 None 不编造")
ck(any("折算失败" in m for m in comp_nofx["00100"]["missing"]), "折算失败进 missing")

# 手填市值优先：mcap_manual 非空时 us_quote 不再调用
STORE_MANUAL = {"targets": [{"id": "m", "name": "目标M", "ticker": "MSFT",
                             "currency": "USD", "mcap_manual": 30000.0,
                             "arr": 100.0, "arr_ccy": "USD", "profit": None,
                             "profit_ccy": "USD", "as_of": "", "note": "",
                             "updated_at": None}],
                "bindings": [{"code": "00100", "target_id": "m", "arr": 8.0,
                              "arr_ccy": "USD", "profit": None, "profit_ccy": "CNY",
                              "primary": "p_arr", "as_of": "", "note": "",
                              "updated_at": None}]}
us_calls.clear()
comp_m = WA.build_comparison(DEPS, STORE_MANUAL)
ck(us_calls == [], "手填市值优先，us_quote 不调用")
ck(approx(comp_m["00100"]["target"]["mcap_cny_yi"], 30000 * 7.1), "手填市值折 CNY")
ck(comp_m["00100"]["target"]["mcap_source"] == "manual", "来源=manual")

# ---------------- E. 侧车 CRUD（tmp 文件） ----------------
print("E. 侧车 CRUD")
tmp = Path(tempfile.mkdtemp()) / "watch_anchor.json"
ck(WA.ensure_defaults(tmp) is True, "ensure_defaults 首次创建")
ck(WA.ensure_defaults(tmp) is False, "ensure_defaults 幂等（第二次不动）")
st = WA.load_store(tmp)
ck(len(st["targets"]) == 1 and st["targets"][0]["id"] == "anthropic", "预填目标 anthropic")
ck([b["code"] for b in st["bindings"]] == ["02513", "00100"], "预填绑定 02513/00100")
ck(st["targets"][0]["ticker"] == "ANT" and st["targets"][0]["mcap_manual"] is None,
   "预填 ANT 市值自动（不手填旧值）")
ck(st["bindings"][0]["arr_ccy"] == "USD" and st["bindings"][1]["profit"] == -2.93,
   "预填币种/数值")

WA.save_target(tid="t2", name="目标B", ticker="msft", arr=100, arr_ccy="USD",
               profit=-5, profit_ccy="USD", path=tmp)
st = WA.load_store(tmp)
ck(any(t["id"] == "t2" and t["ticker"] == "MSFT" for t in st["targets"]),
   "save_target 新增+ticker 大写")
WA.save_target(tid="t2", name="目标B2", path=tmp)
ck([t["name"] for t in WA.load_store(tmp)["targets"] if t["id"] == "t2"] == ["目标B2"],
   "save_target upsert 覆盖")
auto = WA.save_target(name="自动id目标", path=tmp)
ck(WA._TID_RE.fullmatch(auto["id"]) is not None, "id 缺省自动生成且合法")

for bad, label in [
        (dict(name="  "), "空名称拒绝"),
        (dict(name="x", tid="坏!id"), "非法 id 拒绝"),
        (dict(name="x", ticker="1BAD"), "非法 ticker 拒绝"),
        (dict(name="x", arr=-1), "负 ARR 拒绝"),
        (dict(name="x", mcap_manual=-2), "负市值拒绝"),
        (dict(name="x", currency="JPY"), "非法币种拒绝")]:
    try:
        WA.save_target(path=tmp, **bad)
        ck(False, label)
    except ValueError:
        ck(True, label)

WA.save_binding("0100", "anthropic", arr=8, arr_ccy="USD", profit=-2.93,
                profit_ccy="USD", primary="p_arr", path=tmp)
ck(any(b["code"] == "00100" for b in WA.load_store(tmp)["bindings"]),
   "binding code 4 位补零成 00100 + upsert")
try:
    WA.save_binding("100", "anthropic", path=tmp)
    ck(False, "3 位代码拒绝（歧义不补零）")
except ValueError:
    ck(True, "3 位代码拒绝（歧义不补零）")
try:
    WA.save_binding("600519", "ghost", path=tmp)
    ck(False, "未知目标 binding 拒绝")
except ValueError:
    ck(True, "未知目标 binding 拒绝")
try:
    WA.save_binding("abc", "anthropic", path=tmp)
    ck(False, "非数字代码拒绝")
except ValueError:
    ck(True, "非数字代码拒绝")
try:
    WA.save_binding("600519", "anthropic", primary="p_s", path=tmp)
    ck(False, "非法主指标拒绝")
except ValueError:
    ck(True, "非法主指标拒绝")

res = WA.delete_target("anthropic", path=tmp)
ck(res["ok"] and set(res["unbound"]) == {"00100", "02513"}, "删目标级联解绑并返回列表")
ck(not any(b["target_id"] == "anthropic" for b in WA.load_store(tmp)["bindings"]),
   "级联解绑后无残留 binding")
try:
    WA.delete_target("anthropic", path=tmp)
    ck(False, "删不存在目标 404 语义")
except ValueError:
    ck(True, "删不存在目标拒绝")
try:
    WA.delete_binding("600519", path=tmp)
    ck(False, "删不存在 binding 拒绝")
except ValueError:
    ck(True, "删不存在 binding 拒绝")

# 损坏文件：读容错、写拒绝（绝不静默覆盖销毁手填数据）
tmp2 = Path(tempfile.mkdtemp()) / "broken.json"
tmp2.write_text("{oops not json", encoding="utf-8")
st2 = WA.load_store(tmp2)
ck(st2.get("error"), "损坏文件读取返回 error（不 fake）")
try:
    WA.save_target(name="x", path=tmp2)
    ck(False, "损坏文件拒绝写入")
except ValueError:
    ck(True, "损坏文件拒绝写入")
ck("{oops" in tmp2.read_text(encoding="utf-8"), "损坏文件内容未被覆盖")

# ---------------- F. 红线与静态接线 ----------------
print("F. 红线与静态接线")
mod_src = Path("watch_anchor.py").read_text(encoding="utf-8")
tree = ast.parse(mod_src)
imports = set()
for node in ast.walk(tree):
    if isinstance(node, ast.Import):
        imports |= {a.name for a in node.names}
    elif isinstance(node, ast.ImportFrom):
        imports.add(node.module or "")
ck("app" not in imports and "psycopg2" not in imports,
   "模块不 import app / psycopg2（AST 级）")

app_src = Path("app.py").read_text(encoding="utf-8")
for needle, label in [
        ("import watch_anchor", "app import watch_anchor"),
        ("def _usd_cny_rate", "_usd_cny_rate 定义"),
        ("whUSDCNY", "whUSDCNY 符号"),
        ('_USD_FX_CACHE', "USD 汇率缓存"),
        ('"/api/watch-anchor"', "GET 端点"),
        ('"/api/watch-anchor/target"', "POST target 端点"),
        ('"/api/watch-anchor/target/{tid}"', "DELETE target 端点"),
        ('"/api/watch-anchor/binding"', "POST binding 端点"),
        ('"/api/watch-anchor/binding/{code}"', "DELETE binding 端点"),
        ("watch_anchor.ensure_defaults()", "GET 里 ensure_defaults"),
        ("watch_anchor.build_comparison", "GET 里 build_comparison"),
        ('_anchor_deps', "deps 组装"),
        ("WatchTargetIn", "WatchTargetIn 模型"),
        ("WatchBindingIn", "WatchBindingIn 模型"),
        ('"market_cap": _to_float(q.get("market_cap"))', "_us_quote 保留 market_cap")]:
    ck(needle in app_src, f"app.py: {label}")

html_src = Path("static/index.html").read_text(encoding="utf-8")
for needle, label in [
        ("function ancDetailShell", "展开子行模板"),
        ('data-anc="${code}"', "子行 data-anc"),
        ("function ancPaint", "ancPaint 回填"),
        ("async function loadWatchAnchor", "loadWatchAnchor"),
        ("function ancToggle", "ancToggle"),
        ("async function anchorBindDlg", "绑定弹窗"),
        ("async function anchorTargetsDlg", "目标管理弹窗"),
        ("async function ancUnbind", "解除绑定"),
        ("ancToggle('${i.code}')", "行内按钮接线"),
        ("loadWatchAnchor();   // 锚定对标", "loadWatch 尾部挂载"),
        ("_ancOpen.has(i.code) ? ancDetailShell(i.code) : ''", "重渲染保持展开态"),
        ("🧭 锚定目标", "目标管理入口按钮"),
        ("anc-detail", "CSS/结构类名"),
        ("/api/watch-anchor", "前端调 GET 端点"),
        ("jsonPost('/api/watch-anchor/binding'", "前端 POST binding"),
        ("jsonPost('/api/watch-anchor/target'", "前端 POST target"),
        ("jsonDelete_('/api/watch-anchor/binding/'", "前端 DELETE binding"),
        ("jsonDelete_('/api/watch-anchor/target/'", "前端 DELETE target"),
        ("应涨", "结论文案"),
        ("合理价", "合理价文案")]:
    ck(needle in html_src, f"index.html: {label}")
ck("f.allow_negative ? '' : 'min=\"0\"'" in html_src,
   "formDlg 数字框默认 min=0，可显式允许负数")
ck(html_src.count("allow_negative: true") == 6,
   "锚定目标/绑定弹窗亏损/净现金/增速字段允许填负数（各 3 项）")
render_test = Path("watch_anchor_render_test.js")
ck(render_test.exists(), "前端渲染离线测试存在（真函数 + stub DOM）")
if render_test.exists():
    rsrc = render_test.read_text(encoding="utf-8")
    for needle, label in [("colspan=\"${28 + nNodes}\"", "子行列数"), ("class=\"up\"", "应涨红色"),
                          ("class=\"down\"", "应跌绿色"), ("本票亏损，P/E 不适用", "亏损 P/E 标注"),
                          ("ancPaint", "徽标回填"), ("loadWatchAnchor", "GET 缓存"),
                          ("anchorBindDlg", "绑定弹窗"), ("anchorTargetsDlg", "目标弹窗")]:
        ck(needle in rsrc, f"render_test: {label}")

# ---------------- G. 多组 ARR 情景假设 ----------------
print("G. 多组 ARR 情景假设")

# G1. 文本解析：名称|ARR亿|币种|备注
sc = WA.parse_scenarios("乐观30亿|30|USD|若 ARR 达 30 亿\n悲观12亿|12|USD|竞争加剧\n\n持平|16")
ck(len(sc) == 3, "多行解析 3 组（空行忽略）")
ck(sc[0]["name"] == "乐观30亿" and sc[0]["arr"] == 30.0 and sc[0]["arr_ccy"] == "USD",
   "情景字段 name/arr/ccy")
ck(sc[0]["note"] == "若 ARR 达 30 亿" and sc[2]["arr"] == 16.0 and sc[2]["arr_ccy"] == "USD",
   "备注解析 + 币种缺省 USD")
ck(len(WA.parse_scenarios(None)) == 0 and len(WA.parse_scenarios("")) == 0,
   "None/空串 → 空情景列表")
for bad, label in [("无ARR||USD|x", "缺 ARR 拒绝"),
                   ("负|-5|USD|x", "负 ARR 拒绝"),
                   ("坏币|30|JPY|x", "非法币种拒绝")]:
    try:
        WA.parse_scenarios(bad)
        ck(False, label)
    except ValueError:
        ck(True, label)
ck(len(WA.parse_scenarios("\n".join(f"S{i}|{i}|USD|" for i in range(20)))) == WA.SCEN_MAX,
   f"超 {WA.SCEN_MAX} 组截断")
ck(WA.parse_scenarios([{"name": "列表组", "arr": "9.5", "arr_ccy": "HKD", "note": "n"}])[0]["arr"] == 9.5,
   "字典列表入参可解析")

# G2. 计算：同一目标估值锚下，每组 ARR 各自算合理价（复用 P/ARR 口径）
STORE_G = json.loads(json.dumps(STORE))
STORE_G["bindings"][0]["scenarios"] = [
    {"name": "乐观30亿", "arr": 30.0, "arr_ccy": "USD", "note": "x"},
    {"name": "悲观4亿", "arr": 4.0, "arr_ccy": "USD", "note": ""},
]
comp_g = WA.build_comparison(DEPS, STORE_G)
sg = comp_g["00100"]["scenarios"]
ck(len(sg) == 2, "计算结果带 2 组情景")
base = comp_g["00100"]["metrics"]["p_arr"]
tmult = base["target"]
ck(approx(sg[0]["target_multiple"], tmult) and approx(sg[1]["target_multiple"], tmult),
   "两组情景共用同一目标 P/ARR 乘数")
# 现价 152.4、市值 595亿CNY；30亿USD×7.1=213 → 自票乘数 595/213≈2.79 → chg=tmult/2.79−1
sm30 = 595 / (30 * 7.1)
ck(approx(sg[0]["stock_multiple"], sm30, 1e-3), "30亿情景自票乘数 = 市值/ARR")
ck(approx(sg[0]["chg_pct"], (tmult / sm30 - 1) * 100, 1e-2), "30亿情景 chg_pct 口径一致")
ck(approx(sg[0]["implied_price"], 152.4 * (tmult / sm30), 0.05), "30亿情景合理价自洽")
ck(sg[0]["chg_pct"] > sg[1]["chg_pct"], "ARR 越高涨幅越大（乐观>悲观）")
ck(sg[0]["name"] == "乐观30亿" and sg[0]["note"] == "x", "情景 name/note 透出")
ck("scenarios" in comp_g["02513"] and comp_g["02513"]["scenarios"] == [],
   "未录情景的票 scenarios=[]")

# G3. 写盘：省略 scenarios 保留原组；空串清空；传新文本覆盖
tmp3 = Path(tempfile.mkdtemp()) / "wa.json"
WA.ensure_defaults(tmp3)
WA.save_binding("02513", "anthropic", arr=16, arr_ccy="USD", profit=-20.72,
                profit_ccy="CNY", scenarios="乐观30亿|30|USD|x\n悲观12亿|12|USD|y", path=tmp3)
b3 = next(b for b in WA.load_store(tmp3)["bindings"] if b["code"] == "02513")
ck(len(b3["scenarios"]) == 2, "save_binding 写入 2 组情景")
WA.save_binding("02513", "anthropic", arr=17, arr_ccy="USD", path=tmp3)  # 省略 scenarios
b3 = next(b for b in WA.load_store(tmp3)["bindings"] if b["code"] == "02513")
ck(b3["arr"] == 17 and len(b3["scenarios"]) == 2, "省略 scenarios 保留原情景（不误删）")
WA.save_binding("02513", "anthropic", arr=17, arr_ccy="USD", scenarios="", path=tmp3)
b3 = next(b for b in WA.load_store(tmp3)["bindings"] if b["code"] == "02513")
ck(len(b3["scenarios"]) == 0, "空串清空全部情景")

# G4. 静态接线：前端有情景输入/渲染/传参
html_src2 = Path("static/index.html").read_text(encoding="utf-8")
for needle, label in [("多组 ARR 情景（每行一组）", "前端情景输入框"),
                      ("anc-scen", "情景渲染 CSS/结构")]:
    ck(needle in html_src2, f"index.html: {label}")
ck("as_of: vals.as_of, note: vals.note, scenarios: vals.scenarios" in html_src2,
   "绑定 POST 载荷带 scenarios")
ck("c.scenarios || []" in html_src2, "展开行渲染读取 computed.scenarios")

# ---------- H. 毛利率与 P/GP 折算（2026-11-24） ----------
ck(WA._norm_gm(85.5) == 85.5 and WA._norm_gm(None) is None and WA._norm_gm(0) == 0,
   "H _norm_gm：百分数/空/0")
for bad in (-1, 100.01, "abc"):
    try:
        WA._norm_gm(bad); ck(False, f"H 非法毛利率 {bad} 应拒绝")
    except ValueError:
        ck(True, f"H 非法毛利率 {bad} 拒绝")
ck(WA.gp_multiple(1000, 100, 50) == 20.0, "H P/GP=市值/(ARR×GM)=1000/(100×0.5)=20")
ck(WA.gp_multiple(1000, 100, None) is None and WA.gp_multiple(1000, 100, 0) is None,
   "H 未录/0 毛利率 → P/GP None（不编造）")
ps_h = WA.parse_scenarios("乐观30亿|30|USD|备注|35\n旧格式|12|USD|老备注")
ck(len(ps_h) == 2 and ps_h[0]["gm"] == 35.0 and ps_h[1]["gm"] is None,
   "H 情景第5段毛利率 + 旧4段格式兼容")

# 端到端：目标三口径 GM + 个股 GM，三行都算；低毛利个股 P/GP 合理价低于 P/ARR
store_h = {"targets": [{"id": "t", "name": "T", "arr": 810, "arr_ccy": "USD",
                        "ticker": "ANT", "gm_gaap": 85.5, "gm_channel": 65, "gm_all": 45}],
           "bindings": [{"code": "02513", "target_id": "t", "arr": 16, "arr_ccy": "USD",
                         "gm": 26.4, "primary": "p_arr",
                         "scenarios": [{"name": "30亿", "arr": 30, "arr_ccy": "USD", "gm": 35}]}]}
deps_h = {"quotes": lambda codes: {c: {"price": 100.0, "currency": "HKD",
                                       "market_cap": 200.0, "name": c} for c in codes},
          "us_quote": lambda t: {"market_cap": 11800.0, "currency": "USD"},
          "fx": {"HKD": 0.85, "USD": 7.0}}
comp_h = WA.build_comparison(deps_h, store_h)["02513"]
pgp_h = comp_h["pgp"]
ck(pgp_h["stock_gm"] == 26.4, "H 结果透出个股毛利率")
ck(set(pgp_h["rows"]) == {"gm_gaap", "gm_channel", "gm_all"}, "H 三口径各一行")
ck(all(pgp_h["rows"][k]["chg_pct"] is not None for k in WA.GM_LABELS), "H 三口径都算出")
ck(pgp_h["rows"]["gm_gaap"]["chg_pct"] < pgp_h["rows"]["gm_all"]["chg_pct"],
   "H 目标 GM 越低（口径越严）→ 合理价涨幅越大")
ck(pgp_h["rows"]["gm_gaap"]["implied_price"] < comp_h["metrics"]["p_arr"]["implied_price"],
   "H 低毛利个股：P/GP 合理价 < P/ARR 合理价（结论翻转）")
sc_h = comp_h["scenarios"][0]
ck(sc_h["gm"] == 35 and len(sc_h["pgp_rows"]) == 3, "H 情景毛利率透出 + 三口径")
# 情景未给 GM → 继承个股 26.4
store_h2 = {"targets": store_h["targets"],
            "bindings": [dict(store_h["bindings"][0], scenarios=[{"name": "x", "arr": 30, "arr_ccy": "USD"}])]}
sc_h2 = WA.build_comparison(deps_h, store_h2)["02513"]["scenarios"][0]
ck(sc_h2["gm"] == 26.4, "H 情景未录 GM 继承个股 GM")
# 无 GM → 不崩、reason 明确
store_h3 = {"targets": [{"id": "t", "name": "T", "arr": 810, "arr_ccy": "USD", "ticker": "ANT"}],
            "bindings": [{"code": "02513", "target_id": "t", "arr": 16, "arr_ccy": "USD"}]}
comp_h3 = WA.build_comparison(deps_h, store_h3)["02513"]
ck(comp_h3["pgp"]["stock_gm"] is None and
   all(comp_h3["pgp"]["rows"][k]["chg_pct"] is None for k in WA.GM_LABELS),
   "H 无 GM 时三口径均为 None、不编造")
ck(comp_h3["metrics"]["p_arr"]["chg_pct"] is not None, "H 无 GM 不影响原 P/ARR 结论（向后兼容）")
# 写盘：三口径 GM 持久化
tmp_h = Path(tempfile.mkdtemp()) / "wa.json"
WA.save_target("anthropic", "Anthropic", ticker="ANT", arr=810, arr_ccy="USD",
               gm_gaap=85.5, gm_channel=65, gm_all=45, path=tmp_h)
t_h = next(t for t in WA.load_store(tmp_h)["targets"] if t["id"] == "anthropic")
ck(t_h["gm_views"]["gm_gaap"] == 85.5 and t_h["gm_views"]["gm_all"] == 45,
   "H 目标三口径 GM 落盘（读回归一到 gm_views）")
WA.save_binding("02513", "anthropic", arr=16, arr_ccy="USD", gm=26.4, path=tmp_h)
b_h = next(b for b in WA.load_store(tmp_h)["bindings"] if b["code"] == "02513")
ck(b_h["gm"] == 26.4, "H 个股 GM 落盘")
# 静态接线
html_h = Path("static/index.html").read_text(encoding="utf-8")
for needle, label in [("P/GP 毛利率折算", "P/GP 展示块"),
                      ("gm_gaap: vals.gm_gaap", "目标 POST 带三口径 GM"),
                      ("gm: vals.gm", "绑定 POST 带个股 GM"),
                      ("s.pgp_rows", "情景 P/GP 渲染")]:
    ck(needle in html_h, f"H index.html: {label}")

# ---------- I. 四修正视角（前瞻ARR / EV / 增速 / 口径提示） ----------
print("I. 四修正视角")
ck(WA.arr_effective({"arr": 8, "arr_ccy": "USD"})["basis"] == "original",
   "I 无前瞻 → basis=original")
eff = WA.arr_effective({"arr": 8, "arr_ccy": "USD", "arr_latest": 20,
                        "arr_latest_ccy": "USD", "arr_latest_asof": "2026-11"})
ck(eff["basis"] == "latest" and eff["value"] == 20 and eff["as_of"] == "2026-11",
   "I 有前瞻 → basis=latest + 时点")
ck(eff["original"] == 8, "I 前瞻值保留原 ARR 作对照")
ck(WA.arr_effective({})["value"] is None, "I 全空 → value=None 不编造")
ck(WA.ev_multiple(100, 10, 20) == 8.0, "I EV/ARR=(100−20)/10=8")
ck(WA.ev_multiple(100, 10, -20) == 12.0, "I 净债务(负净现金) → EV 更大")
ck(WA.ev_multiple(100, 10, None) is None, "I 缺净现金 → None（不默认0）")
ck(WA.ev_multiple(10, 10, 20) is None, "I EV≤0 → None")
ck(WA.growth_adj_multiple(10, 100) == 5.0, "I 增速调整=10/(1+100%)=5")
ck(WA.growth_adj_multiple(10, -50) == 20.0, "I 负增速 → 调整乘数放大")
ck(WA.growth_adj_multiple(10, None) is None and WA.growth_adj_multiple(10, -100) is None,
   "I 增速缺/≤-100 → None")
ck(len(WA.CAVEATS) == 4 and any("会计口径" in x for x in WA.CAVEATS),
   "I 口径风险提示 4 条含会计口径")

# 端到端：前瞻ARR 改变主结论，EV/增速补齐后有合理价，缺一方回落 None
STORE_I = {
    "targets": [{"id": "anthropic", "name": "Anthropic", "ticker": "ANT",
                 "arr": 810, "arr_ccy": "USD",
                 "arr_latest": 810, "arr_latest_ccy": "USD", "arr_latest_asof": "2026-10-31",
                 "net_cash": 892, "net_cash_ccy": "USD", "growth": 100,
                 "gm_gaap": 85.5, "gm_channel": 65, "gm_all": 45}],
    "bindings": [{"code": "00100", "target_id": "anthropic",
                  "arr": 8, "arr_ccy": "USD",
                  "arr_latest": 20, "arr_latest_ccy": "USD", "arr_latest_asof": "2026-11",
                  "net_cash": 25, "net_cash_ccy": "USD", "growth": 283,
                  "gm": 17.9, "primary": "p_arr"}]}
DEPS_I = {"quotes": lambda cs: {"00100": {"price": 104.3, "currency": "HKD",
                                           "market_cap": 367.6, "name": "MINIMAX"}},
          "us_quote": lambda tk: {"market_cap": 11600, "currency": "USD"},
          "fx": {"HKD": 0.8497, "USD": 6.666}}
r_i = WA.build_comparison(DEPS_I, STORE_I)["00100"]
v = r_i["views"]
ck(v["arr_used"]["stock"]["basis"] == "latest", "I 端到端：自票用前瞻 ARR")
ck(v["arr_used"]["stock"]["as_of"] == "2026-11", "I 端到端：时点透出")
s_m_old = (367.6 * 0.8497) / (8 * 6.666)
s_m_new = (367.6 * 0.8497) / (20 * 6.666)
ck(approx(r_i["metrics"]["p_arr"]["stock"], s_m_old, 1e-3), "I 老 P/ARR 口径不变（用原 arr）")
ck(approx(v["p_arr_eff"]["stock"], s_m_new, 1e-3), "I 前瞻 P/ARR 用 arr_latest（远高于老口径合理价）")
ck(v["p_arr_eff"]["implied_price"] > r_i["metrics"]["p_arr"]["implied_price"],
   "I 前瞻合理价 > 老合理价（解决时点错配）")
ck(v["ev_arr"]["stock"] is not None and v["ev_arr"]["target"] is not None,
   "I EV/ARR 双方都算出")
ck(v["ev_arr"]["stock_ev_cny_yi"] is not None and v["ev_arr"]["target_ev_cny_yi"] is not None,
   "I EV 绝对额透出")
ck(v["ev_arr"]["implied_price"] is not None and v["ev_arr"]["chg_pct"] > 0,
   "I EV 口径有合理价且应涨（净现金抹平市值差）")
# EV 合理价严格推导校验：fair_mcap = target_ev_arr × stock_arr_eff + stock_net_cash
exp_fair = v["ev_arr"]["target"] * v["arr_used"]["stock_cny_yi"] + v["ev_arr"]["stock_net_cash_cny_yi"]
ck(approx(v["ev_arr"]["fair_mcap_cny_yi"], exp_fair, 0.01), "I EV 合理市值推导自洽")
ck(approx(v["ev_arr"]["implied_price"], 104.3 * exp_fair / (367.6 * 0.8497), 0.05),
   "I EV 合理价 = 现价×合理市值/当前市值")
ck(v["growth_adj"]["growth_stock"] == 283 and v["growth_adj"]["growth_target"] == 100,
   "I 增速双方透出")
ck(v["growth_adj"]["implied_price"] is not None, "I 增速调整有合理价")
ck(approx(v["growth_adj"]["stock"], s_m_new / (1 + 2.83), 1e-3),
   "I 增速调整乘数 = 前瞻P/ARR÷(1+283%)")
ck(v["growth_adj"]["implied_price"] > v["p_arr_eff"]["implied_price"],
   "I 本票增速更高 → 增速调整合理价 > 前瞻合理价（PEG 溢价）")

# 缺字段：不崩、None、reason 明确；老行为（无 views 数据）向后兼容
STORE_I2 = {"targets": [{"id": "t", "name": "T", "arr": 100, "arr_ccy": "USD", "ticker": "X"}],
            "bindings": [{"code": "00100", "target_id": "t", "arr": 10, "arr_ccy": "USD"}]}
r_i2 = WA.build_comparison(DEPS_I, STORE_I2)["00100"]
ck(r_i2["views"]["arr_used"]["stock"]["basis"] == "original", "I 缺前瞻 → basis=original（回落）")
ck(r_i2["views"]["ev_arr"]["chg_pct"] is None and "净现金" in r_i2["views"]["ev_arr"]["reason"],
   "I 缺净现金 → EV None + reason 明确")
ck(r_i2["views"]["growth_adj"]["chg_pct"] is None and "增速" in r_i2["views"]["growth_adj"]["reason"],
   "I 缺增速 → 调整 None + reason 明确")
ck(r_i2["metrics"]["p_arr"]["chg_pct"] is not None, "I 缺新字段不影响老 P/ARR（向后兼容）")

# 情景：明确替换 ARR，前瞻值不得盖过情景假设
STORE_I3 = json.loads(json.dumps(STORE_I))
STORE_I3["bindings"][0]["scenarios"] = [{"name": "悲观5亿", "arr": 5, "arr_ccy": "USD"}]
r_i3 = WA.build_comparison(DEPS_I, STORE_I3)["00100"]
sc_i3 = r_i3["scenarios"][0]
ck(approx(sc_i3["stock_multiple"], (367.6 * 0.8497) / (5 * 6.666), 1e-3),
   "I 情景 ARR 生效（前瞻值已清空，未被盖过）")
ck(sc_i3["view_ev"] is not None and sc_i3["view_growth"] is not None,
   "I 情景带 EV/增速视角")

# 写盘：新字段持久化
tmp_i = Path(tempfile.mkdtemp()) / "wa.json"
WA.save_target("anthropic", "Anthropic", ticker="ANT", arr=810, arr_ccy="USD",
               arr_latest=811, arr_latest_ccy="USD", arr_latest_asof="2026-11-01",
               net_cash=-50, net_cash_ccy="USD", growth=100, path=tmp_i)
t_i = next(t for t in WA.load_store(tmp_i)["targets"] if t["id"] == "anthropic")
ck(t_i["arr_latest"] == 811 and t_i["arr_latest_asof"] == "2026-11-01", "I 目标前瞻ARR+时点落盘")
ck(t_i["net_cash"] == -50 and t_i["growth"] == 100, "I 目标净现金(负)/增速落盘")
WA.save_binding("00100", "anthropic", arr=8, arr_ccy="USD", arr_latest=20,
                arr_latest_ccy="USD", arr_latest_asof="2026-11",
                net_cash=25, net_cash_ccy="USD", growth=283, path=tmp_i)
b_i = next(b for b in WA.load_store(tmp_i)["bindings"] if b["code"] == "00100")
ck(b_i["arr_latest"] == 20 and b_i["net_cash"] == 25 and b_i["growth"] == 283,
   "I 绑定前瞻ARR/净现金/增速落盘")
for bad, label in [(dict(name="x", arr_latest=-1), "I 负前瞻ARR拒绝"),
                   (dict(name="x", net_cash=0, growth=-100), "I 增速=-100拒绝")]:
    try:
        WA.save_target(path=tmp_i, **bad)
        ck(False, label)
    except ValueError:
        ck(True, label)

# 静态接线
for needle, label in [("p_arr_eff", "前端读取前瞻P/ARR"),
                      ("vw.ev_arr", "前端读取EV"),
                      ("growth_adj", "前端读取增速调整"),
                      ("anc-views-cv", "口径提示 CSS/结构"),
                      ("arr_latest: vals.arr_latest", "绑定 POST 带前瞻ARR"),
                      ("net_cash: vals.net_cash", "绑定 POST 带净现金"),
                      ("growth: vals.growth", "绑定 POST 带增速")]:
    ck(needle in html_src2, f"I index.html: {label}")
app_i = Path("app.py").read_text(encoding="utf-8-sig")
for needle, label in [("arr_latest: float | None", "app 模型带前瞻ARR"),
                      ("net_cash: float | None", "app 模型带净现金"),
                      ("growth: float | None", "app 模型带增速"),
                      ("arr_latest=body.arr_latest", "app target 传参"),
                      ("growth=body.growth", "app binding 传参")]:
    ck(needle in app_i, f"I app.py: {label}")

# ---------- J. 增速调整作为主口径（2026-11-24） ----------
print("J. 增速调整主口径")
ck("p_arr_gadj" in WA.PRIMARY_CHOICES, "J PRIMARY_CHOICES 含增速调整")
ck(WA.PRIMARY_CHOICES == ("p_arr", "p_pe", "p_arr_gadj"), "J 主口径三项有序")
# 用 I 的端到端 fixture：选增速调整 → 结论行切到 v_growth
STORE_J = json.loads(json.dumps(STORE_I))
STORE_J["bindings"][0]["primary"] = "p_arr_gadj"
r_j = WA.build_comparison(DEPS_I, STORE_J)["00100"]
ck(r_j["primary"] == "p_arr_gadj", "J 主口径字段=p_arr_gadj")
ck(r_j["primary_effective"] == "p_arr_gadj", "J 有效主口径=p_arr_gadj（未被回落）")
ck(r_j["metrics"].get("p_arr_gadj") is not None, "J metrics 注入增速调整行供前端结论取用")
ck(r_j["metrics"]["p_arr_gadj"]["chg_pct"] == r_j["views"]["growth_adj"]["chg_pct"],
   "J 结论行增速调整 = 修正视角增速调整（同源）")
ck(approx(r_j["metrics"]["p_arr_gadj"]["implied_price"],
          r_j["views"]["growth_adj"]["implied_price"], 1e-6), "J 结论行合理价同源")
# 缺增速 → 自动回落到可用基础口径，subject 仍记用户所选
STORE_J2 = json.loads(json.dumps(STORE_J))
STORE_J2["bindings"][0]["growth"] = None
r_j2 = WA.build_comparison(DEPS_I, STORE_J2)["00100"]
ck(r_j2["primary"] == "p_arr_gadj" and r_j2["primary_effective"] == "p_arr",
   "J 增速调整缺数 → 有效口径回落 p_arr，保留用户所选")
ck(r_j2["metrics"]["p_arr_gadj"]["reason"] == "本票未录增速", "J 回落原因如实标注")
# 老绑定不带新字段 → 默认 p_arr，新老兼容
r_j3 = WA.build_comparison(DEPS_I, STORE_I2)["00100"]
ck(r_j3["primary_effective"] == "p_arr", "J 老绑定默认 p_arr")
# CRUD 接受新主口径 + 拒绝非法值
tmp_j = str(Path(tmp.name).parent / "wa_primary_test.json")
WA.save_target(tid="anthropic", name="Anthropic", path=tmp_j)
WA.save_binding("00100", "anthropic", primary="p_arr_gadj", path=tmp_j)
ck(WA.load_store(tmp_j)["bindings"][0]["primary"] == "p_arr_gadj", "J CRUD 保存增速调整主口径")
try:
    WA.save_binding("00100", "anthropic", primary="bogus", path=tmp_j)
    ck(False, "J 非法主口径被拒")
except ValueError:
    ck(True, "J 非法主口径被拒")
# 静态接线
html_j = Path("static/index.html").read_text(encoding="utf-8")
for needle, label in [("p_arr_gadj' ? 'P/ARR·增速调整'", "前端下拉映射增速调整"),
                      ("'P/ARR·增速调整'", "前端下拉选项"),
                      ("vals.primary === 'P/ARR·增速调整' ? 'p_arr_gadj'", "前端 POST 映射"),
                      ("effRow.metric === 'p_arr_gadj'", "结论行带出增速对比")]:
    ck(needle in html_j, f"J index.html: {label}")
app_j = Path("app.py").read_text(encoding="utf-8-sig")
ck("max_length=12, description=\"p_arr / p_pe / p_arr_gadj" in app_j,
   "J app primary 字段放宽到 12 位并写明增速调整")

print(f"\n===== watch_anchor_test: {N - len(FAILS)}/{N} =====")
if FAILS:
    print("FAILED:")
    for f in FAILS:
        print(" -", f)
    sys.exit(1)
print("ALL PASS")
