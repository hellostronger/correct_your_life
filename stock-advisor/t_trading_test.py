# -*- coding: utf-8 -*-
"""做T引擎（t_trading.py）离线回归测试。

为什么这份文件是"钱"的保险
--------------------------
做T引擎不是只读的：scan_once -> _execute_one -> PT._execute_decision 会**真实下单**。
它改坏的代价是真金白银（用户 2026-12-16：上一次推送把代码改坏，一天亏 1w）。
所以这里的断言不测"函数返回了东西"，而是钉在**会亏钱的口径**上：

  1. **门槛必须 ≥ 往返成本 × 安全倍数**
     门槛 == 成本 ⇒ 扣完双边费+滑点净收益恰好为零 —— 等于建议用户做一笔
     收益为零、却要承担"卖飞/接早"方向风险的交易（实测 00136 港股）。
  2. **方向判错 ⇒ 步骤反了 ⇒ 做反T**
     下行方向必须先确认止跌才接回；跌得更深**不能**绕过止跌确认。
  3. **只动机动仓，底仓不动**（A 股 T+1：当日买入当日不可卖）
  4. **次数上限 / 补回上限**（防"越跌越买"把机动仓打穿）
  5. **止损优先于做T**（app.py 里 scan_once 必须排在 check_stop_loss 之后）
  6. **拿不到行情就不给判据** —— 绝不臆造价格再据此下单

跑法：python stock-advisor/t_trading_test.py
纯离线：不连库、不联网、不下单。全部依赖靠注入。
"""
from __future__ import annotations

import ast
import math
import os
import re
import sys
from datetime import datetime, timedelta

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)

import t_trading as TT          # noqa: E402
import paper_trading as PT       # noqa: E402

N = 0
FAILS: list[str] = []


def ok(cond, label):
    """断言计数。全程收集失败，最后统一报告（不中断，方便一次看全问题）。"""
    global N
    N += 1
    if not cond:
        FAILS.append(label)
        print(f"  FAIL #{N}: {label}")
    return bool(cond)


def near(a, b, eps=1e-6):
    try:
        return abs(float(a) - float(b)) <= eps
    except (TypeError, ValueError):
        return False


# ---------------- 夹具 ----------------
def _bars(closes, vol=10000):
    """日 K 夹具：closes -> [{date, close, low, high, volume}]（日期升序）。"""
    out = []
    d0 = datetime(2026, 1, 1)
    for i, c in enumerate(closes):
        c = float(c)
        out.append({"date": (d0 + timedelta(days=i)).strftime("%Y-%m-%d"),
                    "close": c, "low": c * 0.99, "high": c * 1.01,
                    "volume": vol, "vol": vol})
    return out


def _intraday(closes, vwap=None):
    """分时夹具。closes 可以是数字，也可以直接给 dict（含 low/high）。"""
    bars = []
    for c in closes:
        if isinstance(c, dict):
            bars.append(dict(c))
            continue
        v = float(c)
        bars.append({"close": v, "low": v * 0.995, "high": v * 1.005,
                     "volume": 1000})
    if vwap is None:
        vwap = sum(float(b.get("close") or 0) for b in bars) / max(len(bars), 1)
    return {"bars": bars, "vwap": float(vwap), "source": "test"}


def _rising(n=8, base=10.0, step=0.1):
    """价量上移、低点不创新低 —— 止跌确认成立。"""
    return [{"close": base + step * i, "low": base + step * i - 0.05,
             "high": base + step * i + 0.05, "volume": 1000}
            for i in range(n)]


def _falling(n=8, base=10.0, step=-0.1):
    """一路创新低 —— 止跌确认不成立。"""
    return [{"close": base + step * i, "low": base + step * i - 0.05,
             "high": base + step * i + 0.05, "volume": 1000}
            for i in range(n)]


def _cfg(**over):
    """做T配置（只写要改的，其余走 T_DEFAULTS）。"""
    c = {"enabled": True, "t_ratio": 30, "min_edge_pct": 0.45,
         "slippage_bps": 5, "max_t_per_day": 4, "max_refill_bearish": 2,
         "refill_max_per_day": 1, "safety_mult": 2.0}
    c.update(over)
    return c


def _anchors(anchor=10.0, now=11.0, edge=None, layer="L2_week"):
    e = edge if edge is not None else round((now / anchor - 1) * 100, 4)
    return {layer: {"anchor": anchor, "now": now, "edge_pct": e, "bars": 5}}


# ==================================================================
# 1) 配置归一 _conf
# ==================================================================
print("=== 1) _conf：嵌套段必须深合并（浅合并会静默丢阈值）===")
c = TT._conf(None)
ok(c["t_ratio"] == 30 and c["min_edge_pct"] == 0.45, "缺省配置用 T_DEFAULTS")
ok(c["enabled"] is False, "总量开关默认关（改了交易口径不能默认生效）")
ok(c["safety_mult"] == 2.0, "安全倍数默认 2")
ok(set(c["layers"]) == {"L1_intraday", "L2_week", "L3_month", "L4_year"},
   "四层周期齐全")

