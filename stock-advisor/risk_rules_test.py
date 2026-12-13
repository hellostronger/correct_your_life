"""实盘风控硬规则 risk_rules.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：配置合并、主题归类、R1/R2 加仓闸门、R3 暴跌日闸门、R4 亏损超期、
R5 月笔数、R6 减仓不清仓、组合体检，以及 app.py / t_trading.py / config.yaml
的**源码级接线断言**（防止改了配置却忘了接线）。
跑法：cd stock-advisor && python risk_rules_test.py
"""
import re
import sys
from pathlib import Path

import risk_rules as RR

N = 0
FAILS = []

ROOT = Path(__file__).resolve().parent


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


# ---------------- 配置与主题 ----------------


def test_conf():
    c = RR._conf(None)
    ck(c["max_position_pct"] == 15.0, "默认单票上限 15%")
    ck(c["no_add_dd_pct"] == 15.0, "默认浮亏禁加仓线 15%")
    ck(c["crash_day_pct"] == -5.0, "默认暴跌日阈值 -5%")
    ck(c["stale_review_days"] == 30, "默认亏损单复核期限 30 天")
    ck(c["max_trades_per_month"] == 8, "默认月交易笔数上限 8")
    ck(c["min_keep_pct"] == 20, "默认减仓保留 20%")
    c2 = RR._conf({"max_position_pct": 25, "themes": {"semis": "600584,002049"}})
    ck(c2["max_position_pct"] == 25, "覆盖单票上限")
    ck(RR.theme_of("600584", c2) == "semis", "自定义主题生效")
    ck(RR.theme_of("02513", c2) == "ai", "themes 深合并：自定义不冲掉默认主题")
    ck(RR.theme_of("999999", c2) == "", "不在任何主题 -> 空串")


def test_codes():
    ck(RR._codes("a, b ,,c") == ["a", "b", "c"], "逗号串清洗")
    ck(RR._codes(["a", " b"]) == ["a", "b"], "列表清洗")
    ck(RR._codes(None) == [], "None -> 空")
    ck(RR._codes("") == [], "空串 -> 空")


# ---------------- R1 / R2 加仓闸门 ----------------


def test_gate_add():
    g = RR.gate_add("02513", "智谱", -48.0, 5.0, {})
    ck(not g["allowed"] and g["rule"] == "R2", "浮亏 48% >= 15% -> R2 禁加仓")
    ck("浮亏禁加仓" in g["why"], "R2 文案说清原因")
    g2 = RR.gate_add("600737", "中粮糖业", -3.0, 25.3, {})
    ck(not g2["allowed"] and g2["rule"] == "R1", "单票占比 25.3% >= 15% -> R1 禁加仓")
    g3 = RR.gate_add("600839", "四川长虹", -3.0, 13.4, {})
    ck(g3["allowed"], "浮亏小 + 未超限 -> 允许加仓")
    g4 = RR.gate_add("600839", "四川长虹", -14.9, 13.4, {})
    ck(g4["allowed"], "浮亏 14.9% < 15% 线 -> 仍允许（边界不误伤）")
    g5 = RR.gate_add("600839", "四川长虹", -15.0, 13.4, {})
    ck(not g5["allowed"], "浮亏恰好 15% -> 拦（边界含等号）")
    g6 = RR.gate_add("600839", "四川长虹", None, 13.4, {})
    ck(g6["allowed"], "浮亏未知(None) -> 不拦（缺数据不臆造判断）")
    g7 = RR.gate_add("600839", "四川长虹", -48.0, 5.0, {"enabled": False})
    ck(g7["allowed"], "enabled=false -> 全放行")
    g8 = RR.gate_add("x", "x", -48.0, 5.0, {"no_add_dd_pct": 60})
    ck(g8["allowed"], "阈值可配：60% 时 48% 不拦")
    g9 = RR.gate_add("x", "x", -3.0, 99.0, {})
    ck(not g9["allowed"] and g9["rule"] == "R1", "权重 99% 超限 -> R1（与浮亏无关也拦）")
    g10 = RR.gate_add("x", "x", -48.0, 99.0, {})
    ck(not g10["allowed"] and g10["rule"] == "R2", "浮亏与超限同时命中 -> 先报 R2（浮亏更致命）")


