# -*- coding: utf-8 -*-
"""t_early 离线测试：纯 stub，不联网不碰库不 import app。

跑法：python t_early_test.py
"""
from __future__ import annotations

import ast
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import t_early as TE  # noqa: E402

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


DATES = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10",
         "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"]   # 含周末缺口


def bars(closes, dates=None):
    """造日K：[{date, close}, ...]（dates 递增）。"""
    ds = dates or DATES
    return [{"date": ds[i], "close": c} for i, c in enumerate(closes)]


def ctx(**kw):
    d = {
        "code": "02513", "name": "智谱", "held": 300, "price": 437.8,
        "cost": 455.2, "pnl_pct": -3.82, "trend": "down",
        "bars": bars([470, 465, 460, 455, 450, 445, 440, 437.8]),
        "intraday": None, "sellable": 300, "today": "2026-12-16",
        "open_order": None, "today_count": 0, "movable": 150, "lot": 100,
        "cost_pct": 0.85, "safety_mult": 4.0,
        "conf": {"enabled": True},
        "stab": (True, "止跌：未创新低且重心上移"),
        "round_lot": lambda code, n: (int(n) // 100) * 100,
    }
    d.update(kw)
    return d


# ---------- 1. 配置合并 ----------
ck(TE.EARLY_DEFAULTS["enabled"] is False, "C1 默认关闭（不默认改交易口径）")
ck(TE.conf_of(None)["enabled"] is False, "C2 conf_of(None) 用默认值")
ck(TE.conf_of({"early": {"enabled": True}})["enabled"] is True, "C3 认完整 T 配置形态")
ck(TE.conf_of({"enabled": True, "deadline_days": 5})["deadline_days"] == 5,
   "C4 认已合并子段形态")

# ---------- 2. 接回门槛必须 >= 成本 x 安全倍数 ----------
ck(abs(TE.refill_threshold(0.85, {"enabled": True}, 4.0) - 3.4) < 1e-6,
   "G1 门槛=成本x安全倍数(0.85x4=3.4)")
ck(abs(TE.refill_threshold(0.85, {"enabled": True}, 1.0) - 1.2) < 1e-6,
   "G2 低于 min_refill_pct 时取下限")
ck(abs(TE.refill_threshold(0.85, {"enabled": True, "refill_pct": 5.0}, 4.0) - 5.0) < 1e-6,
   "G3 显式 refill_pct 更大时取它")
ck(TE.refill_threshold(0.85, {"enabled": True}, 0.5) >= 0.85,
   "G4 安全倍数<1 时门槛不低于成本本身")

# ---------- 3. 趋势仍在恶化（创近 N 日新低） ----------
ck(TE.fresh_low(bars([10, 9, 8]), 5)[0] is True, "F1 创新低 -> True")
ck(TE.fresh_low(bars([10, 9, 12]), 5)[0] is False, "F2 未创新低 -> False")
ck(TE.fresh_low(bars([10]), 5)[0] is False, "F3 数据不足 -> False（宁可不做）")

# ---------- 4. 时间止损日 ----------
b = [{"date": d, "close": 10} for d in
     ("2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
      "2026-12-21", "2026-12-22")]
ck(TE.deadline_from_bars(b, "2026-12-16", 3) == "2026-12-21",
   "D1 取 today 之后第 3 个交易日（跳过周末）")
ck(TE.deadline_from_bars([], "2026-12-16", 3) == "2026-12-19",
   "D2 日历不足 -> 自然日兜底（更早到期，偏保守）")
ck(TE.deadline_from_bars(b, "2026-12-18", 1) == "2026-12-21",
   "D3 周五往后数 1 个交易日 = 下周一")

# ---------- 5. 从日志还原未结清单子 ----------
order = {"sell_price": 437.8, "refill_price": 424.15, "refill_pct": 3.1,
         "shares": 100, "deadline": "2026-12-22"}
row_sell = {"action": "t_early_sell", "detail": {"early": order}}
row_buy = {"action": "t_early_buy", "detail": {"early": order}}
row_exp = {"action": "t_early_expire", "detail": {"early": order}}
row_fly = {"action": "t_early_fly", "detail": {"early": order}}
ck((TE.open_order_from_rows([row_sell]) or {}).get("shares") == 100,
   "O1 最新是卖出 -> 单子未结清")
ck(TE.open_order_from_rows([row_buy, row_sell]) is None,
   "O2 最新是接回 -> 已结清")
ck(TE.open_order_from_rows([row_exp, row_sell]) is None,
   "O3 最新是到期 -> 已结清")
ck((TE.open_order_from_rows([row_fly, row_sell]) or {}).get("shares") == 100,
   "O4 卖飞不算结清（单子还在等人接回）")
ck(TE.open_order_from_rows([]) is None, "O5 无日志 -> 无单")

# ---------- 6. 未启用 / 前置条件 ----------
ck(TE.early_state(ctx(conf={"enabled": False}))["action"] == "none",
   "S1 未启用 -> 不做")
ck(TE.early_state(ctx(trend="up"))["action"] == "none",
   "S2 趋势非空头 -> 不做")
ck(TE.early_state(ctx(trend="flat"))["action"] == "none",
   "S3 趋势无方向 -> 不做")
ck(TE.early_state(ctx(bars=bars([10, 9, 12])))["action"] == "none",
   "S4 已止跌(未创新低) -> 不提前抛")
ck(TE.early_state(ctx(pnl_pct=-40.0))["action"] == "none",
   "S5 深亏超阈值 -> 只提示不催卖")
ck(TE.early_state(ctx(movable=50, lot=100))["action"] == "none",
   "S6 机动仓不足一手 -> 不做")
ck(TE.early_state(ctx(sellable=50))["action"] == "none",
   "S7 今日可卖不足一手(T+1) -> 不做")
ck(TE.early_state(ctx(today_count=1))["action"] == "none",
   "S8 今日次数达上限 -> 不做")
ck(TE.early_state(ctx(cost_pct=0.0))["action"] == "none",
   "S9 成本拿不到 -> 不做（不猜费率）")

# ---------- 7. 正常触发提前抛 ----------
r = TE.early_state(ctx())
ck(r["action"] == "t_early_sell", "A1 触发提前抛")
ck(r["shares"] == 100, "A2 股数=机动仓向下取整")
ck(abs(r["refill_pct"] - 3.4) < 1e-6, "A3 接回幅度=成本x安全倍数")
ck(abs(r["refill_price"] - 437.8 * (1 - 3.4 / 100.0)) < 1e-6,
   "A4 接回价=卖出价x(1-幅度)")
ck(r["deadline"] == "2026-12-21", "A5 时间止损日=之后第3个交易日")
ck(r["order"]["sell_price"] == 437.8 and r["order"]["shares"] == 100,
   "A6 单子字段齐全（卖出价/股数/接回价/期限）")
ck("接回" in r["why"] and "止跌" in r["why"], "A7 文案写明接回价与止跌条件")
ck(r["invalidate"] != "", "A8 带失效条件（趋势作废怎么办）")

# ---------- 8. 已有单子时不新开 ----------
o = dict(order)
o["sell_price"] = 437.8
o["refill_price"] = 424.15
o["deadline"] = "2026-12-21"
r2 = TE.early_state(ctx(open_order=o, price=430.0))
ck(r2["action"] == "none", "B1 有未结清单 -> 不新开（避免每15分钟重复发）")
ck("提前抛单在等" in r2["why"], "B2 等待态说明差多少/期限")

# ---------- 9. 接回 / 不接 / 到期 / 卖飞 ----------
r3 = TE.early_state(ctx(open_order=o, price=420.0, stab=(True, "止跌：重心上移")))
ck(r3["action"] == "t_early_buy", "C1a 到接回位+止跌 -> 接回")
ck(r3["shares"] == 100, "C1b 接回股数=原卖出股数")
r4 = TE.early_state(ctx(open_order=o, price=420.0, stab=(False, "仍在创新低")))
ck(r4["action"] == "none", "C1c 到接回位但未止跌 -> 不接")
ck("未确认止跌" in r4["why"], "C1d 文案写明为什么不接")
ck(r4.get("pending") is True, "C1d2 到接回位但未止跌 -> 标 pending（单子还在，要让人看见）")
r5 = TE.early_state(ctx(open_order=o, price=430.0, today="2026-12-23"))
ck(r5["action"] == "t_early_expire", "C1e 超期 -> 到期认账")
ck("追回" in r5["why"] and "认作减仓" in r5["why"], "C1f 到期给两条路（追回/认账）")
r6 = TE.early_state(ctx(open_order=o, price=455.0))
ck(r6["action"] == "t_early_fly", "C1g 涨过卖出价3% -> 卖飞提醒")
r7 = TE.early_state(ctx(open_order=o, price=430.0, stab=(False, "仍在创新低")))
ck(r7["action"] == "none", "C1h 未到价未止跌 -> 继续等")
ck(r7.get("pending") is True, "C1h2 等待态标 pending（抑制趋势减仓的重复卖出建议）")
ck(r3.get("pending") is None, "C1h3 接回后不再标 pending（单子已结清）")

# ---------- 10. 静态断言 ----------
here = os.path.dirname(os.path.abspath(__file__))
tt_src = open(os.path.join(here, "t_trading.py"), encoding="utf-8").read()
app_src = open(os.path.join(here, "app.py"), encoding="utf-8").read()
schema_src = open(os.path.join(here, "config_schema.py"), encoding="utf-8").read()
te_tree = ast.parse(open(os.path.join(here, "t_early.py"), encoding="utf-8").read())
imported = set()
for node in ast.walk(te_tree):
    if isinstance(node, ast.Import):
        for n in node.names:
            imported.add(n.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom):
        if node.module:
            imported.add(node.module.split(".")[0])
ck("t_trading" not in imported and "app" not in imported,
   "I1 t_early 不 import t_trading/app（防循环 import）")
ck("t_early" in tt_src, "I2 t_trading 已接 t_early")
ck("EARLY_ACTIONS = TE.EARLY_ACTIONS" in tt_src
   and "+ EARLY_ACTIONS" in tt_src,
   "I3 EARLY_ACTIONS 已进 ACT_ACTIONS")
ck("T_ACTIONS = (\"t_sell\", \"t_buy\")" in tt_src,
   "I4 EARLY 绝不进 T_ACTIONS（模拟盘不会下单）")
ck("t_early_sell" in app_src, "I5 app 推送分支认识新动作")
ck('"early"' in schema_src or "early" in schema_src, "I6 配置段已加 early")
ck("early" in open(os.path.join(here, "config.example.yaml"), encoding="utf-8").read(),
   "I7 config.example.yaml 有 early 段")

print()
print("共 %d 项断言，失败 %d" % (_PASS, len(_FAIL)))
if _FAIL:
    print("失败项：")
    for x in _FAIL:
        print("  -", x)
    sys.exit(1)
