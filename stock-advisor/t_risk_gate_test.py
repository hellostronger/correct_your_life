# -*- coding: utf-8 -*-
"""实盘风控闸门接线单测（2026-12-15）。零依赖，不起服务。

跑法（在 stock-advisor 目录下）：
    python t_risk_gate_test.py

为什么必须有这个
----------------
2026-12-15 的事故本质是**半补丁**：app.py 调 t_trading.advisory(..., risk=...,
risk_ctx=...)，而 t_trading.py 是旧版、没这两个参数 -> 每轮 TypeError ->
做T引擎整个上午静默死亡（异常只 print 到 stdout，不推送、不落库）。

所以这个测试锁三件事：
  1) 闸门本身的判定口径（R1/R2/R3/R6）与 risk_rules 一致；
  2) t_trading 侧真的接上了（advisory 接受 risk/risk_ctx，且闸门在**最终动作**
     之后才判 —— 否则趋势减仓/异常拉升减持会把闸门绕过去）；
  3) app.py 的调用点真的是**函数调用**（不是注释里的两行字），且参数齐全。

第 5 段直接跑 selfcheck 的跨模块签名扫描，扫的是**仓库里真实的 app.py +
t_trading.py** —— 这就是「半补丁照妖镜」本身。

⚠️ 本文件刻意**不用 % 格式化**（标签里到处是百分号，格式化会炸），
一律用字符串拼接。
"""
import ast
import inspect
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:                                  # noqa: BLE001
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import risk_rules as RR                            # noqa: E402
import t_trading as TT                             # noqa: E402
import selfcheck as SC                             # noqa: E402

N = 0
FAILS = []


def ok(cond, label):
    global N
    N += 1
    if not cond:
        FAILS.append(label)
        print("  FAIL #" + str(N) + ": " + label)


def rules_of(hits):
    return ",".join(str(h.get("rule")) for h in (hits or []))


def base_item(**kw):
    it = {"code": "600839", "name": "四川长虹", "action": "hold",
          "shares_suggest": 0, "why": "原判断理由", "shares": 1000,
          "cost": 10.0, "price": 11.0, "action_label": "不做",
          "ticket": {"status": "ready", "sell": {"shares": 500},
                     "buy_back": {"shares": 500}, "net": 123.4}}
    it.update(kw)
    return it


# =============================================================================
# 1) risk_rules 本身的判定口径
# =============================================================================
print("=== 1) risk_rules 判定口径 ===")
ok(RR.RISK_DEFAULTS.get("enabled") is True,
   "风控默认开启（用户 2026-12-15 明确要求）")

hits = RR.apply_gates(base_item(action="t_sell", shares_suggest=500),
                      quote={"change_pct": -6.0}, conf={})
ok(len(hits) == 1 and hits[0]["rule"] == "R3",
   "R3 暴跌日（当日 -6，线 -5）拦住卖出建议（实际 " + rules_of(hits) + "）")

hits = RR.apply_gates(base_item(action="t_sell", shares_suggest=500),
                      quote={"change_pct": -1.0}, conf={})
ok(hits == [], "非暴跌日不拦卖出")

hits = RR.apply_gates(base_item(action="t_buy", pnl_pct=-20.0),
                      quote={"change_pct": 1.0}, conf={})
ok(len(hits) == 1 and hits[0]["rule"] == "R2",
   "R2 浮亏 -20 禁加仓（实际 " + rules_of(hits) + "）")

hits = RR.apply_gates(base_item(action="t_buy", pnl_pct=-5.0),
                      quote={"change_pct": 1.0}, weight_pct=20.0, conf={})
ok(len(hits) == 1 and hits[0]["rule"] == "R1",
   "R1 单票占比 20 大于等于上限 15 禁加仓（实际 " + rules_of(hits) + "）")

hits = RR.apply_gates(base_item(action="t_fly", pnl_pct=-30.0),
                      quote={"change_pct": 1.0}, weight_pct=30.0, conf={})
ok(len(hits) == 1 and hits[0]["rule"] == "R1",
   "R1 也管追回（t_fly），但不受 R2 浮亏线约束（实际 " + rules_of(hits) + "）")