# ---------------- R3 暴跌日闸门 ----------------


def test_gate_sell():
    g = RR.gate_sell({"change_pct": -7.2}, {})
    ck(not g["allowed"] and g["rule"] == "R3", "单日 -7.2% <= -5% -> R3 禁卖")
    g2 = RR.gate_sell({"change_pct": -4.9}, {})
    ck(g2["allowed"], "-4.9% 未到线 -> 允许卖")
    g3 = RR.gate_sell({"price": 95.0, "prev_close": 100.0}, {})
    ck(not g3["allowed"], "无 change_pct 时用 price/prev_close 兜底判定")
    g4 = RR.gate_sell({}, {})
    ck(g4["allowed"], "拿不到涨跌 -> 不拦（缺数据不臆造）")
    g5 = RR.gate_sell({"change_pct": -7.2}, {"enabled": False})
    ck(g5["allowed"], "enabled=false -> 放行")
    g6 = RR.gate_sell({"change_pct": -7.2}, {"crash_day_pct": -10})
    ck(g6["allowed"], "阈值可配：-10% 时 -7.2% 不拦")


# ---------------- R4 / R5 ----------------


def test_hold_days_and_stale():
    ck(RR.hold_days("2026-11-01", "2026-12-01") == 30, "持有自然日计算")
    ck(RR.hold_days("2026-11-01T09:30:00", "2026-12-01") == 30, "datetime 也能取")
    ck(RR.hold_days("", "2026-12-01") is None, "空日期 -> None")
    ck(RR.hold_days("坏日期", "2026-12-01") is None, "坏日期 -> None（不抛）")
    rows = [{"code": "A", "name": "a", "net_shares": 100, "pnl_pct": -30.0,
             "market_value_cny": 1000.0, "first_date": "2026-09-01"},
            {"code": "B", "name": "b", "net_shares": 100, "pnl_pct": -5.0,
             "market_value_cny": 1000.0, "first_date": "2026-09-01"},
            {"code": "C", "name": "c", "net_shares": 100, "pnl_pct": -30.0,
             "market_value_cny": 1000.0, "first_date": "2026-12-01"},
            {"code": "D", "name": "d", "net_shares": 0, "pnl_pct": -90.0,
             "market_value_cny": 0.0, "first_date": "2026-01-01"}]
    out = RR.stale_losses(rows, {"stale_review_days": 30}, "2026-12-13")
    ck([x["code"] for x in out] == ["A", "B"],
       "只挑「浮亏 + 超期 + 有持仓」的：A、B 命中；C 不超期、D 无仓")
    ck(out[0]["hold_days"] == 103, "A 持有 103 自然日")


def test_month_trade_count():
    tr = [{"trade_date": "2026-12-01 10:00:00"}, {"trade_date": "2026-12-05 10:00:00"},
          {"trade_date": "2026-11-30 10:00:00"}]
    ck(RR.month_trade_count(tr, "2026-12") == 2, "当月笔数只数当月")
    ck(RR.month_trade_count(tr, "2026-11") == 1, "上个月笔数")
    ck(RR.month_trade_count(None, "2026-12") == 0, "None -> 0")
    ck(RR.month_trade_count([{"date": "2026-12-02"}], "2026-12") == 1, "date 字段也认")


# ---------------- 集中度体检 ----------------


