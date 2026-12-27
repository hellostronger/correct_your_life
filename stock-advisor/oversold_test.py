# -*- coding: utf-8 -*-
"""超跌三维度判定的离线回归（2026-12-27 用户口径）。

钉死八条口径：

1. **超跌不是只看清仓价**：D1 自身跌幅 + D2 同行相对 + D3 自身估值，
   成立规则 = D1 成立 且（D2 或 D3 至少一个成立）。
2. **「跌得多」≠「跌到位」**：同行一起腰斩时，dd20 一样惨但不算个股错杀。
3. **回撤是「现价 vs 窗口最高价」**，不是「窗口内出现过的最大回撤」——
   后者会让「涨了 50% 还报超跌」（2026-12-27 实测踩到，已修）。
4. **同行样本太少判不了**（不硬判、不当中性分）。
5. **估值维度缺历史就判不了**：不够条数就明说「判不了」，不当 0 分。
6. **亏损股的 PE 是负数 = 不适用**，主指标改用 PS（不是当 0 分）。
7. **数据缺失要能被看见**（data_missing / data_ok），不能静默。
8. **弱提醒档三道闸缺一不可**：超跌 + 政策环境 + 止跌。

跑法：python oversold_test.py
"""

from __future__ import annotations

import oversold as OS
import reentry_watch as RW

FAILED: list = []
COUNT = 0


def ck(cond, msg):
    global COUNT
    COUNT += 1
    if not cond:
        FAILED.append(msg)
        print("  FAIL: %s" % msg)


def near(a, b, tol=1e-6):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


# ---------------- 1. 序列工具 ----------------

ck(near(OS.series_pct_change([100.0, 90.0], 1), -10.0), "1日涨跌幅算错")
ck(OS.series_pct_change([100.0], 1) is None, "只有 1 个点不该给出涨跌幅")
ck(OS.series_pct_change([100.0, 90.0], 5) is None, "窗口不够长该返回 None（不猜）")
ck(near(OS.series_drawdown([100.0, 80.0, 90.0], 20), -10.0),
   "回撤应取现价相对窗口最高价 = 90/100-1")
ck(OS.series_drawdown([100.0], 20) is None, "只有 1 个点不该给出回撤")

# 🔴 回归：涨回来之后回撤必须跟着修复（不能一直卡在旧坑里）
_ser = [100.0, 80.0, 90.0]
ck(near(OS.series_drawdown(_ser, 20), -10.0),
   "回撤口径 = 现价 vs 窗口最高价（涨回来要修复）")
ck(near(OS.series_drawdown([100.0, 80.0, 120.0], 20), 0.0),
   "创新高时回撤 = 0")

ck(near(OS.percentile_rank(1.0, [1.0, 2.0, 3.0, 4.0]), 0.0),
   "最小值分位 = 0")
ck(near(OS.percentile_rank(4.0, [1.0, 2.0, 3.0, 4.0]), 100.0),
   "最大值分位 = 100")
ck(OS.percentile_rank(1.0, [1.0]) is None, "样本只有 1 个不该给分位")
ck(near(OS.percentile_rank(2.5, [1.0, 2.0, 3.0, 4.0]), 50.0),
   "中位分位 = 50")

# ---------------- 2. D1 自身跌幅 ----------------

_d1 = OS.evaluate_self_drop(93.95, 116.7482, [119.0, 110.0, 100.0, 93.95])
ck(_d1["ok"], "D1：比清仓价低 19.5% + 回撤够深 ⇒ 成立")
ck(near(_d1["detail"]["vs_clear_pct"], -19.53, 0.05), "D1 vs_clear 算错")
ck(_d1["data_ok"], "D1 有清仓价 ⇒ data_ok")

_d1b = OS.evaluate_self_drop(120.0, 116.7482, [119.0, 110.0, 100.0, 93.95])
ck(not _d1b["ok"], "D1：价格高于清仓价 ⇒ 不成立")

_d1c = OS.evaluate_self_drop(0, 0, [])
ck((not _d1c["ok"]) and (not _d1c["data_ok"]),
   "D1：没价没清仓价 ⇒ 判不了（不是中性）")

# ---------------- 3. D2 同行相对 ----------------

_peers = [-20.0, -15.0, -12.0, -10.0, -8.0, -5.0, 0.0, 3.0]
_d2 = OS.evaluate_peer_relative(-45.0, _peers)
ck(_d2["ok"], "D2：比同行中位数多跌 ⇒ 成立")
ck(_d2["detail"]["rank_pct"] is not None, "D2 要给横截面分位")
ck(_d2["detail"]["peer_count"] == 8, "D2 同行样本数要记下来")

_d2b = OS.evaluate_peer_relative(-9.0, _peers)
ck(not _d2b["ok"], "D2：只比同行差一点点 ⇒ 不成立")

_d2c = OS.evaluate_peer_relative(-45.0, [-20.0, -15.0])
ck((not _d2c["ok"]) and (not _d2c["data_ok"]),
   "D2：同行样本不足 min_peers ⇒ 判不了（不硬判）")