c = TT._conf({"layers": {"L2_week": {"days": 8, "min_gap_hours": 2}}})
ok(c["layers"]["L2_week"]["days"] == 8, "layers 覆盖生效")
ok(c["layers"]["L3_month"]["days"] == 20 and c["layers"]["L4_year"]["days"] == 60,
   "只写一层不影响其它层")

c = TT._conf({"trend_reduce": {"enabled": True}})
ok(c["trend_reduce"]["enabled"] is True, "trend_reduce.enabled 生效")
ok(c["trend_reduce"]["confirm_days"] == 2
   and c["trend_reduce"]["reduce_pct"] == 33
   and c["trend_reduce"]["lookback_days"] == 180,
   "trend_reduce 只写一个键时其余阈值不丢（深合并）")

c = TT._conf({"big_drop": {"min_dd_pct": 30}})
ok(c["big_drop"]["min_dd_pct"] == 30, "big_drop 覆盖生效")
ok(c["big_drop"]["cap_add_pct"] == 30 and c["big_drop"]["skip_star"] is True,
   "big_drop 其余键不丢（深合并）")

c = TT._conf({"t_ratio": "35"})
ok(c["t_ratio"] == "35", "原样透传（数值化交给调用点）")

# ==================================================================
# 2) 数值出口 fnum / fpx
# ==================================================================
print("=== 2) fnum / fpx：NaN/Inf/bool/None -> 破折号；价格 4 位小数 ===")
ok(TT.fnum(None) == "—", "None -> 破折号")
ok(TT.fnum(float("nan")) == "—", "NaN -> 破折号（'%.2f'%nan 会输出 'nan'）")
ok(TT.fnum(float("inf")) == "—", "+Inf -> 破折号")
ok(TT.fnum(float("-inf")) == "—", "-Inf -> 破折号")
ok(TT.fnum(True) == "—", "bool -> 破折号（True 不该显示成 1.00）")
ok(TT.fnum("12.5") == "—", "数字字符串 -> 破折号（不隐式转换）")
ok(TT.fnum(12.345) == "12.35" or TT.fnum(12.345) == "12.34",
   "float 正常格式化（%.2f）")
ok(TT.fnum(12.345, "%.1f") == "12.3", "自定义精度")
ok(TT.fpx(1.515) == "1.5150",
   "价格 4 位小数（1.515 不能拼成 1.52 —— 用户会挂错价）")
ok(TT.fpx(None) == "—", "fpx(None) -> 破折号")
ok(TT.fpx(float("nan")) == "—", "fpx(NaN) -> 破折号")

# ==================================================================
# 3) 成本模型：门槛必须高于成本（净收益为零 = 白给券商打工）
# ==================================================================
print("=== 3) 成本模型：门槛 ≥ 成本 × 安全倍数 ===")
c = _cfg()
ok(TT._safety_mult(c) == 2.0, "安全倍数默认 2")
ok(TT._safety_mult(_cfg(safety_mult=0.5)) == 1.0, "安全倍数下限 1")
ok(TT._safety_mult(_cfg(safety_mult="x")) == 2.0, "坏值回落默认 2")
ok(TT._safety_mult(_cfg(safety_mult=None)) == 2.0, "None 回落默认 2")

ok(TT.cost_for_amount("600000", 0, c) == 0.0, "金额 0 -> 成本 0")
ok(TT.cost_for_amount("600000", -100, c) == 0.0, "负金额 -> 成本 0（不炸）")
ok(TT.cost_for_amount("600000", None, c) == 0.0, "None 金额 -> 0")

c_a = TT.cost_for_amount("600000", 10000, c)
c_hk = TT.cost_for_amount("00136", 10000, c)
ok(c_a > 0 and c_hk > 0, "成本为正")
ok(c_hk > c_a, "港股成本显著高于 A 股（实测 76 元 vs 720.70 元/往返）")
ok(TT.cost_for_amount("600000", 1000, c) > c_a,
   "小额摊薄更重（最低佣金 5 元 -> 费率更高），门槛必须按实际金额算")

sf = PT.trade_fees("600000", "", "sell", 10000, {})
bf = PT.trade_fees("600000", "", "buy", 10000, {})
expect = (sf["total"] + bf["total"]) / 10000 * 100 + 2 * 5 / 100
ok(near(c_a, expect, 1e-6),
   f"成本 = 真实双边费率 + 双边滑点（期望 {expect:.4f}，实测 {c_a:.4f}）")

c0 = _cfg(slippage_bps=0)
ok(near(TT.cost_for_amount("600000", 10000, c0), c_a - 0.1, 1e-6),
   "滑点 5bp = 0.1%，与费率分开可核")