def _rows():
    return [{"code": "600737", "name": "中粮糖业", "net_shares": 11500,
             "market_value_cny": 144440.0, "pnl_pct": 0.8, "pnl_cny": 1000.0,
             "first_date": "2026-10-01"},
            {"code": "00136", "name": "中国儒意", "net_shares": 132000,
             "market_value_cny": 132879.0, "pnl_pct": -4.1, "pnl_cny": -5000.0,
             "first_date": "2026-11-01"},
            {"code": "600839", "name": "四川长虹", "net_shares": 9700,
             "market_value_cny": 76436.0, "pnl_pct": -9.7, "pnl_cny": -8000.0,
             "first_date": "2026-11-20"},
            {"code": "000001", "name": "平安银行", "net_shares": 1000,
             "market_value_cny": 10000.0, "pnl_pct": 1.0, "pnl_cny": 100.0,
             "first_date": "2026-12-01"}]


def test_position_audit():
    pa = RR.position_audit(_rows(), 570061.0, {})
    ck(pa["positions"] == 4, "只算有持仓的 4 只")
    ck(abs(pa["top1_pct"] - 25.32) < 0.05, "第一大占比约 25.3%")
    ck(abs(pa["top5_pct"] - 63.6) < 0.6, "前五大占比约 63.6%")
    ck([b["code"] for b in pa["breaches"]] == ["600737", "00136"], "超限票：600737 / 00136")
    ck(pa["rows"][0]["code"] == "600737", "按市值倒序")
    te = RR.theme_exposure(_rows(), 570061.0, {})
    ck("ai" in te, "AI 主题被识别出来")
    ck(abs(te["ai"]["pct"] - 23.31) < 0.1,
       "AI 主题占比约 23.31%（只有 00136 在名单里，600737 是中粮糖业不在 AI 名单）")
    ck(te["ai"]["over"] is False, "23.31% < 30% 上限 -> 未超")
    te2 = RR.theme_exposure(_rows(), 400000.0, {})
    ck(te2["ai"]["over"], "总资产变小 -> 主题占比升高 -> 超限")


# ---------------- apply_gates ----------------


def test_apply_gates_r3():
    it = {"action": "trend_reduce", "why": "趋势走坏", "shares_suggest": 300,
          "price": 10.0, "code": "600478"}
    hits = RR.apply_gates(it, quote={"change_pct": -7.0}, avg_cost=12.0,
                          held=1000, weight_pct=3.0, sellable=1000, conf={})
    ck([h["rule"] for h in hits] == ["R3"], "暴跌日命中 R3")
    ck(hits[0]["block"] is True, "R3 是拦截（block=True）")
    ck(it["action"] == "hold" and it["shares_suggest"] == 0, "动作降级 hold、股数清零")
    ck("风控拦截" in it["why"], "why 追加拦截原因（不静默拦掉）")
    ck(it["action_label"] == "不做（风控拦截）", "动作标签说明被拦")


def test_apply_gates_r2():
    it = {"action": "t_buy", "why": "接回", "shares_suggest": 100,
          "price": 10.0, "pnl_pct": -48.0, "code": "02513"}
    hits = RR.apply_gates(it, quote={"change_pct": -1.0}, avg_cost=19.2,
                          held=500, weight_pct=5.0, sellable=500, conf={})
    ck([h["rule"] for h in hits] == ["R2"], "浮亏 48% 的接回被 R2 拦")
    ck(it["action"] == "hold", "接回被拦 -> hold")


def test_apply_gates_r1():
    it = {"action": "t_buy", "why": "接回", "shares_suggest": 100,
          "price": 10.0, "pnl_pct": -3.0, "code": "600737"}
    hits = RR.apply_gates(it, quote={"change_pct": -1.0}, avg_cost=10.3,
                          held=11500, weight_pct=25.3, sellable=11500, conf={})
    ck([h["rule"] for h in hits] == ["R1"], "超限票的加仓被 R1 拦")
    ck(it["action"] == "hold", "R1 拦下 -> hold")


