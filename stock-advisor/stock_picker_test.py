# -*- coding: utf-8 -*-
"""选股打分器 stock_picker.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：配置合并、五个分项的打分与缺失语义、权重合成、风控闸门接线、
结论分档、**回测胜率口径**（样本不足不给数字）、文案纪律
（不出现「高胜率」、必须带免责声明），以及 app.py / config_schema.py /
static/index.html 的**源码级接线断言**。

跑法：cd stock-advisor && python stock_picker_test.py
"""
import re
import sys
from pathlib import Path

import stock_picker as SP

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


def ctx_of(**kw):
    """造一个最小 ctx。"""
    base = {
        "as_of": "2026-12-11",
        "codes": {},
        "universe": [],
        "market": {"temp": 43.5, "band": {"key": "mid", "label": "常态 · 持有观察"},
                   "as_of": "2026-12-11"},
        "sector": {"as_of": "2026-12-11", "stale_days": 0, "stale": False,
                   "healthy": True, "error": ""},
        "sector_scores": {},
        "holdings": {},
        "themes": {},
        "risk_conf": {},
        "health": {},
    }
    base.update(kw)
    return base


# ---------------- 配置 ----------------

def test_conf():
    c = SP.conf_of(None)
    ck(sum(c["weights"].values()) == 100, "默认五个分项权重合计 100")
    ck(c["min_trades_for_rate"] == 30, "谈胜率的最小样本 = 30（与 strategy_gate 同口径）")
    ck(c["buy_score"] == 65 and c["watch_score"] == 45, "买入线 65 / 观望线 45")
    c2 = SP.conf_of({"weights": {"evidence": 40}})
    ck(c2["weights"]["evidence"] == 40, "权重覆盖生效")
    ck(c2["weights"]["policy"] == 25, "权重深合并：只给一项不塌其余")
    ck(SP.conf_of(None)["weights"]["evidence"] == 30, "conf_of 不污染默认值")


# ---------------- ① 净值/胜率证据 ----------------