rt = TT.round_trip_cost_pct("600000", c)
ok(rt > 0 and near(rt, c_a - 0.1, 1e-6),
   "round_trip_cost_pct = 10000 元试算的费率部分（不含滑点）")

# ==================================================================
# 4) 机动仓：整手、底仓保留、差一点不足一手时放宽
# ==================================================================
print("=== 4) movable_shares：只动机动仓，底仓不动 ===")
ok(TT.lot_size("600000") == 100, "普通 A 股 1 手 = 100 股")
ok(TT.lot_size("688001") == 1, "科创板 1 股起")
ok(TT.lot_size("000001") == 100, "深市 100 股")

ok(TT.movable_shares("600000", 0, c) == 0, "无持仓 -> 0")
ok(TT.movable_shares("600000", -100, c) == 0, "负持仓 -> 0")
ok(TT.movable_shares("600000", 4300, c) == 1200,
   "4300 × 30% = 1290 -> 向下取整 1200（少做比做错安全）")
ok(TT.movable_shares("600000", 200, c) == 0,
   "200 股 × 30% = 60 股，差太远 -> 0（不做）")
ok(TT.movable_shares("600000", 300, c) == 100,
   "300 × 30% = 90 股，差 20% 以内 -> 放宽到 1 手（MINIMAX 小仓位）")
ok(TT.movable_shares("600000", 200, _cfg(t_ratio=50)) == 100,
   "200 × 50% = 100 股 -> 1 手，底仓仍留 100 股")
ok(TT.movable_shares("600000", 100, c) == 0, "只有 1 手时机动仓为 0（底仓不动）")
ok(TT.movable_shares("688001", 300, c) == 90, "科创板按 1 股取整 -> 90")
mv = TT.movable_shares("600000", 4300, c)
ok(mv <= 4300 - 100, "机动仓永远给底仓留至少 1 手")

# ==================================================================
# 5) 趋势与基准
# ==================================================================
print("=== 5) 趋势 / 均线 / 基准层 ===")
ok(TT.trend_state([]) == "flat", "无数据 -> flat")
ok(TT.trend_state(_bars([10.0] * 19)) == "flat", "不足 20 根 -> flat")
up = _bars([10 + i * 0.1 for i in range(60)])
ok(TT.trend_state(up) == "up", "60 根多头 -> up")
dn = _bars([100 - i * 0.1 for i in range(60)])
ok(TT.trend_state(dn) == "down", "60 根空头 -> down")
mid = _bars([10.0] * 60)
ok(TT.trend_state(mid) == "flat", "横盘 -> flat")