it = base_item(action="hard_stop", shares_suggest=900)
hits = RR.apply_gates(it, quote={"change_pct": 1.0}, held=1000, conf={})
ok(len(hits) == 1 and hits[0]["rule"] == "R6"
   and it.get("shares_suggest") == 800,
   "R6 减仓不清仓：持 1000 股减 900 股 -> 夹到 800（实际 "
   + rules_of(hits) + " / " + str(it.get("shares_suggest")) + "）")

hits = RR.apply_gates(base_item(action="t_sell"), quote={"change_pct": -9.0},
                      conf={"enabled": False})
ok(hits == [], "总开关 enabled=false -> 一条都不拦")

# =============================================================================
# 2) t_trading 侧的闸门接线
# =============================================================================
print("=== 2) t_trading 接线 ===")
ok(hasattr(TT, "_apply_risk_gates") and hasattr(TT, "_risk_weight_map")
   and hasattr(TT, "_sync_ticket_after_risk"),
   "t_trading 里有三个风控辅助函数")

params = inspect.signature(TT.advisory).parameters
ok("risk" in params and "risk_ctx" in params,
   "advisory 接受 risk / risk_ctx（半补丁的根就是这里缺参数）")

w, total = TT._risk_weight_map(
    {"600839": {"price": 10.0}, "02513": {"price": 100.0}},
    {"600839": {"shares": 1000}, "02513": {"shares": 100}},
    {"fx_hkd": 0.9})
ok(abs(w.get("600839", 0) - (10000.0 / 19000.0 * 100)) < 0.01,
   "A 股按原价进分母（实际 " + str(w.get("600839")) + "）")
ok(abs(w.get("02513", 0) - (9000.0 / 19000.0 * 100)) < 0.01,
   "港股按 fx 折人民币进分母（实际 " + str(w.get("02513")) + "）")
ok(abs(total - 19000.0) < 0.01,
   "分母 = 持仓市值合计（不含现金），实际 " + str(total))

w2, t2 = TT._risk_weight_map(
    {"600839": {"price": 10.0}, "02513": {"price": 100.0}},
    {"600839": {"shares": 1000}, "02513": {"shares": 100}},
    {})
ok(w2 == {} and t2 == 0.0,
   "汇率拿不到 -> 整个集中度口径不判（宁可 R1 失效也不给错占比）")

it = base_item(action="t_sell", shares_suggest=500)
hits = TT._apply_risk_gates(it, {"600839": {"price": 11.0, "change_pct": -6.0}},
                             {"600839": {"shares": 1000, "cost": 10.0}}, {}, {})
ok(len(hits) == 1 and it.get("action") == "hold"
   and int(it.get("shares_suggest") or 0) == 0,
   "闸门命中 -> action=hold、股数清零")
ok(it.get("action_label") == "不做（风控拦截）", "action_label 改成「不做（风控拦截）」")
ok("风控拦截" in (it.get("why") or ""), "why 里写明是风控拦的（绝不静默拦）")
ok(bool(it.get("risk_hits")), "命中条目落在 item['risk_hits']（落库可查）")
tk = it.get("ticket") or {}
ok(tk.get("status") == "blocked" and tk.get("sell") is None
   and tk.get("buy_back") is None,
   "执行单同步改成 blocked 并清掉买卖腿（不能还显示一张可卖的单）")

it = base_item(action="t_sell", shares_suggest=500)
hits = TT._apply_risk_gates(it, {"600839": {"price": 11.0, "change_pct": -6.0}},
                             {"600839": {"shares": 1000, "cost": 10.0}}, None, {})
ok(hits == [] and it.get("action") == "t_sell",
   "risk=None -> 完全跳过（回测/单测的老行为不变）")

it = base_item(action="t_sell", shares_suggest=500)
hits = TT._apply_risk_gates(it, {"600839": {"price": 11.0, "change_pct": -6.0}},
                             {"600839": {"shares": 1000, "cost": 10.0}},
                             {"enabled": False}, {})
ok(hits == [] and it.get("action") == "t_sell",
   "risk={'enabled': False} -> 一条都不拦")

it = base_item(action="hard_stop", shares_suggest=900)
hits = TT._apply_risk_gates(it, {"600839": {"price": 11.0, "change_pct": 1.0}},
                             {"600839": {"shares": 1000, "cost": 10.0}}, {}, {})