def test_apply_gates_r6():
    it = {"action": "trend_reduce", "why": "减仓", "shares_suggest": 900,
          "price": 10.0, "code": "600478"}
    hits = RR.apply_gates(it, quote={"change_pct": -2.0}, avg_cost=12.0,
                          held=1000, weight_pct=3.0, sellable=1000, conf={})
    ck([h["rule"] for h in hits] == ["R6"], "清仓式减仓命中 R6")
    ck(hits[0]["block"] is False, "R6 是夹股数不是拦截")
    ck(it["shares_suggest"] == 800, "减仓被夹到 800 股（保留 20%）")
    ck(it["action"] == "trend_reduce", "R6 不改动作")
    it2 = {"action": "trend_reduce", "why": "减仓", "shares_suggest": 500,
           "price": 10.0, "code": "600478"}
    h2 = RR.apply_gates(it2, quote={"change_pct": -2.0}, avg_cost=12.0,
                        held=1000, weight_pct=3.0, sellable=1000, conf={})
    ck(h2 == [], "减 500 股还剩 50% >= 20% -> 不夹")


def test_apply_gates_big_drop():
    it = {"action": "hold", "why": "", "price": 10.0, "pnl_pct": -48.0,
          "code": "02513",
          "big_drop": {"add_shares": 100, "total_add_pct": 20.0,
                       "summary": "浮亏 48% 已达档位"}}
    hits = RR.apply_gates(it, quote={"change_pct": -1.0}, avg_cost=19.2,
                          held=500, weight_pct=5.0, sellable=500, conf={})
    ck(any(h["action"] == "big_drop_add" for h in hits), "大跌降本加仓被拦")
    ck(it["big_drop"]["add_shares"] == 0, "加仓股数清零")
    ck("风控拦截" in it["big_drop"]["summary"], "加仓摘要追加拦截原因")
    ck(it["action"] == "hold", "big_drop 拦截不改主动作")


def test_apply_gates_t_fly():
    it = {"action": "t_fly", "why": "卖飞", "shares_suggest": 100,
          "price": 10.0, "code": "600737"}
    hits = RR.apply_gates(it, quote={"change_pct": 3.0}, avg_cost=12.0,
                          held=1000, weight_pct=25.0, sellable=1000, conf={})
    ck([h["rule"] for h in hits] == ["R1"], "追回(卖飞)只受 R1 单票上限约束")
    it2 = {"action": "t_fly", "why": "卖飞", "shares_suggest": 100,
           "price": 10.0, "code": "00100", "pnl_pct": -40.0}
    h2 = RR.apply_gates(it2, quote={"change_pct": 3.0}, avg_cost=16.7,
                        held=1000, weight_pct=2.0, sellable=1000, conf={})
    ck(h2 == [], "浮亏深的追回不受 R2 拦（不是加仓摊平）")


def test_apply_gates_disabled():
    it = {"action": "t_sell", "why": "x", "shares_suggest": 100, "price": 10.0}
    hits = RR.apply_gates(it, quote={"change_pct": -9.0}, avg_cost=9.0,
                          held=1000, weight_pct=50.0, sellable=1000,
                          conf={"enabled": False})
    ck(hits == [], "enabled=false -> 一个闸门都不触发")
    ck(it["action"] == "t_sell", "动作不被改")


# ---------------- 组合体检 ----------------


def test_audit():
    rows = _rows()
    trades = [{"trade_date": "2026-12-0%d" % i} for i in range(1, 11)]
    out = RR.audit(rows, trades, {}, today="2026-12-13", month="2026-12")
    ck(out["month_trades"]["count"] == 10, "当月 10 笔")
    ck(out["month_trades"]["over"] is True, "超过 8 笔 -> over")
    ck(len(out["rules"]) == 6, "6 条规则都在清单里")
    ck(any(f["rule"] == "R1" for f in out["findings"]), "R1 超限进 findings")
    ck(any(f["rule"] == "R5" for f in out["findings"]), "R5 笔数超限进 findings")
    ck(out["positions"] == 4, "体检持仓数")
    # 口径标签必须随结果一起走：页面要照实显示分母是谁
    ck(out.get("basis") == RR.BASIS_TEXT, "体检结果带口径标签")
    ck("持仓市值合计" in (out.get("basis") or ""), "口径说的是持仓市值合计")
    # R5 笔数口径：买卖合计（页面上要写清楚，别让人以为是单边）
    r5 = [f for f in out["findings"] if f["rule"] == "R5"][0]
    ck("买卖合计" in r5["text"], "R5 文案写明买卖合计")
    # R1 文案用「≥」而不是「>」：判定是 weight >= 上限
    r1 = [f for f in out["findings"] if f["rule"] == "R1"][0]
    ck("≥" in r1["text"], "R1 文案用 ≥（判定就是 >= 上限）")