ok(TT._ma_series([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0],
   "MA 前 n-1 个为 None（不拿部分样本冒充）")

bars = TT._clean_daily_bars([
    {"date": "2026-01-10", "close": 10.5},
    {"date": "2026-01-09", "close": 10.1},
    {"date": "2026-01-10", "close": 10.6},      # 同日取最后一条
    {"date": "2026-01-11", "close": "abc"},     # 坏值丢弃
    {"date": "2026-01-12", "close": 0},         # 非正丢弃
    {"date": "bad-date", "close": 1.0},         # 日期坏丢弃
    "not-a-dict",
])
ok([b["date"] for b in bars] == ["2026-01-09", "2026-01-10"],
   "日 K 归一：排序 + 同日去重取最后 + 丢坏值")
ok(bars[-1]["close"] == 10.6, "同日取最后一条")

la = TT.layer_anchors(_bars([10.0] * 60), _intraday([10.5], vwap=10.4), c)
ok("L1_intraday" in la and near(la["L1_intraday"]["anchor"], 10.4),
   "L1 用当日 VWAP 作基准")
ok("L2_week" in la and near(la["L2_week"]["anchor"], 10.0),
   "L2 = 5 日均价")
ok("L4_year" not in TT.layer_anchors(_bars([10.0] * 30), None, c),
   "根数不足的层直接跳过（不给假基准）")
la2 = TT.layer_anchors(_bars([10.0] * 60), _intraday([11.0], vwap=10.0), c)
ok(la2["L1_intraday"]["edge_pct"] > 0, "现价高于基准 -> edge 为正（该高抛）")
la3 = TT.layer_anchors(_bars([10.0] * 60), _intraday([9.0], vwap=10.0), c)
ok(la3["L1_intraday"]["edge_pct"] < 0, "现价低于基准 -> edge 为负")

# ==================================================================
# 6) 方向判定 + 止跌确认（做反T 的两个根源）
# ==================================================================
print("=== 6) t_bias / stabilizing ===")
b = TT.t_bias("up", {"vwap": 10.0}, 10.5)
ok(b["bias"] == "bull" and b["sell_mult"] == 2.0 and b["buy_mult"] == 0.7,
   "上行：抛出门槛 ×2、买回 ×0.7（顺势做，先买回）")
ok(b["need_stab"] is False, "上行不强制止跌确认")
b = TT.t_bias("down", {"vwap": 10.0}, 10.5)
ok(b["bias"] == "bear" and b["sell_mult"] == 0.7 and b["buy_mult"] == 2.0,
   "下行：抛出门槛 ×0.7、买回 ×2（反弹就减）")
ok(b["need_stab"] is True, "下行买回强制止跌确认")
b = TT.t_bias("down", None, 10.5)
ok(b["bias"] == "bear", "下行 + 无 VWAP 仍是 bear（旧逻辑会误判震荡）")
b = TT.t_bias("flat", {"vwap": 10.0}, 10.5)
ok(b["bias"] == "range" and b["sell_mult"] == 1.0, "震荡 -> 双向原门槛")
b = TT.t_bias("flat", None, 10.0)
ok(b["bias"] == "flat", "方向不明 -> 什么都不做")

ok(TT.stabilizing([], n=6)[0] is False, "数据不足 -> 不判止跌")
ok(TT.stabilizing(_rising(3), n=6)[0] is False, "不足 n+1 根 -> 不判止跌")
ok(TT.stabilizing(_rising(8), n=6)[0] is True, "不创新低且重心上移 -> 止跌")
ok(TT.stabilizing(_falling(8), n=6)[0] is False, "仍在创新低 -> 不接")

# ==================================================================
# 7) decide() 决策矩阵 —— 引擎的心脏
# ==================================================================
print("=== 7) decide()：做/不做 的全部判据 ===")
CC = _cfg(min_edge_pct=5.0)     # 门槛钉死，断言可精确
q = {"price": 11.0}

# --- 7.1 高抛 ---
d = TT.decide("600000", "测试股", 4300, 11.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", CC, intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "t_sell", f"偏离 10% ≥ 门槛 5% -> 高抛（实得 {d['action']}）")
ok(d["shares"] == 1200, "卖出股数 = 机动仓 1200")
ok(d["layer"] == "L2_week", "记录触发的层")
ok(near(d["threshold"], 5.0), f"门槛 = 5%（实得 {d['threshold']}）")

d = TT.decide("600000", "测试股", 4300, 11.0, q, _anchors(10.0, 11.0, 2.0),
              "flat", CC, intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "hold" and "未达门槛" in d["why"],
   f"偏离 2% < 门槛 5% -> 不做（why: {d['why'][:40]}）")

# --- 7.2 四层取偏离最大的一层 ---
multi = {"L2_week": {"anchor": 10.0, "now": 11.0, "edge_pct": 10.0, "bars": 5},
         "L4_year": {"anchor": 10.5, "now": 11.0, "edge_pct": 4.76, "bars": 60}}
d = TT.decide("600000", "测试股", 4300, 11.0, q, multi, "flat", CC,
              intraday=_intraday([11.0], vwap=11.0))
ok(d["layer"] == "L2_week" and near(d["edge_pct"], 10.0), "取偏离最大的层")

# --- 7.3 下行方向门槛打折（反弹就减）---
d = TT.decide("600000", "测试股", 4300, 11.0, q, _anchors(10.0, 11.0, 4.0),
              "down", CC, intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "t_sell" and near(d["threshold"], 3.5),
   f"下行 ×0.7 -> 门槛 3.5%，偏离 4% 仍可高抛（实得 {d.get('threshold')}）")

# --- 7.4 空仓 / 机动仓不足 / 次数上限 / 方向不明 ---
d = TT.decide("600000", "测试股", 0, 11.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", CC, intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "hold" and "无持仓" in d["why"], "无持仓 -> 不做")

d = TT.decide("600000", "测试股", 200, 11.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", CC, intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "hold" and "不足 1 个申报单位" in d["why"],
   "机动仓 0 -> 不做")

d = TT.decide("600000", "测试股", 4300, 11.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", CC, today_t=["t_sell"] * 4,
              intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "hold" and "上限" in d["why"], "单日做T次数达上限 -> 不做")

d = TT.decide("600000", "测试股", 4300, 11.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", _cfg(min_edge_pct=5.0),
              intraday=None)
ok(d["action"] == "hold" and d["bias"] == "flat",
   "方向判不出 -> 什么都不做（宁可不做）")

d = TT.decide("600000", "测试股", 4300, 11.0, q, {}, "flat", CC,
              intraday=_intraday([11.0], vwap=11.0))
ok(d["action"] == "hold" and "基准" in d["why"], "没有可用基准 -> 不做")

# --- 7.5 接回（高抛后回落）---
anchor_sell = {"side": "sell", "price": 11.0, "shares": 1800}
CD = _cfg()          # 默认口径（名义门槛 0.45%）—— 接回类场景用这个
d = TT.decide("600000", "测试股", 2500, 10.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", CD, anchor_info=anchor_sell,
              intraday=_intraday([10.0], vwap=10.0))
ok(d["action"] == "t_buy", f"跌到接回位 -> 买回（实得 {d['action']}）")
ok(d["shares"] == 1800,
   f"接回股数按**上次高抛的实际股数** 1800，不是当前机动仓（实得 {d['shares']}）")
ok(d["layer"] == "refill", "层标记为 refill")
_cost = TT.cost_for_amount("600000", 11.0 * 700, CD)
ok(abs(d["threshold"] - _cost * 2.0) <= 1e-3,
   f"接回门槛也要 ≥ 成本×安全倍数（门槛 {d['threshold']}，成本 {_cost:.4f}）")

d = TT.decide("600000", "测试股", 2500, 10.99, q, _anchors(10.0, 11.0, 10.0),
              "flat", CD, anchor_info=anchor_sell,
              intraday=_intraday([10.99], vwap=10.99))
ok(d["action"] == "hold" and d["threshold"] > 0,
   "未到接回位 -> 不买回，但门槛字段要回填（不能显示成 0）")

d = TT.decide("600000", "测试股", 2500, 10.0, q, _anchors(10.0, 11.0, 10.0),
              "flat", CD, anchor_info=anchor_sell, today_t=["t_buy"],
              intraday=_intraday([10.0], vwap=10.0))
ok(d["action"] == "hold" and "补回" in d["why"], "补回次数达上限 -> 不接回")

# --- 7.6 下行方向：未确认止跌一律不接（跌得更深也不能绕过）---
d = TT.decide("600000", "测试股", 2500, 9.0, q, _anchors(10.0, 11.0, 10.0),
              "down", CD, anchor_info={"side": "sell", "price": 11.0,
                                        "shares": 1800},
              intraday=_intraday(_falling(10), vwap=9.0))
ok(d["action"] == "hold", "下行 + 未止跌 -> 不接回")
ok("不接回" in d["why"] or "止跌" in d["why"],
   f"why 说清为什么不接（{d['why'][:46]}）")

d = TT.decide("600000", "测试股", 2500, 10.5, q, _anchors(10.0, 11.0, 10.0),
              "down", CD, anchor_info={"side": "sell", "price": 11.0,
                                        "shares": 1800},
              intraday=_intraday(_rising(10), vwap=10.5))
ok(d["action"] == "t_buy", "下行 + 已确认止跌 + 到价 -> 可以接回")

# --- 7.7 卖飞提醒（锚是卖出、现价反而涨上去）---
d = TT.decide("600000", "测试股", 20, 10.5, q, _anchors(10.0, 11.0, 10.0),
              "flat", CC, anchor_info={"side": "sell", "price": 10.0,
                                        "shares": 100})
ok(d["action"] == "t_fly", f"卖飞 -> t_fly（实得 {d['action']}）")
ok(d["shares"] == 100, "卖飞带出股数")
ok("卖飞" in d["why"], "why 说清卖飞")

d = TT.decide("600000", "测试股", 20, 10.1, q, _anchors(10.0, 11.0, 10.0),
              "flat", CC, anchor_info={"side": "sell", "price": 10.0,
                                        "shares": 100})
ok(d["action"] == "hold", "卖飞幅度不足 3% -> 不打扰")

d = TT.decide("600000", "测试股", 20, 10.5, q, _anchors(10.0, 11.0, 10.0),
              "flat", _cfg(min_edge_pct=5.0, t_fly={"enabled": False}),
              anchor_info={"side": "sell", "price": 10.0, "shares": 100})
ok(d["action"] != "t_fly", "t_fly 开关关掉 -> 不提醒")

# --- 7.8 成本下限：门槛不许被压到成本线上 ---
small = _cfg(min_edge_pct=0.01)          # 名义门槛远低于成本
d = TT.decide("000158", "小盘", 1000, 10.0, q, _anchors(9.5, 10.0, 5.0),
              "flat", small, intraday=_intraday([10.0], vwap=10.0))
cost = TT.cost_for_amount("000158", 10.0 * TT.movable_shares("000158", 1000, small),
                           small)
ok(d["threshold"] >= cost * 2.0 - 1e-6,
   f"门槛必须 ≥ 成本×安全倍数（门槛 {d['threshold']}，成本 {cost:.4f}）")
ok(d["threshold"] > 0.01, "名义门槛不会被当成真实门槛")

# ==================================================================
# 8) T+1 封顶：建议股数不能超过今天真能卖的量
# ==================================================================
print("=== 8) cap_t1_sell：T+1 封顶 ===")
dec = {"action": "t_sell", "shares": 1200, "why": "高抛"}
out = TT.cap_t1_sell("600000", dec, 1800)
ok(out["shares"] == 1200, "可卖充足 -> 不改")
out = TT.cap_t1_sell("600000", dec, 500)
ok(out["shares"] == 500, "可卖 500 -> 封顶 500")
ok("T+1" in out["why"], "why 说清是 T+1 挡的")
out = TT.cap_t1_sell("600000", dec, 50)
ok(out["action"] == "hold" and out["shares"] == 0,
   "可卖不足 1 手 -> 直接不做")
ok("T+1" in out["why"], "why 说清 T+1")
out = TT.cap_t1_sell("600000", dec, 50, t_plus_0=True)
ok(out["shares"] == 1200, "T+0 品种不受 T+1 封顶")
out = TT.cap_t1_sell("600000", {"action": "t_buy", "shares": 1200}, 50)
ok(out["shares"] == 1200, "买回不受 T+1 封顶")
out = TT.cap_t1_sell("600000", dec, None)
ok(out["shares"] == 1200, "sellable 未知 -> 不封顶")

# ==================================================================
# 9) 执行单：门槛=成本 时净收益为零，必须提示"不划算"
# ==================================================================
print("=== 9) execution_ticket：双腿单与「不划算」告警 ===")
c = _cfg()
tk = TT.execution_ticket("600000", "测试股", "t_sell", 11.0, 1200, 2.0, c)
ok(tk["sell"]["gross_cash"] == 13200.0, "卖出腿金额")
ok(near(tk["buy_back"]["price"], 11.0 * 0.98, 1e-6), "买回价 = 现价 × (1-门槛)")
ok(tk["buy_back"]["shares"] == 1200, "买回股数 = 卖出股数（往返闭环）")
ok(near(tk["gross"], round((11.0 - 11.0 * 0.98) * 1200, 2)), "毛利")
ok(tk["net"] < tk["gross"], "净收益 < 毛利（费用吃掉一块）")
ok("不追买" in tk["if_not_returning"], "给「不回落怎么办」的交代（不追买）")
ok(tk["cost_pct"] > 0, "执行单带往返成本")

tk0 = TT.execution_ticket("600000", "测试股", "t_sell", 11.0, 0, 2.0, c)
ok(tk0["warn"] == "参数不足，算不出执行单", "股数为 0 -> 参数不足")
tk0 = TT.execution_ticket("600000", "测试股", "t_sell", 11.0, 1200, 0, c)
ok(tk0["warn"] == "", "门槛 0（hold 分支）-> 不算执行单也不报警")

# 门槛正好等于成本 => 净收益为零 => 必须告警
cost_pct = TT.cost_for_amount("600000", 11.0 * 1200, c)
thr = cost_pct
tk1 = TT.execution_ticket("600000", "测试股", "t_sell", 11.0, 1200, thr, c)
ok(tk1["net"] <= 0.02,
   f"门槛=成本时净收益≈0（实测 {tk1['net']}），不能是笔赚钱的假单")
ok(tk1["warn"] != "", "零利润单必须给出告警")
ok("净收益" in tk1["warn"], f"告警说清收益（{tk1['warn'][:40]}）")

# 小额单：最低佣金吃掉价差 -> 净收益为负
tk2 = TT.execution_ticket("000158", "小盘", "t_sell", 10.0, 100, 1.0, c)
ok(tk2["net"] <= 0, f"小额单净收益不为正（实测 {tk2['net']}）")
ok(tk2["warn"] != "", "小额不划算要提示")

# 门槛与 decide() 同源（页面说需 1.70% 而引擎实际用 0.85% 的老坑）
it = {"code": "600000", "movable": 1200}
dec_sell = {"sell_mult": 1.0}
thr2 = TT._would_threshold(it, dec_sell, c, {}, 11.0)
ok(near(thr2, max(0.45, TT.cost_for_amount("600000", 11.0 * 1200, c) * 2.0), 1e-6),
   "_would_threshold = max(名义门槛, 成本×安全倍数)")
ok(TT._need_shares_for_t("600000", 30) == 666,
   "机动仓要够 1 手 + 底仓留 1 手 -> 持仓至少 666 股")
ok(TT._need_shares_for_t("688001", 30) == 6, "科创板 1 股起 -> 至少 6 股")

# ==================================================================
# 10) 库读侧：锚定价（假连接，不连库）
# ==================================================================
print("=== 10) 锚定价：t_anchor / no_anchor_price / real_anchor ===")


class FakeCur:
    """按 SQL 子串返回预置行的假游标。顺序敏感，先匹配到的赢。"""

    def __init__(self, rules=None, default=None):
        self.rules = list(rules or [])      # [(sql_substring, rows)]
        self.default = default or []
        self.sqls = []
        self.params = []
        self._rows = self.default

    def execute(self, sql, params=None):
        self.sqls.append(sql)
        self.params.append(params)
        self._rows = self.default
        for key, rows in self.rules:
            if key in sql:
                self._rows = rows
                break

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, cur):
        self.cur = cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self.cur


cur = FakeCur([("reasoning LIKE", [("sell", 11.0, 1200, "2026-12-15",
                                    datetime(2026, 12, 15, 10, 30))])])
a = TT.t_anchor(cur, "600000")
ok(a and a["side"] == "sell" and a["price"] == 11.0 and a["shares"] == 1200,
   "t_anchor 读到最近一笔做T成交")
ok(a["trade_date"] == "2026-12-15", "t_anchor 返回日期")
cur = FakeCur([("reasoning LIKE", [])])
ok(TT.t_anchor(cur, "600000") is None, "没做过T -> 无锚")

cur = FakeCur([("COALESCE(SUM(shares*price)", [(12.5,)])])
ok(TT.no_anchor_price(cur, "600000") == 12.5, "首次锚定价 = 持仓加权成本")
cur = FakeCur([("COALESCE(SUM(shares*price)", [(None,)])])
ok(TT.no_anchor_price(cur, "600000") is None, "无成本 -> None")

cur = FakeCur([("FROM sa_trades", [("sell", 10.5, 500, "2026-12-10")])])
ra = TT.real_anchor(cur, "600000")
ok(ra and ra["side"] == "sell" and ra["price"] == 10.5,
   "real_anchor 读实盘手动做T记录")

# ==================================================================
# 11) scan_once / preview：同源、失败隔离、不臆造价格
# ==================================================================
print("=== 11) scan_once / preview：预览与执行同源、坏票不带走整轮 ===")

_orig_judge = TT._judge_one
_orig_exec = PT._execute_decision
calls = {"judge": [], "exec": []}


def _fake_judge(deps, c, code, today, em_kline_fn, tx_symbol_fn, fees_c):
    calls["judge"].append(code)
    if code == "000001":
        raise RuntimeError("取不到分时")
    return {"code": code, "name": "测试", "action": "t_sell", "shares": 1200,
            "price": 11.0, "why": "L2_week 基准 10.0，现价 11.0（+10%）≥ 门槛 5%",
            "layer": "L2_week", "edge_pct": 10.0, "threshold": 5.0,
            "bias": "range", "movable": 1200,
            "_quote": {"price": 11.0}, "_bars_daily": []}


def _fake_exec(deps, conf, stock, today, decision, quote, slot="", bars=None,
               shares_override=None, anchor_code=None):
    calls["exec"].append({"code": stock["code"], "slot": slot,
                          "shares": shares_override,
                          "reasoning": decision.get("reasoning", "")})
    return True, "成交"


TT._judge_one = _fake_judge
PT._execute_decision = _fake_exec
try:
    deps = {"get_conn": lambda: FakeConn(FakeCur(default=[("600000",),
                                                           ("000001",)])),
            "conf": {}}
    res = TT.scan_once(deps, _cfg(), slot="10:30", today="2026-12-15")
    ok(res["scanned"] == 2, f"扫了 2 只（实得 {res.get('scanned')}）")
    ok(len(res["items"]) == 2, "每只票都有结果")
    bad = [i for i in res["items"] if i["code"] == "000001"][0]
    good = [i for i in res["items"] if i["code"] == "600000"][0]
    ok(bad["action"] == "error", "取不到分时的那只 -> error")
    ok(good["action"] == "t_sell" and good.get("executed") is True,
       "另一只照常成交（单票失败绝不能带走整轮）")
    ok(res["acted"] == 1, f"acted=1（实得 {res.get('acted')}）")
    ok(calls["exec"] and calls["exec"][0]["slot"] == "10:30#2",
       "做T走独立 slot #2（不与同轮 LLM 决策撞幂等守卫）")
    ok(calls["exec"][0]["shares"] == 1200, "按机动仓股数成交")
    ok(TT.T_TAG in calls["exec"][0]["reasoning"],
       "成交理由带 [做T] 标记（锚定价靠它识别）")

    calls["exec"].clear()
    res = TT.preview(deps, _cfg(), today="2026-12-15")
    ok(res.get("dry_run") is True, "预览是 dry_run")
    ok(res["would_act"] == 1, "预览给出「会做几笔」")
    ok(res["acted"] == 0 and not calls["exec"],
       "预览一步都不成交（不调用 _execute_decision）")

    res = TT.scan_once(deps, _cfg(enabled=False))
    ok(res["enabled"] is False and res["items"] == [],
       "总开关关 -> 一动不动")
finally:
    TT._judge_one = _orig_judge
    PT._execute_decision = _orig_exec


class BoomConn:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        raise RuntimeError("db down")


res = TT.scan_once({"get_conn": lambda: BoomConn()}, _cfg())
ok(res.get("error") and res["items"] == [], "读持仓失败 -> 报错但不抛")

# 无行情不臆造价格
_orig_pos = PT._derive_paper_positions
try:
    PT._derive_paper_positions = lambda cur: {"600000": {"shares": 1000,
                                                          "cost": 10.0,
                                                          "name": "测试"}}
    deps = {"get_conn": lambda: FakeConn(FakeCur(rules=[
        ("SELECT name FROM", [("测试",)]),
        ("reasoning LIKE", []),
        ("trade_date::date", []),
        ("COALESCE(SUM", [(10.0,)])],
        default=[])),
        "conf": {}, "quote_fn": lambda codes: {}}
    one = TT._judge_one(deps, _cfg(), "600000", "2026-12-15", None, None, None)
    ok(one["action"] == "hold" and "无行情" in one["why"],
       f"取不到行情 -> 不给判据，不臆造价格（{one.get('why')}）")
finally:
    PT._derive_paper_positions = _orig_pos

# ==================================================================
# 12) 静态接线 + 死代码闸门
# ==================================================================
print("=== 12) 静态接线：止损优先、无死代码、不 import app ===")
app_src = open(os.path.join(_here, "app.py"), encoding="utf-8-sig").read()

i_sl = app_src.find("sl = paper_trading.check_stop_loss")
i_t = app_src.find("t_res = t_trading.scan_once")
ok(i_sl > 0 and i_t > 0 and i_sl < i_t,
   f"止损排在做T之前（check_stop_loss@{i_sl} < scan_once@{i_t}）")
ok('@app.get("/api/t/advisory")' in app_src, "实盘建议接口在")
ok('@app.get("/api/t/log")' in app_src, "判断日志接口在")
ok('@app.post("/api/t/record")' in app_src, "手动记做T接口在")
ok('t_trading.persist_advisory(deps, res, "bg"' in app_src, "后台落库 run_type=bg")
ok('t_trading.persist_advisory(deps, res, "api"' in app_src, "接口落库 run_type=api")
ok("import t_trading" in app_src, "app.py 引入做T引擎")
ok("_tt_mod.DDL" in app_src, "init_db 并入做T日志建表语句")

tt_src = open(os.path.join(_here, "t_trading.py"), encoding="utf-8").read()
ok(not re.search(r"^\s*(import app\b|from app\b)", tt_src, re.M),
   "t_trading 不 import app（import 会起守护线程、连生产库）")

# 死代码闸门：任何函数里 return 之后还有语句 = 上次事故那种"贴错地方"的残留
tree = ast.parse(tt_src)
unreachable = []
for node in ast.walk(tree):
    body = getattr(node, "body", None)
    if not (isinstance(body, list) and body
            and all(isinstance(s, ast.stmt) for s in body)):
        continue
    for i, st in enumerate(body):
        if isinstance(st, ast.Return) and i + 1 < len(body):
            unreachable.append("%s@L%d" % (getattr(node, "name", "?"),
                                           body[i + 1].lineno))
ok(not unreachable,
   f"没有不可达残留代码（return 之后的死代码）：{unreachable}")

cfg_src = open(os.path.join(_here, "config_schema.py"), encoding="utf-8").read()
ok("t_trading" in cfg_src, "config_schema 有 t_trading 段")
ok("t_trading.enabled" in cfg_src, "config_schema 有 t_trading.enabled")
ex_src = open(os.path.join(_here, "config.example.yaml"), encoding="utf-8").read()
ok("t_trading:" in ex_src, "config.example.yaml 有 t_trading 段")

# 动作分组齐全：做T / 趋势 / 异常波动 / 卖飞
ok(set(TT.T_ACTIONS) == {"t_sell", "t_buy"}, "做T 动作只有买卖两腿")
ok(set(TT.TREND_ACTIONS) == {"hard_stop", "trend_reduce"}, "趋势动作单列")
ok(set(TT.SPIKE_ACTIONS) == {"spike_reduce"}, "异常波动动作单列")
ok(set(TT.FLY_ACTIONS) == {"t_fly"}, "卖飞是提示不是交易")
ok(set(TT.EARLY_ACTIONS) == {"t_early_sell", "t_early_buy",
                             "t_early_expire", "t_early_fly"},
   "提前抛动作单列（卖出/接回/到期/卖飞）")
ok(set(TT.ACT_ACTIONS) == (set(TT.T_ACTIONS) | set(TT.TREND_ACTIONS)
                            | set(TT.SPIKE_ACTIONS) | set(TT.FLY_ACTIONS)
                            | set(TT.EARLY_ACTIONS)),
   "ACT_ACTIONS 覆盖全部分组（漏一处就静默少计）")
ok("t_fly" not in TT.T_ACTIONS, "卖飞不进 T_ACTIONS（模拟盘只认 t_sell/t_buy）")
ok(not (set(TT.EARLY_ACTIONS) & set(TT.T_ACTIONS)),
   "提前抛不进 T_ACTIONS —— 只给建议，模拟盘绝不因它下单")

# ==================================================================
print(f"\n{'=' * 46}")
print(f"做T引擎回归：{N} 项断言，失败 {len(FAILS)}")
for f in FAILS:
    print("  -", f)
sys.exit(1 if FAILS else 0)