ok(bool(hits) and hits[0].get("effect") == "clamp_shares"
   and int(it.get("shares_suggest") or 0) == 800,
   "R6 夹股数在 t_trading 侧也生效（实际 " + rules_of(hits) + " / "
   + str(it.get("shares_suggest")) + "）")
tk = it.get("ticket") or {}
ok(int((tk.get("sell") or {}).get("shares") or 0) == 800,
   "R6 夹完股数，执行单里的股数跟着改（实际 "
   + str((tk.get("sell") or {}).get("shares")) + "）")

# =============================================================================
# 3) 接线顺序：闸门必须在**最终动作**之后判
# =============================================================================
print("=== 3) 接线顺序 ===")
tpath = os.path.join(HERE, "t_trading.py")
with open(tpath, encoding="utf-8") as f:
    tsrc = f.read()
tree = ast.parse(tsrc)
adv = None
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == "advisory":
        adv = node
        break
ok(adv is not None, "找得到 advisory 函数")


def _call_lines(fnnode, fname):
    out = []
    for node in ast.walk(fnnode):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id == fname:
                out.append(node.lineno)
            elif isinstance(f, ast.Attribute) and f.attr == fname:
                out.append(node.lineno)
    return sorted(out)


if adv is not None:
    dec = _call_lines(adv, "decide")
    judge = _call_lines(adv, "_risk_gates_judge")
    gate = _call_lines(adv, "_apply_risk_gates")
    app = _call_lines(adv, "append")
    # 两段式（2026-12-20 合并）：judge 只判定 → 整轮 agent 仲裁 → apply 只落
    # 被维持的命中。**判定**必须在 decide 之后、items.append 之前（要看到
    # 最终动作）；**执行**必然在循环之后（仲裁是按轮调一次 LLM）。
    ok(len(judge) == 1, "advisory 里恰好调一次判定（实际 " + str(len(judge)) + " 次）")
    ok(len(gate) == 1, "advisory 里恰好调一次执行（实际 " + str(len(gate)) + " 次）")
    ok(bool(dec) and bool(judge) and judge[0] > dec[-1],
       "闸门判定在 decide 之后（decide " + str(dec) + " / judge " + str(judge) + "）")
    ok(bool(app) and bool(judge) and judge[0] < app[-1],
       "闸门在 items.append 之前判（judge " + str(judge) + " / append " + str(app) + "）")
    ok(bool(app) and bool(gate) and gate[0] > app[-1],
       "闸门执行在整轮结束后的仲裁块里（只落被维持的命中）")

# =============================================================================
# 4) app.py 的调用点：必须是真调用、参数齐全
# =============================================================================
print("=== 4) app.py 调用点 ===")
apath = os.path.join(HERE, "app.py")
with open(apath, encoding="utf-8") as f:
    asrc = f.read()
atree = ast.parse(asrc)
calls = []
for node in ast.walk(atree):
    if isinstance(node, ast.Call):
        fn = node.func
        if (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name)
                and fn.value.id == "t_trading" and fn.attr == "advisory"):
            calls.append(node)
ok(len(calls) == 2,
   "app.py 里恰好 2 处 t_trading.advisory 真调用（实际 " + str(len(calls)) + "）")
for i, c in enumerate(calls):
    kws = sorted({k.arg for k in c.keywords if k.arg})
    ok("risk" in kws and "risk_ctx" in kws,
       "第 " + str(i + 1) + " 处调用带 risk= 与 risk_ctx=（实际 " + str(kws) + "）")

# =============================================================================
# 5) 半补丁照妖镜：拿仓库真实的 app.py + t_trading.py 跑签名扫描
# =============================================================================
print("=== 5) 跨模块签名扫描（真实仓库文件） ===")
res = SC.run_all({"app_path": apath})
item = {}
for r in res.get("results") or []:
    if r.get("name") == "cross_module_contracts":
        item = r
ok(item.get("status") == "ok",
   "仓库里 app.py 与 t_trading.py 签名一致（" + str(item.get("status"))
   + "：" + str(item.get("detail"))[:160] + "）")

print("")
print("t_risk_gate_test: " + str(N - len(FAILS)) + "/" + str(N) + " 全过")
if FAILS:
    print("FAILED:")
    for f in FAILS:
        print("  - " + f)
    sys.exit(1)
print("ALL PASS")