def test_audit_total_cny():
    """分母必须能从外面传进来，且三处（徽标/体检/闸门）同源。"""
    rows = _rows()
    out = RR.audit(rows, [], {}, today="2026-12-13", month="2026-12",
                   total_cny=400000.0)
    ck(abs(out["total_cny"] - 400000.0) < 0.01, "体检用外部传入的分母")
    ck(abs(out["concentration"]["top1_pct"] - 36.11) < 0.2,
       "分母变小 -> 第一大占比变大")
    out2 = RR.audit(rows, [], {}, today="2026-12-13", month="2026-12")
    ck(out2["total_cny"] > 0, "不给分母时回退到持仓市值合计（不是 0）")
    ck(abs(out2["total_cny"] - sum(r["market_value_cny"] for r in rows)) < 0.01,
       "回退分母 == 持仓市值合计")


# ---------------- 源码级接线断言 ----------------


def test_gate_split():
    """evaluate_gates（纯判定）+ apply_hits（执行）两段式。

    为什么拆：闸门命中后要交给 agent 仲裁，agent 可以放行 ——「先改了再改回来」
    极易漏字段/漏还原，所以必须拆开（2026-12-13）。
    """
    item = {"code": "600737", "name": "中粮糖业", "action": "t_buy",
            "why": "高抛后回落", "shares": 1000, "shares_suggest": 100,
            "cost": 10.0, "price": 8.5, "pnl_pct": -15.0}
    hits = RR.evaluate_gates(item, held=1000, weight_pct=10.0, conf={})
    ck(len(hits) == 1 and hits[0]["rule"] == "R2", "evaluate 判出 R2 命中")
    ck(hits[0].get("effect") == "hold", "命中带 effect 描述（hold/clamp/zero）")
    ck(item["action"] == "t_buy" and item["shares_suggest"] == 100,
       "evaluate **不改 item**（纯判定）")
    RR.apply_hits(item, [])
    ck(item["action"] == "t_buy", "apply_hits 空列表 -> 动作不变（= 全部被放行）")
    RR.apply_hits(item, hits)
    ck(item["action"] == "hold" and item["shares_suggest"] == 0,
       "apply_hits 执行 hold 效果（动作降级为不做）")
    ck("风控拦截" in item["why"], "why 追加风控拦截原因")
    it2 = {"code": "600737", "name": "x", "action": "t_buy", "why": "w",
           "shares": 1000, "shares_suggest": 100, "cost": 10.0, "price": 8.5,
           "pnl_pct": -15.0}
    RR.apply_gates(it2, held=1000, weight_pct=10.0, conf={})
    ck(it2["action"] == item["action"] and "风控拦截" in it2["why"]
       and "风控拦截" in item["why"],
       "apply_gates 与 evaluate+apply 等价（旧路径行为不变）")