_d2d = OS.evaluate_peer_relative(-45.0, [-20.0] * 8)
ck(_d2d["data_ok"], "D2：样本够 ⇒ data_ok")
ck(_d2d["detail"]["board_down"], "D2：同行整体也在跌 ⇒ board_down 要标出来")

# ---------------- 4. D3 自身估值 ----------------

ck(OS.pick_valuation_metric({"pe": 13.0, "pb": 2.0, "ps": 5.0})[0] == "pe",
   "盈利股主指标 = PE")
ck(OS.pick_valuation_metric({"pe": -6.3, "pb": 8.6, "ps": 29.0})[0] == "ps",
   "亏损股（PE 为负不适用）主指标 = PS")
ck(OS.pick_valuation_metric({"pe": -6.3, "pb": 8.6})[0] == "pb",
   "亏损股没有 PS 时退回 PB")

_hist = {"ps": list(range(10, 110))}          # 100 条历史
_d3 = OS.evaluate_valuation({"pe": -6.3, "ps": 12.0}, _hist, {})
ck(_d3["ok"], "D3：PS 在自身历史里处于低分位 ⇒ 成立")
ck(_d3["detail"]["metric"] == "ps", "D3 要记录用的主指标")
ck(near(_d3["detail"]["own_pct"], 2.3, 0.6), "D3 自身分位算错（12 在 10~110 里）")

_d3b = OS.evaluate_valuation({"pe": -6.3, "ps": 12.0}, {"ps": [10.0]}, {})
ck((not _d3b["ok"]) and (not _d3b["data_ok"]),
   "D3：历史不够条数 ⇒ 判不了（不当 0 分）")

_d3c = OS.evaluate_valuation({"pe": -6.3, "ps": 12.0}, _hist,
                             {"00700": {"ps": 50.0}, "00941": {"ps": 40.0}})
ck(_d3c["data_ok"], "D3：自身历史够 ⇒ data_ok")

# ---------------- 5. 汇总规则 ----------------

# 21 个点（窗口 20 天要够长，否则「同行相对」这一维取不到窗口涨跌幅）
_down = [119.0 - 25.05 * i / 20.0 for i in range(21)]
_res = OS.evaluate(93.95, 116.7482, _down,
                   [-45.0, -20.0, -15.0, -12.0, -10.0, -8.0, 0.0, 3.0],
                   {"pe": -6.3, "ps": 12.0}, _hist, {})
ck(_res["ok"], "汇总：D1 + D2 ⇒ 超跌成立")
ck(_res["score"] == 100, "汇总：三维度都成立 ⇒ 100 分（实得 %s）" % _res["score"])

_res2 = OS.evaluate(93.95, 116.7482, _down,
                    [-30.0, -28.0, -26.0, -25.0, -24.0, -23.0, -22.0, -15.0],
                    {"pe": -6.3, "ps": 12.0}, _hist, {})
ck(_res2["ok"], "汇总：D1 + D3 ⇒ 超跌成立")
ck(_res2["score"] == 65, "汇总：D1 + D3 = 65 分（实得 %s）" % _res2["score"])

_res3 = OS.evaluate(93.95, 116.7482, _down,
                    [-30.0, -28.0, -26.0, -25.0, -24.0, -23.0, -22.0, -15.0],
                    {"pe": -6.3, "ps": 12.0}, {"ps": [10.0]}, {})
ck(not _res3["ok"], "汇总：D2/D3 都不成立 ⇒ 超跌不成立")
ck("peer_relative" in _res3["data_missing"] or
   "valuation" in _res3["data_missing"],
   "汇总：数据不足的维度要能被看见")

# 同行一起腰斩：自身 dd 一样惨，但 D2 不成立（不是个股错杀）
_res4 = OS.evaluate(93.95, 116.7482, _down,
                    [-46.0, -45.0, -44.0, -43.0, -42.0, -41.0, -40.0, -39.0],
                    {"pe": -6.3, "ps": 12.0}, {"ps": [10.0]}, {})
ck(not _res4["ok"],
   "汇总：同行一起跌 ⇒ 不算个股错杀（D2 不成立且 D3 判不了）")

ck("超跌" in OS.format_brief(_res), "format_brief 要写明超跌结论")

# ---------------- 6. 弱提醒档三道闸 ----------------

_hit, _why = RW.eval_weak_opportunity({"status": "active"}, "avoid",
                                      True, "超跌成立", True, "止跌成立",
                                      True, "政策87条")
ck(_hit, "弱提醒档：超跌+政策+止跌都成立 ⇒ 命中")
ck("不背书" in _why, "弱提醒档：说明里要写明不背书")

_hit2, _ = RW.eval_weak_opportunity({"status": "active"}, "avoid",
                                    False, "超跌没成立", True, "止跌成立",
                                    True, "政策87条")
ck(not _hit2, "弱提醒档：超跌不成立 ⇒ 不命中")

_hit3, _ = RW.eval_weak_opportunity({"status": "active"}, "avoid",
                                    True, "超跌成立", False, "没止跌",
                                    True, "政策87条")