def test_evidence_missing():
    """没数据 -> missing（不是 50 分中性）。"""
    ctx = ctx_of(codes={"000158": {}})
    r = SP.score_evidence("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "missing", "既无成交样本也无因子 -> 证据项 missing")
    ck(r["score"] is None, "missing 的分数是 None（不是 50）")
    ck("没有该票的实盘成交样本" in r["detail"], "说清缺什么")


def test_evidence_win_rate_insufficient():
    ctx = ctx_of(codes={"000158": {"trade_win": {"n": 5, "wins": 3}}})
    r = SP.score_evidence("000158", ctx, SP.conf_of(None))
    ck(r["score"] is None, "实盘样本 5 笔 < 30 -> 不给胜率数字")
    ck("样本不足以谈胜率" in r["detail"], "文案写明样本不足")
    ck(r["status"] == "missing", "样本不足 -> 整项 missing")


def test_evidence_win_rate_ok():
    ctx = ctx_of(codes={"000158": {"trade_win": {"n": 30, "wins": 18}}})
    r = SP.score_evidence("000158", ctx, SP.conf_of(None))
    ck(r["score"] is not None, "样本 30 笔 -> 给出分数")
    ck(abs(r["score"] - 60.0) < 0.01, "18/30 = 60.0 分")
    ck("胜率 60.0%" in r["detail"], "文案带胜率与样本量")
    ck("18" in r["detail"] and "30" in r["detail"], "文案带盈利笔数与总笔数")


def test_evidence_factor():
    ctx = ctx_of(codes={"000158": {"factor": {"composite": 0.4, "confidence": "strong",
                                               "n_used": 7, "as_of": "2026-12-11"}}})
    r = SP.score_evidence("000158", ctx, SP.conf_of(None))
    ck(r["score"] is not None and r["score"] > 50, "因子合成 +0.4 -> 高于中性")
    ck("rank IC" in r["detail"], "因子口径写明是样本内 IC 方向（不是胜率）")


def test_evidence_factor_low_conf():
    ctx = ctx_of(codes={"000158": {"factor": {"composite": 0.9, "confidence": "none"}}})
    r = SP.score_evidence("000158", ctx, SP.conf_of(None))
    ck(r["score"] is None, "confidence=none 的因子不作为依据")


# ---------------- ② 政策面 ----------------

def test_policy_missing():
    ctx = ctx_of(codes={"000158": {"policy": {"news": [], "evidence": []}}})
    r = SP.score_policy("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "missing", "没有任何文本证据 -> 政策项 missing")
    ck("没有证据不等于没政策" in r["detail"], "说清「没有证据 ≠ 没有政策」")


def test_policy_hit():
    news = [{"title": "国务院发布新能源汽车下乡政策", "source": "xinhua",
             "publish_time": "2026-12-10", "url": "u1", "sentiment": "pos"}]
    ctx = ctx_of(codes={"000158": {"policy": {"news": news, "evidence": []}}})
    r = SP.score_policy("000158", ctx, SP.conf_of(None))
    ck(r["score"] is not None and r["score"] > 50, "政策关键词 + 正面消息 -> 高于中性")
    ck("政策关键词命中 1 条" in r["detail"], "命中数量写进 detail")


def test_policy_negative():
    news = [{"title": "某公司收到监管问询函", "source": "sina",
             "publish_time": "2026-12-10", "url": "u2", "sentiment": "neg"}]
    ctx = ctx_of(codes={"000158": {"policy": {"news": news, "evidence": []}}})
    r = SP.score_policy("000158", ctx, SP.conf_of(None))
    ck(r["score"] is not None and r["score"] < 50, "负面消息 -> 低于中性")


# ---------------- ③ 板块轮动 ----------------

def test_sector_missing():
    ctx = ctx_of(codes={"000158": {"boards": []}}, sector_scores={})
    r = SP.score_sector("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "missing", "没有板块评分 -> missing")


def test_sector_ok():
    ctx = ctx_of(codes={"000158": {"boards": [{"code": "BK0001"}]}},
                 sector_scores={"BK0001": {"name": "半导体", "score": 80}})
    r = SP.score_sector("000158", ctx, SP.conf_of(None))
    ck(r["score"] == 80.0, "板块分直接取板块评分")
    ck(r["status"] == "ok", "数据新鲜 -> ok")


def test_sector_stale_degraded():
    ctx = ctx_of(codes={"000158": {"boards": [{"code": "BK0001"}]}},
                 sector_scores={"BK0001": {"name": "半导体", "score": 80}},
                 sector={"as_of": "2026-12-11", "stale_days": 4, "stale": True,
                         "healthy": False, "error": "ConnectionError"})
    r = SP.score_sector("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "degraded", "板块数据过期 -> degraded")
    ck(r["score"] == 40.0, "过期按 degraded_factor 0.5 折算（80 -> 40）")
    ck("4 天未更新" in r["detail"], "说清过期天数")
    ck("ConnectionError" in r["detail"], "说清采集失败原因")


# ---------------- ④ 基本面 ----------------

def test_fundamental_loss():
    ctx = ctx_of(codes={"000158": {"fund": {"profit_ok": False, "profit": "亏损"}}})
    r = SP.score_fundamental("000158", ctx, SP.conf_of(None))
    ck(r["score"] == 0.0, "亏损票基本面 0 分")


def test_fundamental_missing():
    ctx = ctx_of(codes={"000158": {"fund": {}}})
    r = SP.score_fundamental("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "missing", "无基本面 -> missing")


def test_fundamental_partial():
    ctx = ctx_of(codes={"000158": {"fund": {"profit_ok": True, "pe": 12.0, "pb": 0.8,
                                              "div_yield": 3.5, "report_date": "2026-09-30"}}})
    r = SP.score_fundamental("000158", ctx, SP.conf_of(None))
    ck(r["score"] is not None, "部分字段 -> 仍有分")
    ck("缺 2 项字段" in r["detail"], "写明缺了几项")
    ck("不把缺字段当满足" in r["detail"], "口径写明")


# ---------------- ⑤ 技术面 ----------------

def test_technical_missing():
    ctx = ctx_of(codes={"000158": {"ma": {}, "quote": {"price": 10}}})
    r = SP.score_technical("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "missing", "没有均线 -> missing")


def test_technical_bull():
    ctx = ctx_of(codes={"000158": {
        "ma": {"ma5": 11, "ma10": 10.5, "ma20": 10, "ma60": 9},
        "quote": {"price": 11.2, "volume": {"ratio": 1.4}}}})
    r = SP.score_technical("000158", ctx, SP.conf_of(None))
    ck(r["score"] is not None and r["score"] > 50, "多头排列 -> 高于中性")
    ck("多头排列" in r["detail"], "说清形态")


def test_technical_numeric_volume():
    """回归（2026-12-15）：quote.volume 是**原始成交量数字**，不是量比字典。

    旧写法 (q.get("volume") or {}).get("ratio") 对数字调用 .get 直接
    AttributeError -> 每只票的技术面都变成「打分异常 -> missing」，
    整池被误判成「技术面系统性缺失」（101 生产真机实测 systemic_missing
    里出现 technical 就是这个原因）。
    """
    ctx = ctx_of(codes={"000158": {
        "ma": {"ma5": 11, "ma10": 10.5, "ma20": 10, "ma60": 9},
        "quote": {"price": 11.2, "volume": 1234567}}})
    r = SP.score_technical("000158", ctx, SP.conf_of(None))
    ck(r["status"] == "ok", "volume 是数字时不抛异常 -> 技术面正常打分")
    ck(r["score"] is not None and r["score"] > 50, "多头排列 -> 分数高于中性")
    ck("量比" not in r["detail"], "没有量比就不编量比（不拿原始成交量冒充）")
    # 对照：真的给了量比字典时，量比这一项要参与打分
    ctx2 = ctx_of(codes={"000158": {
        "ma": {"ma5": 11, "ma10": 10.5, "ma20": 10, "ma60": 9},
        "quote": {"price": 11.2, "volume": {"ratio": 1.4}}}})
    r2 = SP.score_technical("000158", ctx2, SP.conf_of(None))
    ck("量比 1.40" in r2["detail"], "量比字典 -> 量比参与打分")


def test_build_result_holdings_none():
    """回归（2026-12-15）：holdings 里某个 code 的值是 None 时不能抛异常。"""
    ctx = ctx_of(
        codes={"000158": {"name": "常山北明", "quote": {"price": 25.0},
                          "ma": {"ma5": 25, "ma10": 24, "ma20": 23, "ma60": 20},
                          "boards": [], "factor": {}, "policy": {"news": []},
                          "trade_win": {}}},
        holdings={"000158": None},
        universe=["000158"])
    out = SP.build_result(ctx, SP.conf_of(None))
    ck(out["ok"] is True, "holdings 值为 None 不炸")
    ck(out["candidates"][0]["weight_pct"] is None, "取不到权重就是 None")


# ---------------- 合成 ----------------

def test_combine_missing_not_penalized():
    comps = [
        {"key": "a", "score": 80.0, "weight": 50, "status": "ok"},
        {"key": "b", "score": None, "weight": 50, "status": "missing"},
    ]
    r = SP.combine(comps, SP.conf_of(None))
    ck(r["total"] == 80.0, "缺失项不占权重（分母只用可用项）")
    ck(r["n_missing"] == 1, "缺失数如实记录")
    ck(r["confidence"] < 1.0, "有缺失 -> 置信度下降")


def test_combine_all_missing():
    comps = [{"key": "a", "score": None, "weight": 50, "status": "missing"}]
    r = SP.combine(comps, SP.conf_of(None))
    ck(r["total"] == 0.0 and r["confidence"] == 0.0, "全缺失 -> 0 分 0 置信度")


def test_combine_degraded_penalty():
    comps = [
        {"key": "a", "score": 80.0, "weight": 50, "status": "ok"},
        {"key": "b", "score": 80.0, "weight": 50, "status": "degraded"},
    ]
    r = SP.combine(comps, SP.conf_of(None))
    ck(r["confidence"] < 1.0, "有降级项 -> 置信度打折")


# ---------------- 闸门 ----------------

def test_gate_r2():
    ctx = ctx_of(holdings={"000158": {"pnl_pct": -30.0, "weight_pct": 2.0}})
    hits = SP.gate_candidate("000158", "常山北明", ctx, SP.conf_of(None), {})
    rules = [h["rule"] for h in hits]
    ck("R2" in rules, "浮亏 30% -> 命中 R2")
    ck(any(h["block"] for h in hits), "R2 是拦截")
    ck(any("浮亏禁加仓" in h["why"] for h in hits), "沿用 risk_rules 的 why 原文")


def test_gate_r1():
    ctx = ctx_of(holdings={"000158": {"pnl_pct": 5.0, "weight_pct": 25.0}})
    hits = SP.gate_candidate("000158", "常山北明", ctx, SP.conf_of(None), {})
    ck("R1" in [h["rule"] for h in hits], "单票占比 25% -> 命中 R1")


def test_gate_cold_market():
    """低温（PE 分位低 = 偏便宜）**不拦**，只有 high 才拦。

    口径见 market_temperature.BANDS：cold = 低温·可逐步买入，hot = 高温·不可提高仓位。
    2026-12-15 第一版把冷热写反了，这里锁住正确语义。
    """
    ctx = ctx_of(market={"temp": 22.0, "band": {"key": "cold", "label": "低温 · 可逐步买入",
                                       "advice": "可提高仓位"}})
    hits = SP.gate_candidate("000158", "X", ctx, SP.conf_of(None), {})
    mkt = [h for h in hits if h["rule"] == "市场温度"]
    ck(len(mkt) == 1, "低温 -> 命中市场温度（提示）")
    ck(not mkt[0]["block"], "低温**不拦**买入（低温=偏便宜，可逐步买入）")
    ck(all(not h["rule"].startswith("R") or h["rule"] in ("R1", "R2", "R1-theme")
           for h in hits),
       "市场温度不冒用 R 规则名")


def test_gate_hot_market():
    ctx = ctx_of(market={"temp": 72.0, "band": {"key": "hot", "label": "高温 · 开始卖出",
                                      "advice": "不可提高仓位"}})
    hits = SP.gate_candidate("000158", "X", ctx, SP.conf_of(None), {})
    mkt = [h for h in hits if h["rule"] == "市场温度"]
    ck(len(mkt) == 1 and mkt[0]["block"], "高温 -> 拦截新增买入")
    ck("不可提高仓位" in mkt[0]["why"], "沿用 band 的 advice 原文")


def test_gate_theme():
    ctx = ctx_of(holdings={"000158": {"pnl_pct": 1.0, "weight_pct": 5.0, "theme": "ai"}},
                 themes={"ai": {"pct": 45.0, "over": True, "limit": 30.0}})
    hits = SP.gate_candidate("000158", "X", ctx, SP.conf_of(None), {})
    ck("R1-theme" in [h["rule"] for h in hits], "主题超限 -> 命中主题闸门")


# ---------------- 结论 ----------------

def test_decide_buy():
    d = SP.decide(80.0, 0.9, [], False, SP.conf_of(None))
    ck(d["action"] == "buy", "高分无闸门 -> 可买")
    ck("新建仓" in d["action_text"], "未持有 -> 说新建仓")


def test_decide_buy_held():
    d = SP.decide(80.0, 0.9, [], True, SP.conf_of(None))
    ck("加仓" in d["action_text"], "已持有 -> 说加仓")


def test_decide_blocked():
    d = SP.decide(90.0, 0.9, [{"rule": "R2", "why": "浮亏", "block": True}], False,
                  SP.conf_of(None))
    ck(d["action"] == "avoid", "有拦截 -> 不建议买")
    ck(any("浮亏" in r for r in d["reasons"]), "拦截原因进 reasons")


def test_decide_low_confidence():
    d = SP.decide(90.0, 0.2, [], False, SP.conf_of(None))
    ck(d["action"] == "watch", "置信度不足 -> 买降级为观望")
    ck(any("置信度" in r for r in d["reasons"]), "降级原因写明")


def test_decide_low_score():
    d = SP.decide(20.0, 0.9, [], False, SP.conf_of(None))
    ck(d["action"] == "avoid", "低分 -> 不建议买")


def test_combine_reports_missing_weight():
    """combine 必须报出「缺失权重」—— 买入闸门靠它判断。"""
    comps = [
        {"key": "evidence", "score": 89.0, "weight": 30, "status": "ok"},
        {"key": "policy", "score": 53.0, "weight": 25, "status": "ok"},
        {"key": "sector", "score": None, "weight": 20, "status": "missing"},
        {"key": "fundamental", "score": 63.0, "weight": 15, "status": "ok"},
        {"key": "technical", "score": 26.7, "weight": 10, "status": "ok"},
    ]
    r = SP.combine(comps, SP.conf_of(None))
    ck(r["missing_weight"] == 20, "缺失权重 = 缺的 sector 那 20")
    ck(r["scored_weight"] == 80, "有分权重 = 80（分母被缩小）")
    ck(r["base_weight"] == 100, "基准权重 = 100")
    ck(r["missing_keys"] == ["sector"], "缺哪个分项要报出来")
    r2 = SP.combine([{"key": "a", "score": None, "weight": 50, "status": "missing"}],
                     SP.conf_of(None))
    ck(r2["missing_weight"] == 50, "全缺失也要报出缺失权重")


def test_decide_missing_weight_gate():
    """回归（2026-12-28）：缺一整个分项（20）时不给「买」。"""
    c = SP.conf_of(None)
    d = SP.decide(65.1, 0.8, [], False, c, missing_weight=20.0, missing_keys=["sector"])
    ck(d["action"] == "watch", "缺 20 权重 + 分数过线 -> 降级为观望（不给假买入）")
    ck(any("板块轮动" in r for r in d["reasons"]), "降级原因写明缺哪个分项")
    ck(any("缺失权重" in r for r in d["reasons"]), "降级原因写明缺失权重")
    d2 = SP.decide(65.1, 0.8, [], False, c, missing_weight=10.0, missing_keys=["technical"])
    ck(d2["action"] == "buy", "只缺 10 权重 -> 不拦（门槛 20）")
    d3 = SP.decide(65.1, 0.8, [], False, SP.conf_of({"buy_max_missing_weight": 0}),
                   missing_weight=20.0, missing_keys=["sector"])
    ck(d3["action"] == "buy", "门槛设 0 = 关掉这道闸门")
    d4 = SP.decide(65.1, 0.8, [], False, c)
    ck(d4["action"] == "buy", "没传缺失权重（老调用方）-> 不拦")


def test_build_result_missing_sector_no_buy():
    """整池只有一只缺板块时：它不能因为分母缩小而拿到「买」。"""
    def mk(code, boards):
        return {"name": code, "quote": {"price": 10.0},
                "fund": {"profit_ok": True, "pe": 20.0, "np_yoy": 50.0,
                         "report_date": "2026-09-30"},
                "ma": {"ma5": 10.2, "ma10": 10.1, "ma20": 10.0, "ma60": 9.5},
                "boards": boards, "factor": {}, "policy": {"news": [], "evidence": []},
                "trade_win": {"n": 100, "wins": 90}}
    ctx = ctx_of(codes={"A": mk("A", []), "B": mk("B", [{"code": "BK1"}])},
                 universe=["A", "B"])
    ctx["sector_scores"] = {"BK1": {"name": "半导体", "score": 80}}
    out = SP.build_result(ctx, SP.conf_of(None))
    a = [x for x in out["candidates"] if x["code"] == "A"][0]
    ck(a["missing_weight"] == 20, "A 缺板块 -> 缺失权重 20")
    ck(a["total"] >= 65, "A 的归一总分过了买入线（%.1f）" % a["total"])
    ck(a["action"] != "buy", "缺板块的票不给「买」（假买入已拦住）")
    ck(any("板块轮动" in r for r in a["reasons"]), "原因写明缺板块轮动")


# ---------------- 回测与胜率口径 ----------------

def test_backtest_insufficient():
    prices = {"000158": {"2026-01-%02d" % (i + 1): 10 + i for i in range(20)}}
    picks = [{"date": "2026-01-05", "code": "000158"}]
    bt = SP.backtest_score(picks, prices, SP.conf_of(None))
    ck(bt["n_trades"] == 1, "只有 1 笔")
    ck(bt["status"] == "insufficient", "样本不足 -> insufficient")
    ck(bt["win_rate"] is None, "样本不足 -> 不给胜率数字")
    ck("不足以谈胜率" in bt["note"], "文案写明样本不足")


def test_backtest_win_rate():
    prices = {}
    picks = []
    for i in range(40):
        code = "0001%02d" % i
        d0 = "2026-01-05"
        ser = {d0: 10.0}
        for j in range(1, 25):
            # 第 5 根之后开始涨 —— hold_days=10 卖在第 11 根，必须落在涨的区间里
            ser["2026-01-%02d" % (5 + j)] = 10.0 if j <= 4 else 11.0
        prices[code] = ser
        picks.append({"date": d0, "code": code})
    bt = SP.backtest_score(picks, prices, SP.conf_of(None))
    ck(bt["n_trades"] == 40, "40 笔全部成交")
    ck(bt["status"] == "ok", "样本 40 >= 30 -> ok")
    ck(abs(bt["win_rate"] - 100.0) < 0.01, "全涨 -> 胜率 100%")
    ck("净收益" in bt["win_rate_definition"], "胜率口径写明按卖出笔数")
    ck(bt["cost_bps"] == 30.0, "记录成本 bps")


def test_backtest_cost_flips_win():
    """毛赚一点点、成本后变亏 -> 不能算胜。"""
    ser = {"2026-01-05": 10.0}
    for j in range(1, 25):
        ser["2026-01-%02d" % (5 + j)] = 10.0001
    bt = SP.backtest_score([{"date": "2026-01-05", "code": "X"}], {"X": ser},
                           SP.conf_of(None))
    ck(bt["n_wins"] == 0, "成本后为负 -> 不算盈利笔")
    ck(bt["n_trades"] == 1 and bt["status"] == "insufficient", "样本 1 -> insufficient")


def test_win_rate_note():
    n1 = SP.win_rate_note(None)
    ck(n1["status"] == "pending" and "待验证" in n1["note"], "没回测 -> 待验证")
    n2 = SP.win_rate_note({"status": "insufficient", "n_trades": 3, "note": "样本不足"})
    ck(n2["status"] == "insufficient" and n2["win_rate"] is None, "样本不足 -> 无胜率")
    n3 = SP.win_rate_note({"status": "ok", "win_rate": 62.5, "n_trades": 40,
                           "win_rate_definition": "盈利卖出笔数 / 总卖出笔数（净收益含双边成本）",
                           "hold_days": 10, "cost_bps": 30.0,
                           "sample_range": "2026-01-05 ~ 2026-06-05"})
    ck("62.5%" in n3["note"] and "40 笔" in n3["note"], "ok -> 数字 + 样本量")
    ck("2026-01-05 ~ 2026-06-05" in n3["note"], "写明样本区间")


# ---------------- 组装 ----------------

def test_build_result():
    ctx = ctx_of(
        codes={"000158": {"name": "常山北明", "quote": {"price": 25.0, "change_pct": 1.0},
                           "fund": {"profit_ok": True, "pe": 30, "report_date": "2026-09-30"},
                           "ma": {"ma5": 25, "ma10": 24, "ma20": 23, "ma60": 20},
                           "boards": [], "factor": {}, "policy": {"news": [], "evidence": []},
                           "trade_win": {}},
                 "600519": {"name": "贵州茅台", "quote": {"price": 1400.0},
                            "fund": {"profit_ok": True, "pe": 20, "report_date": "2026-09-30"},
                            "ma": {}, "boards": [], "factor": {}, "policy": {"news": [], "evidence": []},
                            "trade_win": {}}},
        universe=["000158", "600519"])
    out = SP.build_result(ctx, SP.conf_of(None))
    ck(out["ok"] is True, "build_result 成功")
    ck(len(out["candidates"]) == 2, "两只票都在候选池")
    ck(out["candidates"][0]["total"] >= out["candidates"][1]["total"], "按总分降序")
    ck("不构成下单指令" in out["disclaimer"], "带免责声明")
    blob = repr(out)
    ck("高胜率" not in blob, "输出里不出现「高胜率」这种没有数字的说法")
    ck(out["win_rate"]["status"] == "pending", "没回测 -> 胜率字段是 pending")


# ---------------- 编排层（假 deps） ----------------

def test_collect_with_fake_deps():
    deps = {
        "watchlist": lambda: [{"code": "000158", "name": "常山北明"},
                               {"code": "600519", "name": "贵州茅台"}],
        "quotes": lambda codes: {c: {"price": 10.0, "change_pct": 0.5,
                                     "updated_at": "2026-12-11 15:00:00"} for c in codes},
        "fundamentals": lambda codes: {c: {"profit_ok": True, "pe": 15.0, "pb": 1.1,
                                           "div_yield": 2.0, "report_date": "2026-09-30"}
                                       for c in codes},
        "ma": lambda codes: {c: {"ma5": 10.2, "ma10": 10.1, "ma20": 10.0, "ma60": 9.5}
                             for c in codes},
        "boards": lambda codes: {c: {"boards": [{"code": "BK0001"}]} for c in codes},
        "sector_health": lambda: {"as_of": "2026-12-11", "stale_days": 0, "healthy": True},
        "sector_scores": lambda: {"BK0001": {"name": "半导体", "score": 70}},
        "factor": lambda: {"as_of": "2026-12-11",
                           "codes": {"000158": {"composite": 0.3, "confidence": "medium",
                                                "n_used": 5, "as_of": "2026-12-11"}}},
        "market_temp": lambda: {"temp": 43.5, "band": {"key": "mid", "label": "常态"},
                                "as_of": "2026-12-11"},
        "news": lambda codes, days: {"000158": [{"title": "政策支持算力", "source": "sina",
                                                 "publish_time": "2026-12-10", "url": "u",
                                                 "sentiment": "pos"}]},
        "candidates": lambda limit: [{"code": "000158", "name": "常山北明",
                                      "score": 9.0, "evidence": []}],
        "trade_wins": lambda: {},
        "holdings": lambda: [{"code": "000158", "name": "常山北明", "net_shares": 100,
                              "market_value_cny": 1000.0, "pnl_pct": -20.0}],
        "risk_conf": lambda: {},
        "backtest": lambda: None,
    }
    out = SP.scan(deps, SP.conf_of(None))
    ck(out["ok"] is True, "scan 成功")
    ck(len(out["candidates"]) == 2, "两只票")
    c158 = [c for c in out["candidates"] if c["code"] == "000158"][0]
    ck(c158["action"] == "avoid", "浮亏 20% -> R2 拦截，不建议买")
    ck(any(g["rule"] == "R2" for g in c158["gates"]), "闸门写明 R2")
    ck("不构成下单指令" in out["disclaimer"], "带免责声明")


def test_collect_degrades_when_source_fails():
    def boom():
        raise RuntimeError("源挂了")
    deps = {"watchlist": lambda: [{"code": "000158", "name": "X"}],
            "sector_health": boom}
    ctx = SP.collect(deps, SP.conf_of(None))
    ck(ctx.get("sector") in (None, {}), "数据源抛错不会让整轮崩")
    out = SP.build_result(ctx, SP.conf_of(None))
    ck(out["ok"] is True, "源挂掉也能出结果")


# ---------------- 系统性缺失 / 置信度 ----------------

def test_systemic_missing():
    """**所有**票都缺的分项 = 系统性缺失（数据源挂了），不是个股问题。

    要点：它要（1）从置信度分母里剔除，（2）在 data_health 里写明，
    （3）不能把整池压死 —— 否则板块一停更，全池没人拿得到「买」。
    """
    def mk(code):
        return {"name": code,
                "fund": {"profit_ok": True, "pe": 20.0, "report_date": "2026-09-30"},
                "ma": {"ma5": 10.2, "ma10": 10.1, "ma20": 10.0, "ma60": 9.5},
                "boards": [], "factor": {}, "policy": {"news": [], "evidence": []},
                "trade_win": {}}
    ctx = ctx_of(codes={"A": mk("A"), "B": mk("B")}, universe=["A", "B"])
    out = SP.build_result(ctx, SP.conf_of(None))
    dh = out["data_health"]
    ck("sector" in (dh.get("systemic_missing") or []),
       "所有票都缺板块 -> 标为系统性缺失")
    ck("板块轮动" in (dh.get("systemic_note") or ""), "系统性缺失写明是哪个分项")
    ck(out["candidates"][0]["confidence"] > 0.4,
       "系统性缺失不把整池压死（置信度仍可用）")
    # 只缺一个分项（个股缺失）时，置信度必须低于系统性缺失的情形
    ctx2 = ctx_of(codes={"A": mk("A"), "B": mk("B")}, universe=["A", "B"])
    ctx2["codes"]["A"]["boards"] = [{"code": "BK1"}]
    ctx2["sector_scores"] = {"BK1": {"name": "半导体", "score": 80}}
    out2 = SP.build_result(ctx2, SP.conf_of(None))
    sys2 = out2["data_health"].get("systemic_missing") or []
    ck("sector" not in sys2,
       "只有一只票缺板块 -> 板块不算系统性缺失")
    conf = {c["code"]: c["confidence"] for c in out2["candidates"]}
    ck(conf.get("A", 0) > conf.get("B", 0),
       "有板块的票置信度高于没板块的票（个股缺失照扣）")
    sysconf = {c["code"]: c["confidence"] for c in out["candidates"]}
    ck(len(set(sysconf.values())) == 1,
       "系统性缺失时整池同样扣分（不因个股而异）")


def test_min_confidence_config():
    c = SP.conf_of({"min_confidence": 0.9})
    d = SP.decide(95.0, 0.5, [], False, c)
    ck(d["action"] == "watch", "置信度门槛走配置（0.9 -> 买降级为观望）")
    ck(any("置信度" in r for r in d["reasons"]), "降级原因写明")


def test_backtest_benchmark():
    """回测必须带**同口径**基准（池内等权），否则「收益 +148%」没有参照系。"""
    prices = {}
    picks = []
    for i in range(40):
        code = "0001%02d" % i
        ser = {"2026-01-05": 10.0}
        for j in range(1, 25):
            ser["2026-01-%02d" % (5 + j)] = 10.0 if j <= 4 else 11.0
        prices[code] = ser
        picks.append({"date": "2026-01-05", "code": code})
    # 池里再放 40 只不涨的（模拟基准拖累）
    for i in range(40):
        code = "9999%02d" % i
        ser = {"2026-01-05": 10.0}
        for j in range(1, 25):
            ser["2026-01-%02d" % (5 + j)] = 10.0
        prices[code] = ser
    bt = SP.backtest_score(picks, prices, SP.conf_of(None))
    ck("benchmark" in bt, "回测输出带基准")
    ck(bt["excess_pct"] is not None, "带超额收益")
    ck(bt["excess_pct"] > 0, "选的票跑赢池内等权平均")
    ck("信号质量" in (bt.get("curve_note") or ""),
       "曲线口径写明是信号质量指标、不是真实组合收益")


def test_deps_contract():
    """app.py 的 _picker_deps 返回的键，必须与 stock_picker.collect 需要的键完全一致。

    用 AST 解析（**不 import app** —— import 会连库建表并拉起守护线程）。
    """
    import ast
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_picker_deps":
            fn = node
            break
    ck(fn is not None, "app.py 里有 _picker_deps")
    keys = set()
    if fn is not None:
        # 只看**函数体顶层**的 return —— 里面嵌套的闭包各有各的 return，
        # 用 ast.walk 会把它们的字典键也算进来。
        for stmt in fn.body:
            if isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.Dict):
                for k in stmt.value.keys:
                    if isinstance(k, ast.Constant) and isinstance(k.value, str):
                        keys.add(k.value)
    expected = {"watchlist", "quotes", "fundamentals", "ma", "boards", "sector_health",
                "sector_scores", "factor", "market_temp", "news", "candidates",
                "trade_wins", "holdings", "risk_conf", "backtest"}
    ck(keys == expected,
       "deps 键与模块契约一致（差一个键就红）：多=%s 少=%s"
       % (sorted(keys - expected), sorted(expected - keys)))
    mod_src = (ROOT / "stock_picker.py").read_text(encoding="utf-8")
    used = set(re.findall(r'_safe\("(\w+)"', mod_src))
    used |= set(re.findall(r'deps\.get\("(\w+)"\)', mod_src))
    ck(used <= expected, "模块只依赖契约里的键（多出 %s）" % sorted(used - expected))

# ---------------- 源码级接线断言 ----------------

def test_wiring():
    src = (ROOT / "stock_picker.py").read_text(encoding="utf-8")
    ck(not re.search(r"^\s*(import\s+app\b|from\s+app\s+import)", src, re.M),
       "纯计算模块不 import app（app 一 import 就连库建表）")
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    ck("/api/stock-picker/scan" in app, "app.py 有选股扫描端点")
    ck("/api/stock-picker/backtest" in app, "app.py 有回测端点")
    ck("stock_picker" in app, "app.py 接了 stock_picker 模块")
    cs = (ROOT / "config_schema.py").read_text(encoding="utf-8")
    ck('"stock_picker"' in cs, "config_schema 有 stock_picker 段")
    ck("buy_score" in cs, "买入线阈值由后端下发")
    idx = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    ck("stock-picker" in idx, "页面有选股卡片")
    ck("不构成下单指令" in idx, "页面写明仅供建议不构成下单指令")
    ex = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    ck("stock_picker:" in ex, "config.example.yaml 有 stock_picker 段")
    ck("import hk_sector" in app, "app.py 接了 hk_sector 模块（港股板块分）")
    ck("/api/hk-sector/boards" in app, "app.py 有港股板块端点")
    ck("sa_hk_kline" in app, "app.py 回测读 sa_hk_kline（港股进回测池）")
    ck('"hk_sector"' in cs, "config_schema 有 hk_sector 段")


# ---------------- 港股：回测分市场 ----------------

def _mk_prices(codes, n_days=120, step=0.1, base=10.0):
    import datetime as _dt
    days = [(_dt.date(2026, 1, 1) + _dt.timedelta(days=i)).isoformat()
            for i in range(n_days)]
    out = {}
    for i, c in enumerate(codes):
        out[c] = {d: round(base + step * (j + 1) + i * 0.01, 4)
                  for j, d in enumerate(days)}
    return out


def test_backtest_split_markets():
    """A 股「动量+低PE」与港股「纯动量」**分市场报**，混在一起的数字只作参考。"""
    conf = SP.conf_of({"min_trades_for_rate": 1, "backtest_top_n": 3,
                       "momentum_days": 60, "hold_days": 10, "cost_bps": 30})
    a_codes = ["%06d" % (600000 + i) for i in range(12)]
    hk_codes = ["%05d" % (1000 + i) for i in range(12)]
    pa = _mk_prices(a_codes, step=0.1)          # 涨
    ph = _mk_prices(hk_codes, step=-0.1)         # 跌
    vals = {c: {d: 10.0 + i for d in pa[c]} for i, c in enumerate(a_codes)}
    picks_a = SP.build_historical_picks(pa, vals, conf)
    picks_hk = SP.build_historical_picks(ph, {}, conf)
    ck(len(picks_a) > 0, "A 股选出票了")
    ck(len(picks_hk) > 0, "港股选出票了")
    ck(all(p["market"] == "hk" for p in picks_hk), "港股 pick 标了 market=hk")
    ck(all(p["has_valuation"] for p in picks_a), "A 股 pick 用上了估值")
    ck(not any(p["has_valuation"] for p in picks_hk),
       "港股 pick **没有**估值（库里 sa_stock_valuation 只有 A 股）")
    prices = dict(pa)
    prices.update(ph)
    bt = SP.backtest_score(picks_a + picks_hk, prices, conf)
    ck("a" in bt["by_market"] and "hk" in bt["by_market"], "分市场统计出来了")
    ck(bt["by_market"]["a"]["win_rate"] == 100.0, "A 股（涨）分市场胜率 100%")
    ck(bt["by_market"]["hk"]["win_rate"] == 0.0, "港股（跌）分市场胜率 0%")
    ck("仅动量" in bt["by_market"]["hk"]["rule"], "港股规则写明仅动量（无历史估值）")
    ck("低PE" in bt["by_market"]["a"]["rule"], "A 股规则写明动量+低PE")
    ck(bt["mixed_rule"] is True, "两套规则 -> 标记 mixed_rule（整体数字只作参考）")


def test_backtest_market_benchmark():
    """基准也**分市场各算一份**（A 股池与港股池不是同一把尺子）。"""
    conf = SP.conf_of({"min_trades_for_rate": 1, "backtest_top_n": 3,
                       "momentum_days": 60, "hold_days": 10})
    a_codes = ["%06d" % (600000 + i) for i in range(12)]
    hk_codes = ["%05d" % (1000 + i) for i in range(12)]
    pa = _mk_prices(a_codes, step=0.1)
    ph = _mk_prices(hk_codes, step=-0.1)
    picks_a = SP.build_historical_picks(pa, {}, conf)
    picks_hk = SP.build_historical_picks(ph, {}, conf)
    prices = dict(pa)
    prices.update(ph)
    bt = SP.backtest_score(picks_a + picks_hk, prices, conf)
    bm = bt["benchmark"]["by_market"]
    ck("a" in bm and "hk" in bm, "基准分市场")
    ck(bm["a"]["n_codes"] == 12 and bm["hk"]["n_codes"] == 12,
       "两个市场各用自己的池子算基准")
    ck(bm["a"]["total_return_pct"] > bm["hk"]["total_return_pct"],
       "A 股基准（涨）跑赢港股基准（跌）")


# ---------------- 港股：板块分项 ----------------

def test_sector_hk_board():
    """港股板块分：来源、as_of、口径说明都要对。"""
    ctx = ctx_of(
        codes={"01816": {"boards": [{"code": "HK21", "name": "公用事业"}]}},
        sector_scores={"HK21": {"code": "HK21", "name": "公用事业", "score": 72.0,
                                 "kind": "industry", "market": "hk",
                                 "note": "港股口径：涨幅40+量能30+动量10"}},
        sector={"as_of": "2026-12-11", "stale_days": 0, "stale": False,
                "hk": {"as_of": "2026-12-14", "stale_days": 0, "stale": False}})
    r = SP.score_sector("01816", ctx, SP.conf_of(None))
    ck(r["score"] == 72.0, "港股板块分直接可用")
    ck(r["source"] == "sa_hk_kline 自算板块指数", "来源写明是自算的港股板块指数")
    ck("港股口径" in r["detail"], "detail 里带港股口径说明")
    ck(r["as_of"] == "2026-12-14", "as_of 取港股日线日期（不是 A 股板块快照日期）")


def test_sector_hk_index_skipped():
    """港股通(沪/深) 是成分指数不是板块，用它打分等于没打分。"""
    ctx = ctx_of(
        codes={"01816": {"boards": [{"code": "HK32", "name": "港股通(深)"}]}},
        sector_scores={"HK32": {"code": "HK32", "name": "港股通(深)", "score": 90.0,
                                "kind": "index"}})
    r = SP.score_sector("01816", ctx, SP.conf_of(None))
    ck(r["score"] is None, "港股通不参与打分")
    ck(r["status"] == "missing", "没有别的板块时该项标 missing（不是 0 分）")


def test_sector_hk_stale():
    """港股日线过期 -> 板块分降级，并写明过期天数。"""
    ctx = ctx_of(
        codes={"01816": {"boards": [{"code": "HK21"}]}},
        sector_scores={"HK21": {"code": "HK21", "name": "公用事业", "score": 80.0,
                                 "kind": "industry"}},
        sector={"as_of": "2026-12-11", "stale_days": 0, "stale": False,
                "hk": {"as_of": "2026-12-05", "stale_days": 10, "stale": True}})
    r = SP.score_sector("01816", ctx, SP.conf_of(None))
    ck(r["status"] == "degraded", "港股日线过期 -> 板块分降级")
    ck(r["score"] == 40.0, "降级后按 degraded_factor 0.5 折算")
    ck("10 天" in r["detail"], "detail 写明过期天数")


def test_win_rate_note_markets():
    """口径纪律：分市场报；样本不足的市场不给数字；混合规则要写明。"""
    bt = {"status": "ok", "win_rate": 55.0, "n_trades": 40,
          "win_rate_definition": "盈利卖出笔数 / 总卖出笔数",
          "hold_days": 10, "cost_bps": 30, "sample_range": "2026-01-01 ~ 2026-06-30",
          "mixed_rule": True,
          "by_market": {"a": {"label": "A股", "n_trades": 30, "win_rate": 60.0,
                              "rule": "动量 60 日 + 截面低PE"},
                        "hk": {"label": "港股", "n_trades": 10, "win_rate": None,
                               "rule": "仅动量 60 日"}}}
    n = SP.win_rate_note(bt)
    ck("分市场" in n["note"], "note 里分市场报")
    ck("选股规则不同" in n["note"], "混合口径时写明整体数字只作参考")
    ck("样本不足" in n["note"], "样本不足的市场只写样本不足，不给数字")
    ck(n["by_market"]["hk"]["win_rate"] is None, "样本不足的市场没有胜率数字")


# ---------------- 市场规则闸门 ----------------

def test_market_rule_gate_unit():
    """某市场这条规则实测是负期望 -> 拦「买」；**没有证据不拦**。"""
    conf = SP.conf_of(None)
    ctx = ctx_of(backtest={"by_market": {
        "a": {"label": "A股", "n_trades": 90, "win_rate": 56.67, "rule": "动量60日+低PE"},
        "hk": {"label": "港股", "n_trades": 55, "win_rate": 34.55, "rule": "仅动量60日"}}})
    g = SP._market_rule_gate("01816", ctx, conf)
    ck(g.get("block") is True, "港股胜率 34.55% < 门槛 50 -> 拦")
    ck("负期望" in (g.get("why") or ""), "理由写明是负期望")
    ck(SP._market_rule_gate("600519", ctx, conf).get("block") is None,
       "A 股 56.67% 不拦")
    ctx2 = ctx_of(backtest={"by_market": {
        "hk": {"label": "港股", "n_trades": 10, "win_rate": None, "status": "insufficient"}}})
    ck(SP._market_rule_gate("01816", ctx2, conf).get("block") is None,
       "样本不足 -> 不拦（没有证据 ≠ 负证据）")
    ck(SP._market_rule_gate("01816", ctx_of(backtest=None), conf).get("block") is None,
       "没回测 -> 不拦")
    ck(SP._market_rule_gate("01816", ctx, SP.conf_of({"market_rule_gate": False})).get("block") is None,
       "闸门可关（配置项）")
    s = SP._market_rule_summary(ctx, conf)
    ck(s["markets"]["hk"]["gated"] is True and s["markets"]["a"]["gated"] is False,
       "摘要标记哪个市场被拦")
    ck(s["markets"]["hk"]["win_rate"] == 34.55, "摘要有分市场胜率数字")
    ck(s["markets"]["hk"]["rule"], "摘要带规则口径")


def test_market_rule_gate_integration():
    """闸门开着时，港股候选拿不到「买」建议。"""
    deps = {
        "watchlist": lambda: [{"code": "01816", "name": "中广核电力"}],
        "quotes": lambda codes: {c: {"price": 3.0, "change_pct": 1.0,
                                     "updated_at": "2026-12-14 15:00:00"} for c in codes},
        "fundamentals": lambda codes: {c: {"profit_ok": True, "pe": 15.0, "pb": 1.1,
                                           "div_yield": 2.0, "report_date": "2026-09-30"}
                                       for c in codes},
        "ma": lambda codes: {c: {"ma5": 3.1, "ma10": 3.0, "ma20": 2.9, "ma60": 2.5}
                             for c in codes},
        "boards": lambda codes: {c: {"boards": [{"code": "HK21"}]} for c in codes},
        "sector_health": lambda: {"as_of": "2026-12-14", "stale_days": 0, "healthy": True,
                                  "hk": {"as_of": "2026-12-14", "stale_days": 0, "stale": False}},
        "sector_scores": lambda: {"HK21": {"name": "公用事业", "score": 75.0,
                                           "kind": "industry"}},
        "factor": lambda: {"as_of": "2026-12-14",
                           "codes": {"01816": {"composite": 0.4, "confidence": "medium",
                                                "n_used": 6, "as_of": "2026-12-14"}}},
        "market_temp": lambda: {"temp": 43.5, "band": {"key": "mid", "label": "常态"},
                                "as_of": "2026-12-14"},
        "news": lambda codes, days: {
            "01816": [{"title": "政策支持核电", "source": "sina",
                       "publish_time": "2026-12-13", "url": "u", "sentiment": "pos"}]},
        "candidates": lambda limit: [{"code": "01816", "name": "中广核电力",
                                      "score": 9.0, "evidence": []}],
        "trade_wins": lambda: {},
        "holdings": lambda: [],
        "risk_conf": lambda: {},
        "backtest": lambda: {"status": "ok", "win_rate": 34.55, "n_trades": 55,
                              "by_market": {
                                  "hk": {"label": "港股", "n_trades": 55, "win_rate": 34.55,
                                         "rule": "仅动量 60 日（无历史估值）"},
                                  "a": {"label": "A股", "n_trades": 90, "win_rate": 56.67,
                                        "rule": "动量 60 日 + 截面低PE"}}},
    }
    out = SP.scan(deps, SP.conf_of(None))
    c = out["candidates"][0]
    ck(c["action"] != "buy", "闸门开着时港股候选拿不到「买」")
    ck(out["market_rule"]["markets"]["hk"]["gated"] is True, "摘要标记港股被闸门拦")
    ck(out["market_rule"]["markets"]["a"]["gated"] is False, "A 股没被拦")
    out_off = SP.scan(deps, SP.conf_of({"market_rule_gate": False}))
    ck(out_off["market_rule"]["markets"]["hk"]["gated"] is False, "闸门关掉后不标记")


def main():
    print("=== stock_picker 离线测试 ===")
    for fn in [test_conf, test_evidence_missing, test_evidence_win_rate_insufficient,
               test_evidence_win_rate_ok, test_evidence_factor, test_evidence_factor_low_conf,
               test_policy_missing, test_policy_hit, test_policy_negative,
               test_sector_missing, test_sector_ok, test_sector_stale_degraded,
               test_fundamental_loss, test_fundamental_missing, test_fundamental_partial,
               test_technical_missing, test_technical_bull,
               test_technical_numeric_volume, test_build_result_holdings_none,
               test_combine_missing_not_penalized, test_combine_all_missing,
               test_combine_degraded_penalty,
               test_gate_r2, test_gate_r1, test_gate_cold_market,
               test_gate_hot_market, test_gate_theme,
               test_decide_buy, test_decide_buy_held, test_decide_blocked,
               test_decide_low_confidence, test_decide_low_score,
               test_combine_reports_missing_weight, test_decide_missing_weight_gate,
               test_build_result_missing_sector_no_buy,
               test_backtest_insufficient, test_backtest_win_rate, test_backtest_cost_flips_win,
               test_win_rate_note, test_build_result,
               test_systemic_missing, test_min_confidence_config,
               test_backtest_benchmark, test_deps_contract,
               test_collect_with_fake_deps, test_collect_degrades_when_source_fails,
               test_backtest_split_markets, test_backtest_market_benchmark,
               test_sector_hk_board, test_sector_hk_index_skipped,
               test_sector_hk_stale, test_win_rate_note_markets,
               test_market_rule_gate_unit, test_market_rule_gate_integration,
               test_wiring]:
        try:
            fn()
        except Exception as exc:
            ck(False, f"{fn.__name__} 抛异常: {type(exc).__name__}: {exc}")
    print(f"\n=== {N - len(FAILS)}/{N} 通过 ===")
    if FAILS:
        print("失败：")
        for f in FAILS:
            print("  - " + f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