def test_gate_effects():
    """两种「不改动作」的效果：R6 夹股、大跌加仓清零。"""
    it = {"code": "600737", "action": "trend_reduce", "why": "破位",
          "shares": 1000, "shares_suggest": 900, "cost": 10.0, "price": 9.0,
          "pnl_pct": -10.0}
    hits = RR.evaluate_gates(it, held=1000, sellable=1000, conf={})
    r6 = [h for h in hits if h.get("rule") == "R6"]
    ck(len(r6) == 1 and r6[0]["effect"] == "clamp_shares", "R6 判出夹股效果")
    ck(it["shares_suggest"] == 900, "evaluate 不改股数")
    RR.apply_hits(it, r6)
    ck(it["shares_suggest"] == 800, "apply_hits 把股数夹到保留 20%（800/1000）")
    it2 = {"code": "600737", "action": "hold", "why": "w", "shares": 1000,
           "shares_suggest": 0, "cost": 10.0, "price": 8.5, "pnl_pct": -20.0,
           "big_drop": {"triggered": True, "add_shares": 80,
                        "total_add_pct": 8.0, "summary": "浮亏 20% 已达档位"}}
    h2 = RR.evaluate_gates(it2, held=1000, weight_pct=10.0, conf={})
    bd = [h for h in h2 if h.get("effect") == "zero_big_drop"]
    ck(len(bd) == 1 and bd[0]["rule"] == "R2",
       "大跌加仓被判 R2 命中（zero_big_drop 效果）")
    ck(it2["big_drop"]["add_shares"] == 80, "evaluate 不改 big_drop")
    RR.apply_hits(it2, bd)
    ck(it2["big_drop"]["add_shares"] == 0, "apply_hits 把加仓计划清零")
    ck("R2" in str(it2["big_drop"]["skip_reason"]), "清零原因写进 skip_reason")