ck(not _hit3, "弱提醒档：没止跌 ⇒ 不命中")

_hit4, _ = RW.eval_weak_opportunity({"status": "active"}, "avoid",
                                    True, "超跌成立", True, "止跌成立",
                                    False, "政策36条")
ck(not _hit4, "弱提醒档：政策环境没到线 ⇒ 不命中")

_hit5, _ = RW.eval_weak_opportunity({"status": "active"}, "buy",
                                    True, "超跌成立", True, "止跌成立",
                                    True, "政策87条")
ck(not _hit5, "弱提醒档：系统判可买 ⇒ 走主档，不走弱提醒")

_hit6, _ = RW.eval_weak_opportunity({"status": "triggered"}, "avoid",
                                    True, "超跌成立", True, "止跌成立",
                                    True, "政策87条")
ck(not _hit6, "弱提醒档：监控不 active ⇒ 不命中")

# ---------------- 7. 文案 ----------------

_msg = RW.build_message({"code": "00100", "name": "MINIMAX-W",
                         "clear_price": 116.7482, "clear_date": "2026-11-18"},
                        price=93.95, weak=True,
                        oversold={"why": "超跌成立"},
                        policy_env={"why": "近5日稳市政策原文 87 条"},
                        verdict={"action": "avoid", "total": 30.0})
ck("系统不看好" in _msg, "弱提醒文案：标题要写明系统不看好")
ck("不建议买" in _msg, "弱提醒文案：要写明系统判断是不建议买")
ck("跌到位" in _msg, "弱提醒文案：要写明这只是跌到位")
ck("不是下单指令" in _msg, "弱提醒文案：必须写明不是下单指令")

_msg2 = RW.build_message({"code": "00100", "name": "MINIMAX-W"},
                         price=93.95, verdict={"action": "buy"})
ck("系统判断可以接回" in _msg2, "主档文案：仍是系统判断可以接回")
ck("系统不看好" not in _msg2, "主档文案：不该出现系统不看好")



# ---------------- 8. 周期顶部否决（2026-12-28 用户拍板阈值 85%）----------------

# 净利冲到自身历史最高 ⇒ 周期顶部

_profit_top = [("2026-01-%02d" % (i + 1), 100.0 + i) for i in range(40)]

_profit_top[-1] = ("2026-03-01", 1000.0)

_cyc = OS.evaluate_cycle_peak(_profit_top)

ck(_cyc["ok"], "周期顶部：净利在历史最高分位 ⇒ 判定为周期顶部")

ck(_cyc["data_ok"], "周期顶部：样本够 ⇒ data_ok")

# 净利回落到中低位 ⇒ 不构成周期顶部

_profit_mid = [("2026-01-%02d" % (i + 1), 100.0 + i) for i in range(39)]

_profit_mid.append(("2026-03-01", 105.0))

_cyc2 = OS.evaluate_cycle_peak(_profit_mid)

ck((not _cyc2["ok"]) and _cyc2["data_ok"], "周期顶部：净利不在高位 ⇒ 不否决")

# 样本不足 ⇒ 判不了且不否决（缺数据 ≠ 中性分）

_cyc3 = OS.evaluate_cycle_peak([("2026-01-01", 100.0), ("2026-01-02", 120.0)])

ck((not _cyc3["ok"]) and (not _cyc3["data_ok"]),

   "周期顶部：盈利样本不足 ⇒ 判不了（不否决）")

# 否决生效：D1/D2/D3 原本都成立，但周期顶部 ⇒ 超跌不成立

_res5 = OS.evaluate(93.95, 116.7482, _down,

                    [-45.0, -20.0, -15.0, -12.0, -10.0, -8.0, 0.0, 3.0],

                    {"pe": -6.3, "ps": 12.0}, _hist, {},

                    cycle_peak=_cyc)

ck(not _res5["ok"], "周期顶部否决：低估值是分母撑的 ⇒ 超跌不成立")

ck(_res5["score"] == 40, "周期顶部否决：只剩 D1 的 40 分（实得 %s）" % _res5["score"])

ck("周期顶部" in _res5["why"], "周期顶部否决：结论里要写明周期顶部")

ck(bool(_res5.get("cycle_peak")), "周期顶部否决：结果要带 cycle_peak")

# 不否决时维持原判定

_res6 = OS.evaluate(93.95, 116.7482, _down,

                    [-45.0, -20.0, -15.0, -12.0, -10.0, -8.0, 0.0, 3.0],

                    {"pe": -6.3, "ps": 12.0}, _hist, {},

                    cycle_peak=_cyc2)

ck(_res6["ok"], "不在周期顶部 ⇒ 超跌照旧成立")

ck(_res6["score"] == 100, "不在周期顶部 ⇒ 三维度全成立 100 分（实得 %s）" % _res6["score"])

print("=" * 60)
print("超跌判定测试：%d 项，失败 %d" % (COUNT, len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - %s" % f)
    raise SystemExit(1)
print("全部通过")