def test_wiring():
    tt = (ROOT / "t_trading.py").read_text(encoding="utf-8")
    ck("import risk_rules as RR" in tt, "t_trading 导入了 risk_rules")
    ck("RR.apply_gates(" in tt or "RR.evaluate_gates(" in tt,
       "t_trading 在建议出口调用了闸门")
    ck("risk: dict | None = None" in tt, "advisory 接受 risk 参数")
    ck("risk_ctx" in tt, "advisory 接受 risk_ctx 参数")
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    ck("import risk_rules" in app, "app 导入了 risk_rules")
    ck("/api/risk/audit" in app, "app 有风控体检端点")
    ck("def _risk_conf()" in app, "app 有风控配置读取")
    ck("def _risk_ctx(" in app, "app 有风控上下文读取")
    ck("risk=_risk_conf()" in app, "做T建议调用点传了 risk")
    ck(app.count("risk=_risk_conf()") >= 2, "后台线程与 API 两个调用点都传了 risk")
    # 分母同源：app 两处都用 _risk_total_cny，做T闸门用同一口径的 sum(_mv)
    ck("def _risk_total_cny(" in app, "app 有统一的占比分母函数")
    ck(app.count("_risk_total_cny(rows)") >= 2,
       "持仓徽标与体检端点都用同一个分母函数")
    ck("_risk_total_cny(rows), rk" in app, "体检端点把分母显式传给 risk_rules.audit")
    ck("total_cny=_risk_total_cny(rows)" in app, "体检端点显式传分母")
    # 闸门证据的 SQL：LIKE 里的 '%' 必须**用占位符传**。
    # 写死成字面 '%risk_hits%' 时 psycopg2 传参会把它当 %-格式符解析，
    # 直接抛 IndexError('tuple index out of range') -> 整段证据静默查不到
    # （真机翻过这车：gates 永远 available=false，页面那段永远不显示）。
    mm = re.search(r"detail::text LIKE\s+(%s|'%risk_hits%')", app)
    ck(mm is not None and mm.group(1) == "%s",
       "闸门证据的 LIKE 用占位符（字面 % 会让 psycopg2 报错）")
    ck('"%risk_hits%"' in app, "LIKE 模式作为参数传入")
    ck('"blocked": 0' in app and '"adjusted": 0' in app,
       "证据区分「拦截」与「干预」，不混成一句已拦")
    ck('"by_rule_codes": {}' in app, "证据按规则统计涉及的不同票数")
    ck("def risk_audit(days: int = 7)" in app, "体检端点支持 days 窗口")
    ck("_risk_gate_evidence(days=" in app, "体检端点把窗口传给证据函数")
    fe = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    ck("gt.blocked" in fe and "gt.adjusted" in fe, "页面区分拦截与干预次数")
    ck("gt.by_rule_codes" in fe, "页面按规则显示涉及票数")
    ck('rk-block">已拦' not in fe, "页面不再把所有命中都说成「已拦」")
    ck("_tot = sum(_mv.values())" in tt, "做T闸门用持仓市值合计做分母")
    ck("_risk_ctx" not in tt or "risk_ctx.total_cny" not in tt,
       "做T闸门不再读 daily_pnl 的 total_cny（会跟页面分叉）")
    # ---- agent 仲裁接线（2026-12-13）----
    ck("import risk_arbitrator as RA" in tt, "t_trading 导入了仲裁模块")
    ck("RR.evaluate_gates(" in tt, "t_trading 用 evaluate_gates（先判定）")
    ck("RR.apply_hits(" in tt, "t_trading 用 apply_hits（后执行）")
    ck("RA.arbitrate(" in tt, "t_trading 调仲裁器")
    ck('decision") != "override"' in tt,
       "只执行**被维持**的命中（被 agent 放行的不生效）")
    ck("risk_arbitration" in tt, "仲裁结论写进 item（落库留痕）")
    # 口径（2026-12-13 修正）：拦截 / 干预 / agent 放行三者**互斥**，
    # 三项相加 = 命中总数。放行的那条根本没生效，再算进「干预」，
    # 页面就会出现「拦截+干预+放行 > 命中数」的自相矛盾。
    _seg = app[app.index("for h in hits:"):app.index("all_hits.append({")]
    ck(re.search(r'if _ovr:\s*\n\s*out\["overridden"\] \+= 1\s*\n\s*elif h\.get\("block"\):\s*\n\s*out\["blocked"\] \+= 1\s*\n\s*else:\s*\n\s*out\["adjusted"\] \+= 1', _seg) is not None,
       "拦截/干预/agent 放行三者互斥（放行的没生效，不能重复算成干预）")
    ck('_ovr = [h for h in all_hits if h.get("overridden")]' in app
       and "for h in _top + _ovr:" in app,
       "被 agent 放行的命中必须进样例区（排序在最后，不能被前 5 条截断吃掉）")
    yaml = (ROOT / "config.yaml").read_text(encoding="utf-8")
    ck(re.search(r"^risk:", yaml, re.M) is not None, "config.yaml 有顶层 risk 段")
    ck("no_add_dd_pct" in yaml and "crash_day_pct" in yaml, "yaml 里写了 R2/R3 阈值")
    sch = (ROOT / "config_schema.py").read_text(encoding="utf-8")
    ck(chr(34) + "risk" + chr(34) + ": {" in sch, "config_schema 有 risk 段")
    ck('"key": "max_position_pct"' in sch, "schema 有 R1 单票上限字段")
    ck('"key": "no_add_dd_pct"' in sch, "schema 有 R2 浮亏禁加仓字段")
    ck('"key": "crash_day_pct"' in sch, "schema 有 R3 暴跌日字段")
    ck('"key": "min_keep_pct"' in sch, "schema 有 R6 减仓保留字段")
    ck('"key": "arbitration.enabled"' in sch, "schema 有 agent 仲裁开关")
    ck('"key": "arbitration.allow_override"' in sch, "schema 有放行权限开关")
    ck("arbitration:" in yaml, "config.yaml 有 risk.arbitration 段")


def main():
    for fn in (test_conf, test_codes, test_gate_add, test_gate_sell,
               test_hold_days_and_stale, test_month_trade_count,
               test_position_audit, test_apply_gates_r3, test_apply_gates_r2,
               test_apply_gates_r1, test_apply_gates_r6,
               test_apply_gates_big_drop, test_apply_gates_t_fly,
               test_apply_gates_disabled, test_audit,
               test_audit_total_cny, test_gate_split, test_gate_effects,
               test_wiring):
        fn()
    print()
    print(f"共 {N} 项，失败 {len(FAILS)}")
    if FAILS:
        for f in FAILS:
            print("  FAIL:", f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()