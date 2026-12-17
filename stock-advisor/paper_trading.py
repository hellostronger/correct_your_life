"""模拟交易（Paper Trading）核心：LLM 决策 → 收盘价成交 → 5 交易日结算 → 反思沉淀。

设计移植自 TradingAgents（TauricResearch，Apache-2.0）三样核心：
1. 结构化 trader 决策：分析师报告 + 交易员严格 JSON（action/confidence/止损/理由）
2. 反思循环：pending → 到期自动平仓 → Reflector 生成 2-4 句经验 → get_past_context
   反注入下一轮决策（point-in-time 纪律）
3. 成败按 alpha（相对基准超额）判定而非裸涨跌——牛市里闭眼买也算赢的假经验被剔除

免费数据源（零成本，平替 yfinance——A股被墙）：
- OHLCV/收盘价：东财 push2his 日K（f51-f57），兜底腾讯 web.ifzq fqkline
- 基准：sh→上证指数 / sz→深证成指 / hk→恒指，全走东财/腾讯日K

本模块不 import app（避免循环依赖）：依赖函数通过 deps dict 注入，
deps = {"get_conn", "em_kline_fn", "tx_symbol_fn", "quote_fn", "conf",
        "news_rows_fn", "events_fn", "notify_fn", "trading_days_fn"}
"""

import json
import os
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import paper_memory

DEFAULTS = {
    "enabled": False,          # 总开关，false 时线程轮内直接跳过
    "initial_cash": 100000.0,  # 初始虚拟资金
    "holding_days": 5,         # 默认持有几个交易日后复核（**每笔可被自己的 hold_days 覆盖**）
    # 做T票豁免到期强平（2026-10-11）：逗号分隔代码。已做过T的票（reasoning
    # 带 `[做T]`）自动豁免，这里用于「还没做过第一次T」的预先标记。
    "t_exempt_codes": "",
    "max_position_pct": 25,     # 单票市值上限（% of 总资产）
    "max_positions": 0,         # 同时持仓**只数**上限；0=不限。满了就不再开新仓（卖出不受影响）
    "latest_trade_time": "15:55",  # 轮次级别的最后允许成交时刻（**粗闸**）。
                                  # 权威闸门是每只票自己的交易时段（A股 15:00 收、
                                  # 港股 16:00 收），这里只防止整个轮次在傍晚白跑；
                                  # 取 15:55 是为了别把港股 15:05~16:00 的正常交易也挡掉。
                                  # 超过它一律不再成交，避免用收盘价成交
    "quote_max_age_min": 0,     # >0 时要求行情快照比现在新不超过这么多分钟（0=不额外限制）
    "sleep_seconds": 3,         # 逐股决策间 sleep（防 LLM 网关限流）
    # 阶段一「逐股决策」的并发度（2026-10-14，用户批准）。
    # 串行 43 只 × 每只 4~10 分钟（辩论开着）= 5.7 小时一轮，且循环同步调用
    # → 一天只跑 1 轮、卖单还要等整轮判完才成交。并发把它压到十几分钟。
    # ⚠️ 上限 12：网关实测会回 `503 ResourceExhausted (16/16)`，拉满会成片失败。
    "decision_concurrency": 6,
    "n_same": 5, "n_cross": 3,  # 经验注入条数
    "keep_per_ticker": 30,      # 经验库每股保留条数
    # —— 盘中每 30 分钟判断一轮（替代原来「盘后单点」）——
    "interval_minutes": 30,       # 盘中判断周期（分钟）
    "start_time": "09:35",        # 盘中窗口起（含）；09:30 开盘留 5 分钟等行情稳定
    "end_time": "14:40",          # 盘中窗口止（含）；留 20 分钟尾盘，之后不再开新仓
    "stop_loss_max_pct": 5,       # 止损宽度上限(%)：LLM 定的止损线不得比这更宽
                                 # 取 min(LLM值, 本值)：LLM 给 8% 而上限 5% → 实际用 5%。
                                 # 2026-09-29 修：原来写的是 max(LLM值, 本值)，而
                                 # max(8,5)=8，等于「取更宽的那个」，上限只在 LLM 给得
                                 # 更紧时把它**放宽**，与意图完全相反 —— 这个上限从上线
                                 # 起到发现为止一次都没生效过（溜溜梅 8% 止损即实证）。
    # —— 追高闸门（2026-09-29 因溜溜梅翻车加）——
    # 写在代码里而不是只写进经验库：NeurIPS《The Losing Winner》证明 LLM 会
    # reward-hack 代理目标 —— 把「不要追高」当提示词，LLM 完全可以自己论证
    # 「但前景光明」把它压过去。风控必须在 LLM 之外。
    # 实证：06658 溜溜梅 20 日涨 37.7%、距 20 日高点回撤 12.4% 时买入，
    # 隔夜即止损 8.98%。高位票赔率差：向上空间被压缩，向下有获利盘兑现。
    # 20% 而非 30%：实测 14 只票，20% 时拦下游族网络(+16% 紧贴高点)与溜溜梅
    # (+26%)，而茅台/五粮液/平安银行等全部放行。30% 时溜溜梅反而漏网。
    "max_chase_pct20": 20,        # 近 20 日涨幅超过这个值(%) → 禁止新开仓；0=关闭
    "max_high_prox_pct": 10,      # 涨幅为正且距20日高点回撤<此值 → 禁止；0=关闭
    # —— 波动率自适应止损（2026-09-29 加）——
    # 固定百分比止损对高波动票就是个随机数发生器：日均振幅 6% 的票，
    # 一天内触及 5% 止损的概率约 18%。止损宽度必须由波动率决定。
    # 实测 ATR(14)%：茅台 1.37 / 平安 1.73 / 比亚迪 1.99 / 国安 5.57 /
    # 游族 5.23 / 溜溜梅 12.36 —— 同一张 5% 单对它们含义完全不同。
    "atr_stop_k": 1.5,            # 止损 = k × ATR(14)；0=关闭（退回固定 %）
    "atr_stop_floor_pct": 5,      # ATR 止损的下限(%)，防止低波动期止损被压得过窄
                                  # （k×ATR 还要再与 stop_loss_max_pct 取小）
    # —— 交易规则（模拟成交也必须守，不然统计出来的胜率是假的）——
    "tplus0_extra": "",           # 逗号分隔的代码/关键词，强制当 T+0（覆盖自动判定）
    "tplus1_extra": "",           # 逗号分隔的代码/关键词，强制当 T+1
    "fees": {},                   # 交易费率覆盖（见 DEFAULT_FEES），完整键在 config.yaml
    "judge_holdings_only": False, # True=每轮只判已持仓（最省）；False=全自选股都判
    # 因子暴露注入（2026-10-26）：把 Vibe 验证算子的逐票横截面 z + 样本内 IC
    # 方向放进决策上下文。**只是第二意见**：prompt 明确要求同向仅作佐证、
    # 相悖必须说明理由，不能仅凭因子改变仓位。快照一轮只算一次（30 分钟缓存）。
    "factor_inject": True,
    # —— 分析师裁决对照（2026-10-28 加，只记录不改动作）——
    # 2026-10-28 01888 建滔积层板：分析师报告 ⑤裁决 两轮都是 Hold，
    # 实际先 buy 后 sell —— 页面上只看到成交，看不到「分析师的判断跟交易员
    # 差多远」。这里把 ⑤裁决 解析出来落进 decision_raw，并由
    # `analyst_conflict` 标出分歧。**纯可观测性，不参与任何闸门。**
    "analyst_track": True,
    # —— 同日反向交易闸门（2026-10-28 加）——
    # 同一只票在同一天既买又卖（无 T 意图）通常是「上一轮没新证据的翻面」
    # 被顺次执行，两头都付了手续费。实测 01888 10-27/10-28 各出现一次
    # 「11:30 买、14:30 卖」。**只拦成交阶段，止损失败/止损卖出不受影响**；
    # 做 T 的买卖腿（reasoning 带 `[做T]` 前缀）显式放行。
    "no_same_day_reverse": True,
    # —— Bull/Bear 多空辩论（TradingAgents-astock 对抗机制移植）——
    # 在分析师报告之后、交易员决策之前插入 Bull→Bear→Research Manager 辩论。
    # 每轮 3 次 LLM 调用（Bull + Bear + Manager），默认关闭。
    "paper_debate": {
        "enabled": False,          # 总开关
        "max_rounds": 1,           # 辩论轮次（1 = Bull→Bear→Manager）
        "trigger_codes": "",       # 逗号分隔的代码白名单；空 = 对所有票启用
        "trigger_on_buy": True,    # 对 buy 决策启用辩论
        "trigger_on_sell": True,   # 对 sell 决策启用辩论
        "min_confidence": 5,       # 交易员 confidence >= 此值时才触发（0=不限）
        # 裁决稳定性：把同一标的今日更早一轮的评级喂给 Judge，方向反转必须
        # 写明「变更理由」。默认开 —— 见 debate.run_debate 的 stability_block。
        "stabilize_rating": True,
    },
}

EM_FIELDS_OHLCV = "f51,f52,f53,f54,f55,f56,f57"   # 日期,开,收,高,低,量,额

# 最近一次 LLM 调用的 stop_reason / 输出长度（_llm_call 写，读方 llm_truncated）。
# 为什么不能只看 stop_reason == "max_tokens" 的长度：推理型模型把思维链也吃
# max_tokens，正文可能只有几百字却照样被判截断 —— 所以只标「被截断」这个事实，
# 不去猜「本来能写多长」。
_LLM_LAST_STOP: dict = {"reason": "", "text_len": 0}


# ---------------- 交易费用（按真实市场规则扣） ----------------
# 为什么必须扣：不扣的话「总资产涨幅」会系统性高于真实可实现的收益，
# 而且因为费用是双边+最低 5 元，小额高频交易（现在每 30 分钟一轮，单笔金额
# 可能只有几千元）的偏差被放大很多 —— 5 元佣金对 2000 元的单子就是 0.25%，
# 相当于凭空多赚 0.25%。胜率统计会跟着失真。
#
# 各项依据（2026 现行）：
#   A 股股票  佣金 万2.5、最低 5 元（双向）；印花税 0.05% **仅卖出**
#              （2023-08-28 由 0.1% 减半）；过户费 0.001%（双向，沪深已统一）
#   场内基金  佣金同上；**免印花税**；过户费 0.001%
#   港股      佣金 万2.5、最低 5 元；印花税 0.1%（**双向都收**，与 A 股不同）
#              + 交易征费 0.0027% + 交易费 0.00565% + 结算费 0.002%（2~100 元）
DEFAULT_FEES = {
    "a_commission_rate": 0.00025, "a_commission_min": 5.0,
    "a_stamp_duty": 0.0005,        # 仅卖出
    "transfer_fee": 0.00001,       # 双向
    "hk_commission_rate": 0.0025, "hk_commission_min": 5.0,
    "hk_stamp_duty": 0.001,        # 双向
    "hk_levy": 0.000027, "hk_tx_fee": 0.0000565, "hk_ccass": 0.00002,
    "hk_settle_min": 2.0, "hk_settle_max": 100.0,
}


# ---------------- 交易时段（收市后不许成交） ----------------
# 为什么必须有：改成「盘中每 30 分钟判断」后，我发现兜底补跑那一支
# **没有上界** —— 只要过了 decide_time(15:35) 就触发，于是 17:24、17:48
# 还在成交（2026-09-28 实测各成交 2 笔）。更糟的是收市后行情接口照样返回
# 价格（返回的是当日收盘价），代码里没有时间戳校验，就用那个「收盘价」
# 成交了 —— 真实盘根本做不到这种事，胜率统计直接失真。
#
# 三层闸门，任何一层挡住就不成交：
#   1) 本函数：按 A股/港股各自的交易时段判定
#   2) quote 的 updated_at：快照时间必须是今天（顺带挡掉周末/节假日）
#   3) 收市后的兜底补跑：见 app._paper_loop 的 latest_trade_time

# (起, 止) 本地时间。格式 [(h, m, h, m), ...]
TRADING_SESSIONS = {
    "sh": ((9, 30, 11, 30), (13, 0, 15, 0)),
    "sz": ((9, 30, 11, 30), (13, 0, 15, 0)),
    "hk": ((9, 30, 12, 0), (13, 0, 16, 0)),
}


def calendar_gate(td, allow_when_unknown: bool) -> bool:
    """_paper_loop 的三态日历闸门（2026-10-04 加）。

    td = is_trading_day(now)：True=交易日 / False=休市 / **None=日历源不可用**。

    - 交易轮次（allow_when_unknown=False）：**仅 True 放行**。
      未知 = 不安全，绝不在日历状态不明时下单。
    - 结算/快照（allow_when_unknown=True）：True 或 None 都放行。
      结算幂等、只读为主，日历未知时跑没有副作用。

    ## 为什么需要它（实测驱动的补丁）

    `is_trading()` 把 None 折叠成「周一~周五」（设计意图：采集路径宁可跑
    不可静默跳过）。但交易路径的后果严重得多：`_paper_loop` 的假日闸门
    只有 is_trading() 这一层，`market_session_state()` 只判时段不判假日。
    2026-10-04 定位发现：**09-25（中秋）4 笔真实买入成交**
    （003035/513980/600121/600406，trade_date=09-25，而 is_trading_day(09-25)
    =False，5 个独立进程复核一致），10-01（国庆）还跑了一轮 catchup。
    日历源（gov.cn 公告抓取）间歇性失败时，折叠把假日变成交易日。

    采集路径（data_service 等）维持原有「宁可跑」行为不变 —— 那里最多
    用到陈旧数据，状态字段会标出来；交易路径不能容忍陈旧价成交。
    """
    if td is None:
        return allow_when_unknown
    return bool(td)


def market_session_state(code: str = "", now=None) -> dict:
    """该品种此刻能不能成交。返回 {open, market, reason, hhmm}。

    code 为空时按「任一市场开市」判定（用于轮次级别的门）。
    """
    now = now or datetime.now()
    mm = now.hour * 60 + now.minute
    mk = market_of(code) if code else ""
    markets = [mk] if mk else ["sh", "hk"]
    sess = {m: TRADING_SESSIONS.get(m) for m in markets}
    for m in markets:
        for (h1, m1, h2, m2) in (sess.get(m) or ()):
            if h1 * 60 + m1 <= mm <= h2 * 60 + m2:
                return {"open": True, "market": m,
                        "reason": f"{m} 交易时段内", "hhmm": now.strftime("%H:%M")}
    names = {"sh": "A股", "sz": "A股", "hk": "港股"}
    if not code:
        return {"open": False, "market": "",
                "reason": "A 股与港股均已收市", "hhmm": now.strftime("%H:%M")}
    return {"open": False, "market": mk,
            "reason": f"{names.get(mk, mk)}不在交易时段"
                      f"（{':'.join('%02d:%02d' % (h1, m1) + '-' + '%02d:%02d' % (h2, m2) for h1, m1, h2, m2 in (sess.get(mk) or ()))}）",
            "hhmm": now.strftime("%H:%M")}


def quote_is_fresh(quote: dict, now=None, max_age_minutes: int = 0) -> tuple[bool, str]:
    """行情快照是否还能用于成交。

    行情接口收市后仍会返回当日收盘价，且不带「已收市」标记；只有快照时间
    诚实。规则：
      - 没有 updated_at -> 放行（数据源没给时间，退回时段闸门判断）
      - updated_at 不是今天 -> 拒绝（隔夜数据，绝不能拿来成交）
      - 交易时段内且快照比现在还新 -> 拒绝（时钟/源异常）
      - max_age_minutes > 0 时，超过该年龄也拒绝（盘中卡住的死数据）
    """
    q = quote or {}
    raw = q.get("updated_at")
    if not raw:
        return True, "行情无时间戳（退回时段闸门判断）"
    now = now or datetime.now()
    if isinstance(raw, str):
        txt = raw.strip().replace("/", "-")
        t = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                t = datetime.strptime(txt, fmt)
                break
            except ValueError:
                continue
        if t is None:
            return True, f"行情时间戳无法解析（{raw}），退回时段闸门"
    elif isinstance(raw, datetime):
        t = raw.replace(tzinfo=None) if raw.tzinfo else raw
    else:
        return True, f"行情时间戳类型未知（{type(raw)}），退回时段闸门"
    if t.date() != now.date():
        return False, f"行情快照是 {t.date()} 的，非今日数据（拒绝用它成交）"
    age = (now - t).total_seconds() / 60.0
    if max_age_minutes and age > max_age_minutes:
        return False, f"行情快照已过期 {age:.0f} 分钟（上限 {max_age_minutes}）"
    return True, f"行情快照 {t.strftime('%H:%M:%S')}（{age:.0f} 分钟前）"


def is_fund(code: str, name: str = "") -> bool:
    """场内基金（ETF/LOF/REIT）—— 决定免不免印花税。

    代码前缀：51x/52x/56x/58x（沪）、15x/16x/18x/50x/20x（深）。
    注意别和股票撞车：688 开头是**科创板股票**（不是 58x 基金），
    600/000/002/003/300/301 也都不在列。
    """
    c, n = (code or "").strip(), (name or "").upper()
    if any(k in n for k in ("ETF", "LOF", "REIT", "QDII", "分级", "基金")):
        return True
    return len(c) == 6 and c.startswith(("51", "52", "56", "58", "15", "16",
                                         "18", "50", "20", "90"))


def trade_fees(code: str, name: str, side: str, value: float,
               fee_conf: dict | None = None) -> dict:
    """算一笔成交的费用。返回 {commission, stamp_duty, transfer, levy, total}。

    value = 成交金额（不含费）。total 是**全部**费用之和。
    买入时总付出 = value + total；卖出时净收入 = value - total。
    """
    f = {**DEFAULT_FEES, **(fee_conf or {})}
    value = max(0.0, float(value or 0))
    if value <= 0:
        return {"commission": 0.0, "stamp_duty": 0.0, "transfer": 0.0,
                "levy": 0.0, "total": 0.0}
    if market_of(code) == "hk":
        comm = max(value * float(f["hk_commission_rate"]), float(f["hk_commission_min"]))
        stamp = value * float(f["hk_stamp_duty"])          # 港股双向
        levy = (value * (float(f["hk_levy"]) + float(f["hk_tx_fee"]))
                + min(max(value * float(f["hk_ccass"]), float(f["hk_settle_min"])),
                      float(f["hk_settle_max"])))
        total = comm + stamp + levy
        return {"commission": round(comm, 4), "stamp_duty": round(stamp, 4),
                "transfer": 0.0, "levy": round(levy, 4), "total": round(total, 4)}
    # A 股：股票 vs 场内基金
    comm = max(value * float(f["a_commission_rate"]), float(f["a_commission_min"]))
    stamp = 0.0 if is_fund(code, name) else (
        value * float(f["a_stamp_duty"]) if side == "sell" else 0.0)
    transfer = value * float(f["transfer_fee"])
    total = comm + stamp + transfer
    return {"commission": round(comm, 4), "stamp_duty": round(stamp, 4),
            "transfer": round(transfer, 4), "levy": 0.0, "total": round(total, 4)}



# ---------------- 交易规则（T+0/T+1、最小买入单位） ----------------
# 为什么必须守：改成盘中每 30 分钟判断后，一天会成交很多次。而 A 股股票是
# T+1 —— 当天买的当天卖在真实市场根本做不到。之前「盘后只判一次」时这个问题
# 被掩盖了（一天最多一次决策，买和卖不会同时发生）；现在不守就等于让模拟盘
# 干出真实盘做不到的交易，胜率/收益率统计直接失真。
#
# 品种判定只能靠代码前缀 + 名称关键词（本地没有品种主数据）。所以做成
# 「自动判定 + 配置强制覆盖」，判错了能在 config.yaml 里一行改回来。

# 名称里出现这些词 → T+0（当日可卖）。境内股票型 ETF 不在此列。
_T0_NAME_HINTS = (
    "货币", "日利", "添益", "理财", "现金", "货币基金",
    "国债", "债", "信用债", "同业存单", "可转债", "短融", "地方债",
    "黄金", "白银", "商品", "原油", "期货", "豆粕", "有色",
    "纳指", "标普", "日经", "德国", "法国", "沙特", "巴西",
    "中概", "互联", "港股", "恒生", "香港", "海外", "全球", "国际",
    "美元", "亚太", "东南亚", "欧洲", "日本", "越南", "印度",
    "QDII", "LOF", "分级", "货币型", "债", "REIT",
)
# 名称里出现这些词 → 明确是境内股票型，强制 T+1（优先级高于上面的 T0 词表，
# 因为「港股科技ETF」里有"港股"但也可能实际跟踪港股——那个确实是 T0；
# 而「军工龙头ETF」这种境内股票型必须 T1）
_T1_NAME_HINTS = ("沪深300", "中证500", "中证1000", "上证50", "科创50",
                  "创业板", "军工", "白酒", "医药", "半导体", "芯片", "新能源")


def market_of(code: str) -> str:
    """港股 / 沪 / 深。与 app._tx_symbol 的判定保持一致。"""
    c = (code or "").strip()
    if len(c) == 5 and c.isdigit():
        return "hk"
    if c.startswith(("6", "9", "5")):
        return "sh"
    return "sz"


def is_star_market(code: str) -> bool:
    """科创板 688xxx / 689xxx（科创板 CDR）。"""
    return (code or "").startswith(("688", "689"))


def is_bse(code: str) -> bool:
    """北交所 8xxxxx / 4xxxxx（原新三板精选层）。"""
    return (code or "").startswith(("8", "4")) and len(code or "") == 6


def is_t_plus_0(code: str, name: str = "") -> bool:
    """该品种是否 T+0（当日买入当日可卖）。

    - 港股：全部 T+0
    - 货币/债券/黄金/商品/跨境(QDII) ETF 与 LOF：T+0
    - 境内股票型 ETF、A股股票、科创板、北交所：T+1
    """
    code, name = (code or "").strip(), (name or "").strip()
    override = _rule_overrides()
    for o in override["t0"]:
        if o and (o == code or o in name):
            return True
    for o in override["t1"]:
        if o and (o == code or o in name):
            return False
    if market_of(code) == "hk":
        return True
    upper = name.upper()
    for hint in _T1_NAME_HINTS:          # 境内股票型先判，避免被 "债/港股" 等词误伤
        if hint in name:
            return False
    for hint in _T0_NAME_HINTS:
        if hint in name or hint in upper:
            return True
    return False


def buy_shares_for(code: str, name: str, budget: float, price: float) -> int:
    """按该品种的申报规则，算出能用 budget 买多少股（0 = 买不起/不合规）。

    - 主板/创业板/ETF/LOF：100 股整数倍
    - 科创板 688/689：最少 200 股，超出部分 1 股递增（所以用整除而不是向下取整到 100）
    - 北交所：最少 100 股，1 股递增
    港股按 100 股的默认手数（本地没有每只港股的具体 board lot 数据）。
    """
    if price <= 0 or budget <= 0:
        return 0
    raw = int(budget / price)
    if is_star_market(code):
        return raw if raw >= 200 else 0            # 不足 200 股直接放弃，不下废单
    if is_bse(code):
        return raw if raw >= 100 else 0
    lots = raw // 100
    return lots * 100 if lots >= 1 else 0


_OVERRIDE_CACHE: dict = {}


def _rule_overrides() -> dict:
    """从 config 读 tplus0_extra / tplus1_extra，按内容缓存（内容变了自动重读）。"""
    try:
        import yaml
        from pathlib import Path
        p = Path(__file__).resolve().parent / "config.yaml"
        raw = p.read_text(encoding="utf-8")
        paper = (yaml.safe_load(raw) or {}).get("paper") or {}
        sig = (str(paper.get("tplus0_extra")), str(paper.get("tplus1_extra")))
    except Exception:
        sig = ("", "")
    if _OVERRIDE_CACHE.get("sig") != sig:
        def _split(v):
            return [x.strip() for x in str(v or "").replace("，", ",").split(",") if x.strip()]
        _OVERRIDE_CACHE["sig"] = sig
        _OVERRIDE_CACHE["t0"] = _split(sig[0])
        _OVERRIDE_CACHE["t1"] = _split(sig[1])
    return {"t0": _OVERRIDE_CACHE.get("t0", []), "t1": _OVERRIDE_CACHE.get("t1", [])}


def sellable_shares(cur, code: str, name: str, today: str) -> tuple[int, int, str]:
    """今天真正能卖多少股。返回 (可卖, 持仓, 说明)。

    A 股 T+1：当天买入的部分当天不可卖，但**昨天及更早买的那部分可以卖**
    （所以不是「有买入就全部不可卖」，是按买入日期分层算）。
    港股/T+0 品种：全部可卖。
    """
    cur.execute("""SELECT trade_date, side, shares FROM sa_paper_trades
                   WHERE code = %s AND side IN ('buy','sell')
                   AND status <> 'skipped' ORDER BY id""", (code,))
    rows = cur.fetchall()
    total = 0
    today_buy = 0
    for r in rows:
        d = str(r[0])[:10] if not isinstance(r[0], dict) else str(r["trade_date"])[:10]
        side = r[1] if not isinstance(r[0], dict) else r["side"]
        sh = int(r[2] or 0) if not isinstance(r[0], dict) else int(r["shares"] or 0)
        if sh <= 0:
            continue
        if side == "buy":
            total += sh
            if d == today:
                today_buy += sh
        else:
            total = max(0, total - sh)          # 简化：卖出不区分日期
    if is_t_plus_0(code, name):
        return total, total, "T+0 当日可卖"
    locked = min(today_buy, total)
    free = total - locked
    if locked > 0:
        return free, total, f"T+1：今日买入的 {locked} 股当日不可卖"
    return free, total, "T+1：可卖昨日及更早持仓"


ANALYST_PROMPT = """\
你是一支合并分析团队（技术面+消息面+基本面视角），为一支股票做简短投资分析。
用户会给你结构化上下文：实时行情、近60日K线摘要（涨跌幅/回撤/量能）、近期新闻
标题（已按利好/利空标记）、解禁/增发事件、大盘量能概况、历史决策复盘经验。

必须依次输出以下五节（缺一不可）：
①技术面：引用K线摘要的具体数字（如「现价距20日高点回撤8.2%」「近5日累计+3.1%」）
②消息面：引用新闻标题并区分利好/利空；无新闻就明说
③看多论点：3 条
④看空论点：3 条
⑤裁决：Buy / Overweight / Hold / Underweight / Sell 之一 + 一句话理由

规则：数字必须来自上下文，禁止编造；每条论点须指回具体证据。总长 300 字以内，中文。"""

TRADER_PROMPT = """\
你是交易员，把分析师报告转化为具体交易决策。你会得到：分析报告 + 账户现状
（现金、该股已有持仓与浮盈、单票仓位上限、总资产）。

只输出一个 JSON 代码块，不要其他文字：
```json
{"action":"buy|sell|hold","confidence":1-10,"target_value_pct":1-20,
 "stop_loss_pct":2-15,"expected_up_pct":1-40,"hold_days":1-20,
 "reasoning":"2-4句操作理由"}
```
字段含义：
- action：buy=买入（用现金按建议仓位），sell=清仓该股已有持仓，hold=观望不动
- target_value_pct：本次买入动用资金占总资产百分比（1-20）
- stop_loss_pct：止损线距买入价的百分比（2-15）
- expected_up_pct：**目标涨幅**（1-40）。涨到这个位置是**离场触发**之一，
  不是修饰词。系统会用它和 confidence、stop_loss_pct 合成风险收益比，
  在现金不够分给所有买入机会时按这个比值从高到低决定先买哪只。
- **hold_days：计划持有几个交易日（1-20）。这笔的离场时间是按它算的**，
  不是全局固定值。买入理由里说的兑现周期，多久就该复核一次，就填多少：
  · 博「短期反弹」的填 2~3（反弹几天不兑现就是判断错了）
  · 趋势/业绩驱动的填 10~20
  · 拿不准就填 5~8
  **到期末若你的判断仍然成立（没破止损、趋势没坏），系统会让你继续拿着；
  只有判断被证伪了才会平仓。** 所以填得准比填得小更有利。
- reasoning：必须引用报告和账户数据的具体数字说明为什么是这笔交易而不是相反

硬性纪律：现金不足时 action 必须是 hold；没有已有持仓时不能 sell；
必须严格遵守随附的【交易规则约束】——T+1 品种当日买入的份额当日不可卖，
被锁定时请直接给 hold，不要规划卖不掉的单；
**卖出时 hold_days 仍需填（写你预期这只回到什么位置、多久）**；
无充分依据倾向 hold——模拟交易亏的是后续统计的胜率，乱动比不动差。
全部用中文输出（含 reasoning 字段）。"""

REFLECTOR_PROMPT = """\
你是交易复盘员。一笔模拟交易已到期平仓，你会得到：当时的**买入理由原文**、
分析报告要点、入场价→结算价收益、同期基准收益、超额收益 alpha，以及
这笔当时**计划持有几个交易日**。

核心任务不是「赚没赚」，而是「**当初说的那件事发生了吗**」。

请按顺序回答：
1. **论点核验**：从买入理由里挑出**最具体的那条可验证的判断**
   （例如「近3日累计上涨1.7%显示短期反弹动能」「量能仅为5日均量0.7倍，
   上行空间受限」「大股东质押率下降」）。对照实际走势回答：
   它**兑现了 / 没兑现 / 无法判断**。必须引用理由原文里的数字。
2. **alpha 说明什么**：跑赢/跑输基准，是否与上面那条判断的方向一致
   （判断对了但 alpha 为负，说明择时对、时点不对；反之亦然）。
3. **持有期是否配得上**：这笔计划持 N 个交易日，实际到期收益是正是负。
   若论点本该更早兑现却被多拿了几日拖累，或本该被止损却拖到期才平，
   明确指出。
4. **一条可操作的修正**：下次同类判断该改什么（改持有期 / 改止损 / 改卖点）。

重要：
- 持有窗口只有几个交易日，可能短于论点的兑现周期 —— 若无法评判，
  就直说「窗口太短无法判断」，**不要硬编结论**。
- 不要用「赚了就是判断对」倒推。方向对错与盈亏是两件事。
- 只输出经验文本本身，中文，不要客套话。"""


# ---------------- 免费数据封装 ----------------

def benchmark_symbol(code: str) -> str:
    """TradingAgents benchmark_map 的本地版：A股按交易所取上证/深成指，港股取恒指。
    返回腾讯符号（供东财 _em_secid / 腾讯 fqkline 共用）。
    港股代码：5 位且首位为 0（00700/02513），或 4 位（0700）——与 A 股 6 位区分。"""
    if len(code) == 5 and code.startswith("0"):
        return "hkHSI"
    if code.startswith("hk"):
        return "hkHSI"
    if code.startswith(("0", "3")) and len(code) == 6:   # 深市 000/002/300
        return "sz399001"
    return "sh000001"


def fetch_kline_ohlcv(em_kline_fn, symbol: str, days: int = 60) -> list[dict]:
    """近 N 个交易日 OHLCV（东财 f51-f57，升序）。供决策上下文摘要。

    em_kline_fn = app._em_kline_fields(symbol, days, fields)。
    返回 [{date, open, close, high, low, vol, amount}]。
    """
    rows = em_kline_fn(symbol, days, EM_FIELDS_OHLCV)
    out = []
    for k in rows:
        p = k.split(",")
        if len(p) < 7:
            continue
        try:
            out.append({"date": p[0][:10], "open": float(p[1]), "close": float(p[2]),
                        "high": float(p[3]), "low": float(p[4]),
                        "vol": float(p[5]), "amount": float(p[6])})
        except ValueError:
            continue
    return out


def fetch_close_series(em_kline_fn, symbol: str, days: int = 30) -> dict:
    """近 N 个交易日收盘价序列 {date: close}。

    2026-10-22 起本机不再直连任何行情源：`em_kline_fn` 走 101 `/kline`，
    主源东财、**101 侧**兜底腾讯 newfqkline。取不到返回 {}（调用方留 pending 重试）,
    **不在本机再挂一条备用链路** —— 两条路字段口径不同，出问题时反而更难发现。
    """
    rows = fetch_kline_ohlcv(em_kline_fn, symbol, days)
    return {r["date"]: r["close"] for r in rows}


def fetch_ohlcv(em_kline_fn, symbol: str, days: int = 60) -> list[dict]:
    """近 N 个交易日完整 OHLCV（同上，单一路径经 101）。"""
    return fetch_kline_ohlcv(em_kline_fn, symbol, days)


def atr_pct(bars: list[dict], period: int = 14) -> float | None:
    """ATR(period) 占现价的百分比 —— 止损宽度的波动率依据。

    真波幅 TR = max(H-L, |H-前收|, |L-前收|)，ATR 取近 period 日均值，
    再除以现价得到百分比，便于跨价位比较。

    为什么必须有它：固定百分比止损对高波动个股就是随机数发生器。
    日均振幅 6% 的票，一天内触及 5% 止损的概率约 18%（障碍穿越一阶近似），
    即每 5~6 笔就有 1 笔被纯噪声扫掉。止损宽度要跟波动率挂钩才谈得上风控。

    数据不够（<period+1 根）返回 None，调用方退回固定百分比。
    """
    if not bars or len(bars) < min(period, 5) + 1:
        return None
    trs: list[float] = []
    prev_close = None
    for b in bars:
        try:
            h, l, c = float(b["high"]), float(b["low"]), float(b["close"])
        except (KeyError, TypeError, ValueError):
            return None
        if prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        prev_close = c
    if len(trs) < min(period, 5) + 1:
        return None
    window = trs[-period:] if len(trs) >= period else trs
    last = float(bars[-1]["close"] or 0)
    if last <= 0:
        return None
    return sum(window) / len(window) / last * 100


def vol_adjusted_stop(bars: list[dict], conf: dict) -> tuple[float | None, str]:
    """按波动率给止损宽度，返回 (止损%, 说明)。未启用或数据不足返回 (None, "")。

    止损% = max(k × ATR%, floor)。floor 兜底是因为 ATR 有个危险特性：
    低波动期 ATR 会很小，于是止损被压得极窄，然后波动率一扩张就必然被打掉。
    「低波动常常是暴风雨前的平静」——所以要设下限。
    """
    k = float(conf.get("atr_stop_k") or 0)
    if k <= 0:
        return None, ""
    ap = atr_pct(bars)
    if not ap:
        return None, ""
    floor = float(conf.get("atr_stop_floor_pct") or 0)
    stop = max(k * ap, floor)
    return stop, (f"ATR14={ap:.2f}%×{k:g}={k * ap:.2f}%，"
                  f"下限 {floor:g}% → 止损 {stop:.2f}%")


def chase_check(bars: list[dict], conf: dict) -> str:
    """追高闸门：命中返回原因串（禁止新开仓），未命中返回 ""。

    两条独立的判据，命中任一即拦：
      - 近 20 日涨幅 > max_chase_pct20      —— 已经涨太多，向上空间被压缩
      - 距 20 日最高价回撤 < max_high_prox_pct —— 紧贴高位，获利盘随时兑现

    这两条用的都是 _kline_summary 已经在算的数字，信息包里本来就有 ——
    问题从来不是「没采到」，而是「采到了但没有硬约束去挡」。
    实证：06658 溜溜梅 20 日涨 37.7%、距高点回撤 12.4%，隔夜止损 8.98%。
    """
    if len(bars) < 10:
        return ""
    closes = [b["close"] for b in bars]
    last = closes[-1]
    lim20 = float(conf.get("max_chase_pct20") or 0)
    lim_prox = float(conf.get("max_high_prox_pct") or 0)
    if lim20 <= 0 and lim_prox <= 0:
        return ""
    hits = []
    # 判据一：近 20 日涨幅。这个是对的 —— 溜溜梅 +37.7% 会被拦，
    # 而茅台 -5.0%、宁德 -20.8% 不会。它衡量「已经涨了多少」。
    if lim20 > 0 and len(closes) > 20:
        rise = (last / closes[-21] - 1) * 100
        if rise > lim20:
            hits.append(f"近20日已涨 {rise:+.1f}%（>{lim20:g}%）")
    # 判据二：**涨幅大** AND 紧贴近期高点。两个条件必须同时成立。
    #
    # 2026-09-29 修正：第一版写成「距 20 日最高价回撤 < 15% 就拦」，实测把
    # 14 只票里的 10 只全拦了 —— 茅台、五粮液、平安银行无一幸免。原因是
    # 这个判据**根本区分不了「高位强势股」和「温和下跌股」**：任何票只要近
    # 20 天没创新高就必然满足（跌 5% 的茅台离前高只有 7.8% 回撤）。
    # 真正要拦的是「涨了很多**且**还在高位」，两个条件缺一不可。
    if lim_prox > 0 and len(closes) > 20:
        rise = (last / closes[-21] - 1) * 100
        high20 = max(b["high"] for b in bars[-20:])
        if high20 > 0 and rise > 0:
            dd = (last / high20 - 1) * 100
            if dd > -lim_prox and rise >= min(lim_prox, 10):
                hits.append(f"近20日涨 {rise:+.1f}% 且距20日高点仅回撤 "
                            f"{dd:.1f}%（<{lim_prox:g}%，高位）")
    return "；".join(hits)


def _kline_summary(bars: list[dict]) -> str:
    """近60日K线摘要文本：区间涨跌幅、20日高点回撤、量能倾向。"""
    if len(bars) < 10:
        return "（K线数据不足）"
    closes = [b["close"] for b in bars]
    last = closes[-1]
    def pct(n):
        return f"{(last / closes[-n - 1] - 1) * 100:+.1f}%" if len(closes) > n else "—"
    high20 = max(b["high"] for b in bars[-20:])
    dd = (last / high20 - 1) * 100
    vols = [b["vol"] for b in bars if b["vol"]]
    vol_note = "—"
    if len(vols) >= 6 and vols[-1]:
        avg5 = sum(vols[-6:-1]) / 5
        vol_note = ("放量" if vols[-1] > avg5 * 1.3
                    else "缩量" if vols[-1] < avg5 * 0.7 else "平量")
        vol_note += f"（今日量为5日均量的 {vols[-1] / avg5:.1f} 倍）"
    lo60 = min(b["low"] for b in bars)
    return (f"最新收盘 {last:g}；近5日 {pct(5)}、近10日 {pct(10)}、近20日 {pct(20)}；"
            f"距近20日最高 {high20:g} 回撤 {dd:.1f}%；近60日最低 {lo60:g}；量能：{vol_note}")


# ---------------- LLM 调用（照抄 llm_advisor 两段式） ----------------

def _llm_call(system_prompt: str, user_text: str, max_tokens: int = 0,
              extra: str = "", task: str = "") -> str:
    """两段式调用：base_url 非空（代理网关）直接 basic；官方端点先试 full。
    与 llm_advisor.ask_advice 同款降级与 refusal 检查。失败抛 RuntimeError。

    `max_tokens=0` = **读全局配置** `llm.max_tokens`（config.yaml，前端可改）。
    这里原来写死 1500 且网页无从调整，报告被截断就成了「LLM 只写了这么多」的
    错觉（实测 35 篇里 32 篇结尾断在半句）。显式传正数仍可覆盖。

    `task` = 模型档位（fast/standard/deep，见 llm_advisor.model_for）。为空则沿用
    `llm.model`（老行为不变）。

    ⚠️ 这里的客户端超时原来**写死 120 秒**，而网关退化时单次要 46~360 秒 ——
    实测 2026-10-13 决策成片报 `APITimeoutError`（决策失败 ≠ 降级成 hold，
    是这只票这一轮**没有决策**）。已改为读 `llm.timeout`（默认 420）。
    """
    import llm_advisor
    conf = llm_advisor.load_llm_conf()
    if task:
        picked = llm_advisor.model_for(task, conf)
        if picked:
            conf = dict(conf)
            conf["model"] = picked
    if not max_tokens:
        try:
            max_tokens = int(conf.get("max_tokens") or 0)
        except (TypeError, ValueError):
            max_tokens = 0
    if not max_tokens:
        max_tokens = 8000          # 配置缺失/非法时的兜底
    if not conf["api_key"]:
        raise RuntimeError("未配置 LLM api_key（config.yaml llm 段或环境变量）")
    try:
        llm_timeout = float(conf.get("timeout") or 0) or 420.0
    except (TypeError, ValueError):
        llm_timeout = 420.0
    from anthropic import Anthropic
    kwargs = {"api_key": conf["api_key"], "timeout": llm_timeout,
              "max_retries": 2}
    if conf.get("base_url"):
        kwargs["base_url"] = conf["base_url"]
    client = Anthropic(**kwargs)
    messages = [{"role": "user", "content": user_text + (extra or "")}]
    msg, errors = None, []
    attempts = []
    if not conf.get("base_url"):
        attempts.append(("full", dict(thinking={"type": "adaptive"},
                                       betas=["server-side-fallback-2026-07-01"])))
    attempts.append(("basic", None))
    for label, extra in attempts:
        try:
            if label == "full":
                msg = client.beta.messages.create(model=conf["model"], max_tokens=max_tokens,
                                                   system=system_prompt, messages=messages,
                                                   **extra)
            else:
                msg = client.messages.create(model=conf["model"], max_tokens=max_tokens,
                                              system=system_prompt, messages=messages)
            break
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
    if msg is None:
        raise RuntimeError(f"LLM 调用失败: {' | '.join(errors)}")
    if msg.stop_reason == "refusal":
        raise RuntimeError("请求被安全策略拒绝（stop_reason=refusal）")
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    if not text:
        raise RuntimeError(f"LLM 返回空内容（stop_reason={msg.stop_reason}）")
    # 截断信号必须留下来（2026-10-11 加）：原来只判 refusal / 空内容，
    # `stop_reason == "max_tokens"` 被**直接丢掉** —— 报告写到一半被切断，
    # 代码照样当正常结果存库、照常展示，看起来就是「LLM 只写了这么多」，
    # 和展示层的截断混在一起，根因完全分不清。
    # 实测 35 篇买入报告里 32 篇结尾卡在半个字上（如 3187 字那篇停在「…属」）。
    global _LLM_LAST_STOP
    _LLM_LAST_STOP = {"reason": msg.stop_reason or "", "text_len": len(text)}
    return text


def llm_truncated(text: str = "") -> bool:
    """上一次 LLM 调用是否撞上 max_tokens（text 传空则只看最近一次）。"""
    return _LLM_LAST_STOP.get("reason") == "max_tokens"


def _extract_json(text: str) -> dict | None:
    """四级容错解析交易员 JSON。

    1. 剥 ```json 围栏
    2. 首尾大括号截取
    3. 单引号修复
    4. **截断修复 + 逐字段提取**（2026-10-04 加）

    第 4 级的必要性：`nvidia/nemotron-3-ultra-550b-a55b` 对「只输出 JSON」的
    指令**服从性抖动** —— 实测同一个 prompt、同一个 max_tokens=1500，
    有时直出 230 字符 JSON（解析成功），有时先写 4000+ 字符英文思维链，
    写到 `Final JSON` 就撞上 max_tokens 被截断（JSON 一个字都没有）。
    实测 15 只票里有 5 只这样，全部静默降级成 hold（信心 1）——
    **比报错更危险，因为看不出发生过**。

    注意：这**不是** max_tokens 太小。四档实测（1500/3000/6000/12000）
    都能正常直出 JSON，输出仅 230~278 字符。问题是模型行为不稳定，
    所以只能在**解析侧**兜底，不能靠调大 max_tokens 解决。
    """
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if not m:
        s, e = text.find("{"), text.rfind("}")
        if s >= 0 and e > s:
            m = type("M", (), {"group": staticmethod(lambda g, _s=s, _e=e: text[_s:_e + 1])})()
        else:
            # 没有配对的 } —— 很可能是被 max_tokens 截断，尝试修复
            return _extract_truncated_json(text)
    try:
        d = json.loads(m.group(1))
        return d if isinstance(d, dict) else None
    except json.JSONDecodeError:
        try:  # 单引号修复
            fixed = m.group(1).replace("'", '"')
            d = json.loads(fixed)
            return d if isinstance(d, dict) else None
        except json.JSONDecodeError:
            return _extract_truncated_json(text)


def _extract_truncated_json(text: str) -> dict | None:
    """从**被截断**的输出里抢救交易员 JSON 的可用字段。

    只取**标量字段**（action/confidence/target_value_pct/stop_loss_pct/
    expected_up_pct）。
    reasoning 是自由文本、几乎总是被截断的那部分 —— 抢救不到就置空，
    由 _validate_decision 填「（未给出理由）」。宁可少一个字段，
    也不要因为最后一条 reasoning 没写完就丢掉整个 action=buy/sell。

    判据：必须**四个字段里至少拿到 action**，否则返回 None
    （宁可降级 hold，也不要凭空猜一个方向）。
    """
    out: dict = {}
    for key in ("action", "confidence", "target_value_pct", "stop_loss_pct",
                "expected_up_pct"):
        # 匹配 "key": value 或 "key":{...}（只取标量，忽略复杂值）。
        # 值必须**非空**：`[^",}]+` 会匹配到空串，于是 "{}" 里的 "action" 之后
        # 什么也没取到却仍被记进 out，造出一个「有 action 的假 dict」。
        m = re.search(rf'"{key}"\s*:\s*"?([^",}}]+)"?', text)
        if m and m.group(1).strip():
            out[key] = m.group(1).strip()
    # reasoning 单独找：截断时可能只抓到开头一句
    m = re.search(r'"reasoning"\s*:\s*"([^"]+)', text)
    if m:
        r = m.group(1).strip()
        if r:
            out["reasoning"] = r[:1500] + ("…（原文被 max_tokens 截断）" if len(r) > 1500 else "")
    # 只有 action 是**有效枚举值**才算抢救成功 —— 否则宁可不猜
    if str(out.get("action", "")).lower() not in ("buy", "sell", "hold"):
        return None
    out["_recovered_from_truncation"] = True
    return out


def _clip(v, lo, hi, default):
    try:
        return max(lo, min(float(v), hi))
    except (TypeError, ValueError):
        return default


def _validate_decision(d: dict) -> dict | None:
    """交易员 JSON 二次校验：enum/数值范围 clip，不合格返回 None（降级 hold）。

    expected_up_pct 允许缺省（hold/sell 本就不需要）。缺了不报错，交给 roi_score
    走 confidence 兜底 —— 截断输出和旧格式决策都必须能继续参与排序，不能因为
    少一个字段整笔买单被丢掉。
    """
    action = str(d.get("action", "")).lower().strip()
    if action not in ("buy", "sell", "hold"):
        return None
    up = d.get("expected_up_pct")
    try:
        up = None if up in (None, "") else _clip(up, 1, 40, None)
    except (TypeError, ValueError):
        up = None
    # hold_days（2026-10-11）：这笔**计划持有几个交易日**。
    # 加它的动因：原来离场只有 `config.holding_days` 一个全局日历计数器，
    # 买入理由里根本没���「打算持有多久」，于是离场与买入逻辑毫无关系 ——
    # 到期就无条件平仓。现在到期结算按**这笔自己的** hold_days 走，
    # 且先判断论点是否兑现。缺省用全局值（向后兼容：没有这个字段的旧决策
    # 行为与改动前完全一致）。
    hd = d.get("hold_days")
    try:
        hd = int(_clip(hd, 1, 20, 5)) if hd not in (None, "") else None
    except (TypeError, ValueError):
        hd = None
    return {
        "action": action,
        "confidence": int(_clip(d.get("confidence"), 1, 10, 5)),
        "target_value_pct": _clip(d.get("target_value_pct"), 1, 20, 5),
        "stop_loss_pct": _clip(d.get("stop_loss_pct"), 2, 15, 8),
        "expected_up_pct": up,
        "hold_days": hd,
        "reasoning": str(d.get("reasoning") or "")[:2000] or "（未给出理由）",
    }


def roi_score(decision: dict) -> float:
    """风险收益率比 —— 现金稀缺时决定「先买哪只」的唯一排序键。纯函数。

        ROI = (confidence/10) × (expected_up_pct / stop_loss_pct)
              胜率代理        赔率                    = 每单位风险的理论期望值

    为什么是这三项相乘而不是只看赔率：赔率高但只有三成把握的机会，期望值低于
    赔率平平但有八成把握的。把胜率乘进去才是「风险收益率」而不是「odds」。

    ⚠️ confidence 是「把握度」而非真实胜率，这里拿它当胜率代理是有意的简化，
    已在 Prompt 里要求交易员对每笔单独给出把握度。expected_up_pct 缺失时
    （截断/旧格式）**回退成 confidence** —— 此时退化为「把握度/止损幅度」，
    仍是合理的单调排序，不会因为缺字段把买单扔掉。
    """
    conf = _clip(decision.get("confidence"), 1, 10, 5) / 10.0
    stop = _clip(decision.get("stop_loss_pct"), 2, 15, 8)
    up = decision.get("expected_up_pct")
    if not isinstance(up, (int, float)) or up <= 0:
        up = conf * 10          # ≈ 0.1~1.0 的比率，与有值时同量纲
    return conf * (float(up) / float(stop))


# ---------------- 账户与持仓（流水推导，不建持仓表） ----------------

def _account_row(cur) -> dict | None:
    cur.execute("SELECT initial_cash, cash, total_value FROM sa_paper_account WHERE id = 1")
    r = cur.fetchone()
    if not r:
        return None
    if isinstance(r, dict):    # RealDictCursor
        vals = (r["initial_cash"], r["cash"], r["total_value"])
    else:
        vals = tuple(r)
    return {"initial_cash": float(vals[0]), "cash": float(vals[1]),
            "total_value": float(vals[2]) if vals[2] is not None else float(vals[0])}


def _derive_paper_positions(cur) -> dict[str, dict]:
    """从 sa_paper_trades buy/sell 流水推导持仓 {code: {shares, cost, name}}。

    与真实持仓 sa_trades→_derive_holdings 同思路：buy 累加加权成本，
    sell 按移动平均成本核减。auto_close 的卖出行同样参与推导。

    成本的定义是**净投入**：买入时把该笔手续费也算进成本（cost = 成交额+费用），
    卖出时按净回款（成交额-费用）核减。这样 pnl_pct 反映的是「扣除全部摩擦后」
    的真实盈亏，而不是价差本身 —— 否则总资产和持仓收益永远对不上。
    """
    cur.execute(
          "SELECT code, name, side, shares, price, fee_total, trade_date "
          "FROM sa_paper_trades "
        "WHERE side IN ('buy','sell') AND status <> 'skipped' "
        "ORDER BY id")
    pos: dict[str, dict] = {}
    for row in cur.fetchall():
        if isinstance(row, dict):
            code, name, side = row["code"], row["name"], row["side"]
            shares, price, fee = row["shares"], row["price"], row["fee_total"]
            tdate = row["trade_date"]
        else:
            code, name, side, shares, price, fee = row[:6]
            tdate = row[6] if len(row) > 6 else None
        shares, price = int(shares or 0), float(price or 0)
        fee = float(fee or 0)
        if shares <= 0 or price <= 0:
            continue
        p = pos.setdefault(code, {"shares": 0, "cost": 0.0, "name": name,
                                  "entry_date": None})
        if side == "buy":
            net = price * shares + fee          # 净投入含买入费用
            # 持仓均价与「加权平均买入日」同步更新 —— alpha 的基准起点
            # 要用它。只记首次买入日不够：加仓后真实持有期已变长，用
            # 最早那天算会把基准区间拉长、系统性低估超额收益。
            if p["entry_date"] and tdate:
                p["entry_date"] = _weighted_date(p["entry_date"], p["shares"],
                                               tdate, shares)
            elif tdate:
                p["entry_date"] = tdate
            p["cost"] = (p["cost"] * p["shares"] + net) / (p["shares"] + shares)
            p["shares"] += shares
        else:
            sell = min(shares, p["shares"])
            p["shares"] -= sell
            if p["shares"] <= 0:
                p["shares"], p["cost"] = 0, 0.0
                p["entry_date"] = None
    return {c: p for c, p in pos.items() if p["shares"] > 0}


# ---------------- 决策流水线 ----------------

SOCIAL_CAVEAT = (
    "⚠️ 以下是**社媒内容**（公众号 / B站动态与评论 / 微博 / X），非权威信息："
    "可能失真、被操纵、断章取义，也可能是股吧闲聊。它的证据等级**低于公告、"
    "财报与持牌媒体新闻** —— 可作为「市场情绪与题材热度」的参考，不要当作事实依据，"
    "更不要因为某条社媒内容就改变对基本面的判断。若某条内容与新闻或公告矛盾，"
    "一律以新闻公告为准。"
)


def _social_block(social: dict) -> str:
    """把社媒三层信号渲染进决策上下文。

    分三层给 LLM，语义完全不同，不能混在一堆里：
      ① 直呼本股      —— 高可信，直接相关
      ② 命中配置的概念 —— 中可信，反映本股所属板块的动向
      ③ 全市场热度    —— **仅供参考**，由 LLM 自行判断「这个题材与本股有无关系」

    第③层是主力：社媒讲的是板块概念而非公司全名（实测按公司名匹配社媒内容
    命中率为 0.0%：「PCB龙头，直线封涨停」里没有任何一个自选股的公司名），
    让 LLM 做语义判断比任何静态映射表都准，而且天然没有假阳性。
    """
    lines = ["【社媒信号（公众号 / B站 / 微博 / X）】", SOCIAL_CAVEAT]
    d = social.get("direct") or []
    if d:
        lines.append("① 近期直接提到本公司的内容：")
        lines += ["- " + x for x in d]
    else:
        lines.append("① 近期没有直接提到本公司的社媒内容。")
    c = social.get("concept") or []
    if c:
        lines.append("② 命中本股所属概念/板块的内容：")
        lines += ["- " + x for x in c]
    else:
        lines.append("② 该股未配置概念词（social_keys），或近期无相关内容。"
                     "如需启用，请在自选股里给该股填概念词。")
    h = social.get("hot") or []
    if h:
        lines.append("③ 全市场社媒热度榜（**与本股未必相关**，请自行判断题材能否映射到"
                     "本股；只在你认为确有关联时才写进理由）：")
        lines += ["- " + x for x in h]
    else:
        lines.append("③ 近期无社媒热度内容。")
    n = social.get("note")
    if n:
        lines.append("（采集说明：%s）" % n)
    return "\n".join(lines)


def _build_context(stock: dict, quote: dict, bars: list[dict],
                   news: list[dict], events: list[dict],
                   market_note: str, account: dict, positions: dict,
                   past_context: str, conf: dict, social: dict | None = None,
                   event_news: list[dict] | None = None) -> str:
    ctx = [
        f"【股票】{stock['name']}（{stock['code']}）",
        f"【实时行情】现价 {quote.get('price') or '—'}，"
        f"今日 {(quote.get('change_pct') if quote.get('change_pct') is not None else '—')}%，"
        f"总市值 {quote.get('market_cap') or '—'}亿",
        f"【近60日K线摘要】{_kline_summary(bars)}",
    ]
    # RSI 状态（2026-11-16 用户要求「做到RSI」）：Wilder RSI(14) 纯注记，
    # 提示类默认开（paper.rsi_inject）。只给 LLM 交易员一个可核的数值状态，
    # 不给结论——结论仍由 LLM 自己下。
    if conf.get("rsi_inject", True):
        try:
            import tech_ind
            _rs = tech_ind.rsi_state(bars)
            if _rs.get("rsi") is not None:
                d = _rs.get("delta")
                ctx.append(
                    f"【RSI{_rs['period']}】{_rs['rsi']:.1f}（{_rs['label']}"
                    + (f"；较前一交易日 {d:+.1f}" if d is not None else "")
                    + "；≥70 超买、≤30 超卖，仅参考状态非交易信号）")
        except Exception as exc:                    # noqa: BLE001
            print(f"[paper] RSI 注入失败（跳过）: {exc}", flush=True)
    if market_note:
        ctx.append(f"【大盘量能概况】{market_note}")
    if news:
        ctx.append("【近7日新闻（已标记利好/利空，评级/目标价类优先；"
                   "×N家=多家报道同一事，已合并）】")
        for n in news[:10]:
            tag = {"pos": "利好", "neg": "利空"}.get(n.get("sentiment") or "", "中性")
            dup = n.get("dup_count") or 1
            when = str(n.get("publish_time") or "")[:10]
            ctx.append(f"- [{tag}]{f'[{when}]' if when else ''} {n['title']}"
                       f"（{n.get('media') or n.get('source') or '媒体'}"
                       f"{f'，×{dup}家' if dup > 1 else ''}）")
        # 消息面判据摘要：与实盘买卖评审（trade_review）**同一份大脑**
        # （news_context，2026-11-14 用户裁决「不要再搞特殊」）—— 同一组
        # 权重常量、同一份数数逻辑。给 LLM 看的是方向中性的「两个方向各值
        # 多少分」，让它与实盘规则打分站在同一口径上，不是让它照抄结论。
        import news_context as _NC
        face = _NC.face_summary(news)
        if face:
            ctx.append(face)
    else:
        ctx.append("【近7日新闻】无相关新闻")
    # 解禁/禁售/锁定类**单独成块**，不与新闻抢 limit。
    # ⚠️ 为什么必须分开（2026-10-13 实测）：新闻块是 `ORDER BY publish_time
    # DESC LIMIT 10`，近 4 天就占满 12 个名额，而解禁讨论往往是**几周前**的帖子
    # —— 混在一起时它必然被挤掉（实测 12 条全在 10-09~10-13，解禁那条 09-13
    # 一次都没出现）。模型于是只看到「跌了 13%」，看不到「解禁期有争议」。
    if event_news:
        ctx.append("【解禁/禁售/锁定期讨论（事件类，非新增新闻；"
                   "描述的是当前仍生效的股份约束，可信度以公告为准）】")
        for n in event_news[:6]:
            # ⚠️ publish_time 从 DB 出来是 **datetime 对象**，不是字符串 ——
            #    直接 `[:10]` 会 TypeError 让整轮决策崩掉（渲染层绝不能弄丢数据）。
            #    `str()` 之后再切，前导 ISO 的前 10 位正好是 YYYY-MM-DD。
            when = str(n.get("publish_time") or "")[:10]
            ctx.append(f"- [{when}] {n['title']}"
                       f"（{n.get('media') or n.get('source') or '社区'}）")
    if events:
        ctx.append("【未来14日解禁/增发事件】")
        for e in events:
            ctx.append(f"- {e}")
    me = positions.get(stock["code"])
    ctx.append(f"【模拟账户现状】可用现金 {account['cash']:,.0f} 元，总资产 "
                f"{account['total_value']:,.0f} 元；"
                + (f"已持有该股 {me['shares']} 股，成本 {me['cost']:g}"
                   if me else "该股无持仓")
                + f"；单票仓位上限 {conf['max_position_pct']}%")
    if conf.get("_goal_line"):
        # 目标进度（收益率目标）。observe 模式也给 LLM 看，只是不加硬约束——
        # 让它知道这轮是朝着一个具体收益目标去的；constrain 且临期时会带
        # 「禁止开新仓」的明确指令（系统侧也真的会拒单）
        ctx.append(conf["_goal_line"])
    if social:
        ctx.append(_social_block(social))
    ctx.append(f"【历史决策复盘经验】\n{past_context}")
    return "\n".join(ctx)


def _factor_block(snap: dict, code: str) -> str:
    """单票因子暴露（Vibe 验证算子，样本内 IC 定向）。

    只描述「这只票在横截面上的风格位置」，**不是预测**。快照按市场各自成面板
    （A 股 / 港股），这里按代码自动取对应市场；缺失（无日线/面板不够）或快照
    不可用时返回空串，上下文里就不出现这一块 —— 因子只做第二意见，
    绝不能因为因子缺失/异常拖垮一只票的决策。
    """
    if not snap or not snap.get("ok"):
        return ""
    import factor_zoo as _fz
    key = _fz.normalize_code(code) or str(code)
    c = (snap.get("codes") or {}).get(key) or {}
    if c.get("missing") or c.get("composite") is None:
        return ""
    try:
        comp = float(c["composite"])
    except (TypeError, ValueError):
        return ""
    conf = _fz.CONF_LABEL.get(str(c.get("confidence") or ""), "—")
    themes = []
    for k, v in (c.get("theme_scores") or {}).items():
        try:
            themes.append((str(k), float((v or {}).get("z"))))
        except (TypeError, ValueError):
            continue
    themes.sort(key=lambda kv: -abs(kv[1]))
    t_txt = "、".join("%s %+.2f" % (_fz.THEME_LABEL.get(k, k), z)
                     for k, z in themes[:3] if abs(z) >= 0.3)
    mk = str(c.get("market_label") or _fz.MARKET_LABEL.get(
        str(c.get("market") or "a"), "A股"))
    return ("【因子暴露（Vibe 验证算子；方向为面板样本内 rank IC，不是预测）】\n"
            "- %s数据截至 %s：综合 z %+.2f（%s，%d/%d 个算子参与合成）｜%s\n"
            "- 这是横截面风格位置，不是明日涨跌预测。与你的判断同向时只作佐证；"
            "相悖时必须说明理由，不能仅凭它改变仓位。"
            % (mk, c.get("as_of") or snap.get("as_of") or "—", comp, conf,
               int(c.get("n_used") or 0), int(c.get("n_alphas") or 0),
               t_txt or "各主题接近中性"))


def position_limit_status(cur, conf: dict) -> dict:
    """当前持仓只数 vs 上限。0 / 未配 = 不限。

    「持仓」口径与 UI 一致：sa_paper_trades 里 buy/sell 流水推导出的
    shares>0 的标的（hold 行 shares=0 不算，skipped 不算）。
    """
    try:
        cap = int(conf.get("max_positions") or 0)
    except (TypeError, ValueError):
        cap = 0
    held = _derive_paper_positions(cur)
    n = len(held)
    # 目标临期收紧：禁止开新仓。算作 full（与持仓只数上限同一档），这样
    # _rule_brief 会把它写成硬约束、_execute_decision 也真的会拒单——
    # 只在 prompt 里叮嘱一句 LLM 未必听，拒单在代码里才靠得住
    frozen = bool(conf.get("_no_new_positions"))
    return {"held": n, "cap": cap, "codes": sorted(held),
            "unlimited": cap <= 0, "full": (cap > 0 and n >= cap) or frozen,
            "frozen": frozen,
            "room": (max(0, cap - n) if cap > 0 else None)}


def run_decisions(deps: dict, slot: str = "", only: set | None = None,
                  progress_fn=None, concurrency: int = 0,
                  anchor_code: str | None = None) -> dict:
    """为每只自选股生成买卖决策并按当前价成交（盘中每 30 分钟一轮）。

    两阶段（2026-10-05 改）：**先收集齐全部决策，再决定谁拿到现金**。
    以前是逐只「决策完立刻成交」，循环顺序来自 sa_watchlist 的 ORDER BY code，
    于是同轮多个 buy 候选时实际是「谁代码字典序靠前谁先拿到钱」。现在买入候选
    按 `roi_score`（胜率代理 × 赔率）降序执行，卖单先于买单释放现金，
    见 `_execute_plans`。

    slot：决策轮次标签（'HH:MM'）。同一 slot 内同股只决策一次（幂等），
    不同 slot 各自独立决策 —— 这是「每半小时判断一次」的落点。
    only：只判这些 code（None = 全部自选股）。盘中已持仓的票可只判持仓，
    省下 LLM 调用。
    逐股 try/except 隔离，一股失败不影响其余（仿新闻抓取循环）。
    返回 {date, slot, decided: [...], position_limit, skipped_by_limit}。

    progress_fn(done, total, code)：每判完一只回调一次（2026-10-14 加）。
    **纯观测**，不参与任何决策/成交逻辑；默认 None 时行为与从前逐字节一致。
    为什么需要它：一轮 43 只、每只 4~10 分钟（辩论开着）→ 整轮要好几小时，
    而 `record_cycle` 只在整轮结束的 finally 里写，于是「今日各轮记录」在
    轮次进行中**一直是空的**（用户 2026-10-14 报的现象）。

    anchor_code（2026-11-07 锚定模式）：传入时该票**永远进候选** —— 即使持仓
    已满、它又空仓（躲暴跌后要回补），也不会被「省 LLM 调用」的剔除逻辑挤掉；
    对应的成交层豁免见 `_execute_decision`。默认 None 时行为逐字节不变。

    **阶段一已并发化**（`decision_concurrency`，默认 6、上限 12；
    也可用 `concurrency=` 单独覆盖，主要给测试/临时调参用）。
    ⚠️ 并发只作用于「逐股决策」这一步；阶段二的成交仍然**严格串行**
    （`_execute_plans`），并且 `plans` 在进阶段二前已按 `sa_watchlist` 原序还原
    —— 否则卖出的成交顺序会随机，而**卖出没有 ROI 排序兜底**，
    「同输入必须同输出」的对账口径就破了。
    """
    get_conn = deps["get_conn"]
    conf = {**DEFAULTS, **(deps.get("conf") or {})}
    # 目标模式（paper_goal.py）：约束型目标在「临期未达标」时收紧单票上限并
    # 禁止开新仓。**只做减法**——落后时放大仓位是为了达标而加赌注，会把失败
    # 概率进一步推高；临期未达标真正该做的是别再把已有收益搭进去。
    # conf 上面刚 spread 成了本轮副本，改它不污染配置文件。
    try:
        import paper_goal
        _gnote = paper_goal.constrain_note(deps)
    except Exception as exc:
        print(f"[paper] 目标模式读取失败（忽略）: {exc}", flush=True)
        _gnote = None
    if _gnote:
        conf["_goal_line"] = paper_goal.context_line(deps)
        if _gnote.get("tighten"):
            _old = float(conf["max_position_pct"])
            conf["max_position_pct"] = min(_old, float(_gnote["position_cap_pct"]))
            conf["_no_new_positions"] = True
            print(f"[paper] 目标临期收紧：单票上限 {_old}% -> "
                  f"{conf['max_position_pct']}%，本轮禁止开新仓"
                  f"（目标 {_gnote['target_return_pct']:g}%，"
                  f"当前 {_gnote['return_pct']:+.2f}%，剩 {_gnote['days_left']} 天）",
                  flush=True)
    today = datetime.now().strftime("%Y-%m-%d")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=_real_dict_cursor(deps))
        cur.execute("SELECT code, name FROM sa_watchlist ORDER BY code")
        stocks = [dict(r) for r in cur.fetchall()]
        account = _account_row(cur)
        if account is None:  # 首次运行：初始化账户
            cur.execute(
                "INSERT INTO sa_paper_account (id, initial_cash, cash, total_value) "
                "VALUES (1, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (conf["initial_cash"],) * 3)
            conn.commit()
            account = {"initial_cash": conf["initial_cash"],
                       "cash": conf["initial_cash"], "total_value": conf["initial_cash"]}
        positions = _derive_paper_positions(cur)
        # 持仓只数上限：满了就把「还没持仓的票」从候选里剔掉。
        # 放这里而不是只在成交处拦，是为了**省 LLM 调用** —— 满仓时没必要
        # 再为新标的跑两次 LLM（每轮 35 只 × 2 次是主要成本）。
        # 已持仓的票仍然照判（要判断卖不卖），卖出不受上限影响。
        limit = position_limit_status(cur, conf)
        blocked_by_limit = set()
        if limit["full"]:
            # 锚定票豁免（paper_anchor）：空仓躲暴跌后回补是锚定使命的必须动作，
            # 不能被「持仓满剔未持仓」挤掉 —— 否则锚定票一旦空仓就永远回不来。
            # anchor_code=None（默认）时条件恒真，行为与从前逐字节一致。
            blocked_by_limit = {s["code"] for s in stocks
                                if s["code"] not in positions
                                and s["code"] != anchor_code}
            if blocked_by_limit:
                stocks = [s for s in stocks if s["code"] not in blocked_by_limit]
                print(f"[paper] 持仓已满 {limit['held']}/{limit['cap']}，"
                      f"本轮跳过 {len(blocked_by_limit)} 只未持仓标的（省 LLM 调用）",
                      flush=True)
        # 幂等守卫：**本 slot** 已决策过的股票集合（任何 side 都算）
        cur.execute("SELECT DISTINCT code FROM sa_paper_trades "
                    "WHERE trade_date::date = %s::date AND slot = %s", (today, slot))
        done = {r["code"] for r in cur.fetchall()}
    if only is not None:
        stocks = [s for s in stocks if s["code"] in only]
    # ---- 阶段一：逐只决策，**不成交** ----
    # 决策与成交必须分开，因为「先买哪只」需要看到同轮**所有** buy 候选才能排。
    # 以前是决策完立刻成交，循环按 sa_watchlist 的 ORDER BY code 走，等于
    # 「谁代码字典序靠前谁先拿到现金」——与这只票值不值得买毫无关系。
    plans = []
    # 分母先算准（扣掉本 slot 已决策过的），进度条才不会中途变长。
    # ⚠️ 用 `not in done` 而不是「已判数」——done 里还可能有别的 slot 混进来的。
    _todo = [s for s in stocks if s["code"] not in done]
    _total = len(_todo)
    # 因子快照：一轮只算一次（factor_zoo 内部按参数/关注池缓存 30 分钟），
    # 逐票只读 codes[code]。失败/超时只是本轮不带因子块，**不影响决策与成交**；
    # 快照计算要几十秒，绝不能放进每只票的并发线程里各算一遍。
    factor_snap = None
    if conf.get("factor_inject", True) and callable(deps.get("factor_fn")):
        try:
            factor_snap = deps["factor_fn"]()
            if not (factor_snap or {}).get("ok"):
                print(f"[paper] 因子快照不可用，本轮不带因子块: "
                      f"{str((factor_snap or {}).get('error'))[:200]}", flush=True)
                factor_snap = None
            else:
                print(f"[paper] 因子快照 {factor_snap.get('run_id')} "
                      f"as_of={factor_snap.get('as_of')} "
                      f"codes={len(factor_snap.get('codes') or {})}", flush=True)
        except Exception as exc:                     # noqa: BLE001
            print(f"[paper] 因子快照异常，本轮不带因子块: {exc}", flush=True)
            factor_snap = None
    # ---- 并发度（2026-10-14，用户批准）----
    # 为什么必须并发：串行 43 只 × 每只 4~10 分钟（辩论开着，每只多 3 次 LLM）
    # = **5.7 小时一轮**，而循环是同步调用的 → 一天实际只跑 1 轮，
    # 而且**卖单要等整轮判完才成交**（两阶段设计），用户看到的就是「两天没触发」。
    #
    # ⚠️ 上限 12：网关侧实测会返回 `503 ResourceExhausted: Worker local total
    #   request limit reached (16/16)`，并发拉满会成片失败。宁可慢，不要整轮崩。
    try:
        _conc = int(concurrency or conf.get("decision_concurrency") or 6)
    except (TypeError, ValueError):
        _conc = 6
    _conc = max(1, min(_conc, 12, _total or 1))
    if _conc == 1:
        _conc = 1

    _lock = threading.Lock()
    _seen = 0
    # (原始下标, plan) —— 并发完成顺序是随机的，阶段二之前必须按原顺序还原，
    # 否则**卖出的成交顺序**会变（买入有 ROI 排序兜底，卖出没有）。
    _collected: list[tuple[int, dict]] = []

    def _prog(code):
        nonlocal _seen
        with _lock:
            _seen += 1
            n = _seen
        if progress_fn:
            try:
                progress_fn(n, _total, code)
            except Exception:               # noqa: BLE001  进度回调绝不影响决策
                pass

    def _one(idx_stock):
        idx, stock = idx_stock
        code = stock["code"]
        try:
            plan = _decide_one(deps, conf, stock, today, slot,
                               factor_snap=factor_snap)
            with _lock:
                done.add(code)   # 股间不重入（并发手动触发/线程双写防护）
            if plan:
                with _lock:
                    _collected.append((idx, plan))
                # 立刻落 sidecar：阶段二（排序成交）之前崩了/被 kill，
                # DB 里一条都没有，但 LLM 的钱和时间已经花掉了。
                append_decision_sidecar(stock, plan["decision"], slot)
        except Exception as exc:
            # UniqueViolation = 本 slot 已有决策行（线程与手动触发并发），静默跳过
            if "sa_paper_trades_trade_date_slot_code_side_key" in str(exc):
                print(f"[paper] {code} 本轮已有决策，跳过", flush=True)
            else:
                traceback.print_exc()
                print(f"[paper] decide {code} failed: {exc}", flush=True)
        # 无论成功/失败都算「处理过一只」—— 解析失败也是真花掉了 LLM 的钱
        _prog(code)
        time.sleep(float(conf.get("sleep_seconds", 3)))

    _work = [(i, s) for i, s in enumerate(stocks) if s["code"] not in done]
    if _conc == 1 or len(_work) <= 1:
        for w in _work:
            _one(w)
    else:
        print(f"[paper] 本轮 {len(_work)} 只，并发 {_conc} 路决策"
              f"（decision_concurrency={_conc}）", flush=True)
        with ThreadPoolExecutor(max_workers=_conc,
                                thread_name_prefix="sa_decide") as pool:
            list(pool.map(_one, _work))
    # 按原始 sa_watchlist 顺序还原，保证成交顺序可复现（同输入永远同输出）
    _collected.sort(key=lambda x: x[0])
    plans = [p for _, p in _collected]
    # ---- 阶段二：先卖后买，买入按 ROI 从高到低分配现金 ----
    results = _execute_plans(deps, conf, plans, today, slot,
                             anchor_code=anchor_code)
    return {"date": today, "slot": slot, "decided": results,
            "position_limit": limit, "skipped_by_limit": sorted(blocked_by_limit)}


def _same_day_fills(deps, today: str) -> dict:
    """读今日已成交的方向：`{code: {"buy", "sell"}}`；读失败返回 `{}`（放行）。

    为什么需要（2026-10-28 用户报 01888 建滔积层板）：同一只票 13:30 轮买、
    14:30 轮卖（10-27 也是 11:30 买、14:30 卖），两轮之间唯一的差别是 Judge
    翻了面。净结果是白付两次手续费 + 两次滑点，而「同日反向」并不是加仓/减仓的
    正常形态 —— 它几乎总是「自己跟自己打架」。

    ⚠️ 只拦**成交阶段**（`_execute_plans`）：止损卖出走 `check_stop_loss` 的
    独立路径，完全不受这里影响。否则「先买后跌破止损」当天就止不了损 ——
    风控被纪律闸门挡住是本末倒置。
    ⚠️ 排除 `[做T]` 行：做 T 的定义就是「同日先卖后买、仓位不变」，
    那些行由 `t_trading` 直接调 `_execute_decision` 写入，reasoning 以
    `t_trading.T_TAG` 打头，必须显式放行。
    ⚠️ 读失败**放行**（fail-open）：这是纪律闸门不是资金闸门，为了读不到历史
    就把整轮交易停掉，风险大于收益。
    """
    conn_fn = deps.get("get_conn") if isinstance(deps, dict) else None
    if not conn_fn or not today:
        return {}
    try:
        import t_trading
        tag = t_trading.T_TAG
    except Exception:
        tag = "[做T]"
    try:
        with conn_fn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT code, side, COALESCE(reasoning, '') AS why "
                "FROM sa_paper_trades "
                "WHERE trade_date::date = %s::date AND side IN ('buy', 'sell') "
                "  AND COALESCE(status, '') <> 'skipped'",
                (today,))
            rows = cur.fetchall() or []
    except Exception as exc:  # noqa: BLE001
        print(f"[paper] 同日反向闸门读取今日成交失败（本轮不拦截）: {exc}", flush=True)
        return {}
    out: dict[str, set] = {}
    for r in rows:
        if isinstance(r, dict):
            code, side, why = r.get("code"), r.get("side"), r.get("why")
        else:
            code = r[0] if len(r) > 0 else None
            side = r[1] if len(r) > 1 else None
            why = r[2] if len(r) > 2 else ""
        if not code or not side:
            continue
        if str(why or "").startswith(tag):
            continue
        out.setdefault(str(code), set()).add(str(side))
    return out


def _execute_plans(deps, conf, plans: list, today: str, slot: str,
                   anchor_code: str | None = None) -> list[dict]:
    """按「先卖后买、买入按风险收益率比降序」逐笔成交。返回结果列表（成交顺序）。

    为什么卖要先执行：卖出释放的现金本轮就该能用于买入，先买后卖会让好机会
    白白排不上队（卖出反而可能被当成「现金不足」拒掉）。

    为什么排序能生效而不用自己维护资金账本：`_execute_decision` 在自己的事务里
    重新 `_account_row` 读现金，逐笔扣减（`UPDATE sa_paper_account SET cash =
    cash - ...`）。所以按顺序调用即可，现金约束天然是串行且准确的 —— 排在后面
    的买入看到的是前面扣完之后的真实现金，不够就自己拒单。

    ⚠️ 一个有意的行为变化：以前后面的票能看到前面扣完的现金，Prompt 里
    「现金不足时 action 必须是 hold」靠这个生效。现在同一轮所有决策看到的是
    **同一份轮次开头的现金快照**，谁都不会因为「前面买完了」而自动转向 hold，
    稀缺性统一由这里的 ROI 排序在代码层裁决。风控仍在代码层（这是 AGENTS.md
    里「风控必须在 LLM 之外」的要求），Prompt 那句退化为软提示。
    """
    sells = [p for p in plans if p["decision"]["action"] == "sell"]
    buys = [p for p in plans if p["decision"]["action"] == "buy"]
    # 锚定票优先（2026-11-08 用户裁决：锚定是独立轨道、**优先级最高**）：
    # 卖出先于买入执行释放现金，锚定的卖/买各自排最前。
    # anchor_code=None（默认）时 tier 恒为 1，稳定排序不改变任何顺序
    # —— 行为与从前逐字节一致。
    _anch = (lambda p: 0 if p["stock"]["code"] == anchor_code else 1)
    sells.sort(key=_anch)                     # 稳定排序：非锚定保持原序
    # 同分时按 confidence 再按 code 兜底：纯 Python 的 sort 是稳定排序，
    # 补上确定性 key 才保证同样输入永远得到同样的成交顺序（否则无法复现对账）。
    buys.sort(key=lambda p: (_anch(p), -p["roi"],
                             -float(p["decision"]["confidence"]),
                             p["stock"]["code"]))
    if len(buys) > 1:
        print(f"[paper] 本轮 {len(buys)} 个买入候选，按风险收益率比排序："
              + " > ".join(f"{p['stock']['name']}({p['roi']:.2f})" for p in buys),
              flush=True)
    # 同日反向闸门（默认开）：今天已买过的票本轮不再卖，反之亦然。
    blockers = (_same_day_fills(deps, today)
                if conf.get("no_same_day_reverse", True) else {})
    results = []
    buy_rank = 0

    def _row(plan, executed, note):
        stock, decision = plan["stock"], plan["decision"]
        return {
            "code": stock["code"], "name": stock["name"],
            "action": decision["action"], "executed": executed,
            "reasoning": decision["reasoning"], "note": note,
            # 资金分配的可观测性：哪几只是因为 ROI 高才抢到现金的
            "roi": round(plan["roi"], 4),
            "expected_up_pct": decision.get("expected_up_pct"),
            "stop_loss_pct": decision.get("stop_loss_pct"),
            "target_value_pct": decision.get("target_value_pct"),
            # 分析师 ⑤裁决（解析得到才带，解析不到为 None）—— 与最终动作不一致时
            # decision 里还会有 analyst_conflict，页面上可以直接对照。
            "analyst_rating": decision.get("analyst_rating"),
            # 名次只在买入内部计 —— 卖出不占号，否则前端会显示「第一笔买入
            # 排第 2」，读起来像有笔买入没排上。
            "funding_rank": buy_rank if decision["action"] == "buy" else None,
        }

    for p in sells + buys:
        stock, decision = p["stock"], p["decision"]
        if decision["action"] == "buy":
            buy_rank += 1
        _act = decision["action"]
        if blockers and _act in ("buy", "sell"):
            _opp = "sell" if _act == "buy" else "buy"
            if _opp in blockers.get(stock["code"], ()):
                note = (f"同日反向交易已拦截：该股今日已{_opp}成交，本轮 {_act} 不再执行"
                        f"（防一天内自我打脸；确需反向请关 paper.no_same_day_reverse）")
                print(f"[paper] {stock['code']} {note}", flush=True)
                results.append(_row(p, False, note))
                continue
        try:
            executed, note = _execute_decision(deps, conf, stock, today, decision,
                                               p["quote"], slot, bars=p["bars"],
                                               anchor_code=anchor_code)
        except Exception as exc:
            traceback.print_exc()
            executed, note = False, f"成交异常（已隔离，不影响其余）: {exc}"
        results.append(_row(p, executed, note))
    return results


def _real_dict_cursor(deps):
    """deps 注入 psycopg2.extras.RealDictCursor（模块不 import psycopg2 也可，直接 import）。"""
    import psycopg2.extras
    return psycopg2.extras.RealDictCursor


def _rule_brief(code: str, name: str, held: bool, free_shares: int = 0,
                limit: dict | None = None) -> str:
    """给 LLM 看的一句交易规则说明（避免它规划出市场做不到的操作）。"""
    t0 = is_t_plus_0(code, name)
    mk = market_of(code)
    if is_star_market(code):
        lot = "科创板：买入最少 200 股，超出部分可 1 股递增"
    elif is_bse(code):
        lot = "北交所：买入最少 100 股，可 1 股递增"
    elif mk == "hk":
        lot = "港股：按 100 股的默认手数计（本地无逐只 board lot 数据）"
    else:
        lot = "买入须为 100 股的整数倍"
    t1 = "T+0（当日买入当日可卖）" if t0 else "T+1（当日买入当日不可卖，最早次日卖出）"
    sell = ""
    if held and not t0:
        sell = (f"；该股今日可卖 {free_shares} 股"
                + ("（今日买入的部分被 T+1 锁定）" if free_shares < 1 else ""))
    elif held and t0:
        sell = "；该股 T+0，持仓可随时卖"
    extra = ""
    lim = limit or {}
    if not held and lim.get("frozen"):
        extra = ("\n- ⛔ 账户目标已临期未达标，进入**收紧期**：本轮**不允许开新仓**，"
                 "只允许对已有持仓减仓或持有落袋。你必须给 hold 或 sell，"
                 "不要给出任何 buy 方案（会被系统直接拒单）")
    elif not held and lim.get("full"):
        extra = (f"\n- 账户当前持仓 {lim['held']} 只已达上限 {lim['cap']} 只，"
                 f"本轮**不允许开新仓**：你必须给 hold，"
                 f"不要给出任何 buy 方案（会被系统直接拒单）")
    elif not held and lim.get("cap"):
        extra = (f"\n- 账户持仓上限 {lim['cap']} 只，当前 {lim['held']} 只，"
                 f"还剩 {lim['room']} 个名额")
    return (f"\n\n【交易规则约束（硬性，违反会被系统拒单）】\n"
            f"- 市场：{ {'hk': '港股', 'sh': '沪市', 'sz': '深市'}[mk] }；{t1}\n"
            f"- {lot}\n"
            f"- 卖出{ sell.lstrip('；') if sell else '无持仓'}{extra}")


DEBATE_TEXT_CAP = 8000
"""落库时每段辩论文本的截断上限（字符）。

为什么要截断：judge_decision 实测有过 3447 字符，Bull/Bear 历史随轮次增长，
而 decision_raw 已有 max=8503 字节。不设上限的话一次多轮辩论能把单行推到
几十万字节（JSONB + 每轮 INSERT 都走 WAL）。
"""


def _cap(text, cap: int = DEBATE_TEXT_CAP) -> str:
    """文本截断，附带标记，让看结论的人知道被截过（否则会当成完整原文）。"""
    text = str(text or "")
    if len(text) <= cap:
        return text
    return text[:cap] + f"...[截断，全文 {len(text)} 字符，见 sidecar]"


# 分析师 ⑤裁决 的五档评级（ANALYST_PROMPT 里逐字列出来的那一串）。
# 顺序是**长词在前**：先认 underweight/overweight，否则含 "buy" 的句子会抢走
# （debate.parse_judge_rating 同款坑，那边已经有这条纪律）。
_RATING_WORDS = ("underweight", "overweight", "buy", "sell", "hold")
_RATING_ACTION = {
    "buy": "buy",
    "overweight": "buy",
    "hold": "hold",
    "underweight": "sell",
    "sell": "sell",
}


def parse_analyst_rating(report: str) -> str:
    """从分析师报告 ⑤裁决 里取出评级词；取不到返回 ""。

    为什么需要（2026-10-28 用户报 01888 建滔积层板）：ANALYST_PROMPT 要求 ⑤裁决
    必须给「Buy / Overweight / Hold / Underweight / Sell 之一」，但这份报告
    **从来没有被解析过** —— 交易员只读自由文本，于是「分析师写 Hold、交易员却
    buy/sell」这种分歧在页面上完全看不见。解析结果只做**对照标记**
    （decision["analyst_rating"] / ["analyst_conflict"]），**不参与任何交易动作**
    —— 改动作属交易口径，须先问。

    取法（宁缺毋滥）：
    · 只看**最后一处** `⑤` / `裁决` 之后的文本；找不到标记返回 ""，
      绝不拿 ③看多论点 / ④看空论点 里的词当裁决；
    · 跳过含 **≥3 个**评级词的行 —— ANALYST_PROMPT 自己就把那五个词原样列了一遍
      （「Buy / Overweight / Hold / Underweight / Sell 之一」），模型偶尔会把要求
      回显出来，那一行不是结论；
    · 优先认 `裁决：X` 的显式写法，再退回词边界扫描（长词优先）；
    · 解析不出来返回 ""，**绝不默认 Hold** —— 「没写」不能伪装成「明确中性」。
    """
    text = str(report or "")
    if not text:
        return ""
    pos = max(text.rfind("⑤"), text.rfind("裁决"))
    if pos < 0:
        return ""
    tail = text[pos:pos + 600]
    for line in tail.splitlines()[:8]:
        low = line.lower()
        if sum(1 for w in _RATING_WORDS if w in low) >= 3:
            continue
        m = re.search(r"裁决\s*[:：]?\s*([A-Za-z]+)", line)
        cand = (m.group(1) if m else "").lower()
        if cand in _RATING_ACTION:
            return cand
        for w in _RATING_WORDS:
            if re.search(r"\b" + w + r"\b", low):
                return w
    return ""


_PREV_RATING_COLS = ("decision_raw",)


def _prev_judge_rating(cur, code: str, today: str, slot: str = "") -> str:
    """读该股**今日更早一轮**的 Judge（辩论）评级；读不到返回 ""。

    为什么需要（2026-10-28 用户报 01888 建滔积层板）：同一只票当天的两轮拿到了
    **完全相同的新闻块**，交易员据此先 buy（13:30 轮）后 sell（14:30 轮），
    两轮之间唯一的差别是 Judge 翻了面（Overweight → Sell）。Judge 的 prompt
    本身是**无状态**的，同样的输入本来就可能给出不同结论 —— 所以要把上一轮
    评级喂回去，并要求「方向反转必须写明变更理由」
    （见 debate.run_debate 的 stability_block）。

    ⚠️ **必须在 `with get_conn()` 块内调用** —— 出块连接就关了，再 execute 是 500。
    ⚠️ 排除本轮 `slot`：手动重跑同一轮时不能锁死在自己上一轮的结论上。
    """
    if not code or not today:
        return ""
    try:
        cur.execute(
            "SELECT decision_raw FROM sa_paper_trades "
            "WHERE trade_date::date = %s::date AND code = %s AND slot <> %s "
            "  AND decision_raw IS NOT NULL "
            "  AND COALESCE(status, '') <> 'skipped' "
            "ORDER BY id DESC LIMIT 1",
            (today, code, slot or ""),
        )
        row = cur.fetchone()
    except Exception as exc:
        print(f"[paper] {code} 读取上一轮辩论评级失败（本轮不加稳定性约束）: {exc}",
              flush=True)
        return ""
    if not row:
        return ""
    if not isinstance(row, dict):
        row = dict(zip(_PREV_RATING_COLS, row))
    try:
        dec = _decision_of(row) or {}
    except Exception:
        dec = {}
    deb = dec.get("debate") if isinstance(dec, dict) else None
    if not isinstance(deb, dict):
        return ""
    for key in ("rating", "raw_rating"):
        v = str(deb.get(key) or "").strip()
        if v:
            return v
    try:
        import debate as debate_mod
        return debate_mod.parse_judge_rating(deb.get("judge_decision", ""))
    except Exception:
        return ""


def _pack_debate(debate_result: dict, rating: str, round2_failed: bool = False) -> dict:
    """把 run_debate() 的产物打成一个 dict，**原样进 decision_raw**。

    三个分支（正常 / 第二轮解析失败 / 抛异常）都必须走这里，
    否则最贵的部分（Bull/Bear 发言、Judge 结论）会在异常分支里丢掉 ——
    那正是「花 6 次 LLM 调用、最后只留一句错误信息」的老问题。
    """
    if not debate_result:
        return {}
    change = debate_result.get("rating_change") or {}
    if not isinstance(change, dict):
        change = {}
    return {
        "rounds": debate_result.get("rounds", 0),
        "llm_calls": debate_result.get("llm_calls", 0),
        # rating 是**最终生效**的评级（稳定性约束后）；raw_rating 是 Judge 原始输出。
        # 两者不同就说明约束真的介入过，页面上必须能看出来。
        "rating": rating,
        "raw_rating": debate_result.get("raw_rating") or rating,
        "prev_rating": debate_result.get("prev_rating") or "",
        "rating_change": change,
        "stabilized": debate_result.get("stabilized") or "",
        "risk_critic": bool(debate_result.get("risk_report")),
        "risk_report": _cap(debate_result.get("risk_report", "")),
        "bull_history": _cap(debate_result.get("bull_history", "")),
        "bear_history": _cap(debate_result.get("bear_history", "")),
        "history": _cap(debate_result.get("history", "")),
        "judge_decision": _cap(debate_result.get("judge_decision", "")),
        # 标记位：Judge 有输出但交易员第二轮解析失败 —— 有结论但没被采纳
        "trader_round2_parse_failed": bool(round2_failed),
    }


def build_miss_note(decided: list, sl: dict | None = None, limit: int = 2000) -> str:
    """把「未成交」的逐条理由拼成一行人读文本（写进 sa_paper_cycles.note）。

    **为什么需要**（2026-10-14 用户报「10-14 11:30 未成交4，我想看未成交的
    具体是什么，怎么看？」）：`_execute_decision` 的所有拒绝路径都是
    `return False, 理由`，**一个字节都不写库**；而理由原先只留在
    `_paper_state["last_decision"]` 的内存态里，**下一轮就被覆盖**。
    结果就是页面上「未成交 4」永远是个没有下文的黑箱，事后也查不到。

    为什么写 note 而不是给 sa_paper_trades 插 `status='skipped'` 行：
    插流水会污染成交流水与持仓推导口径，而这里只需要「可读的原因」。

    ⚠️ **hold（观望）不算未成交** —— 它是有效结论，不是执行失败。
    漏掉这个判断会写出「000858 五粮液 hold→（无理由）」，看着像被拒了，纯误导。

    抽成独立函数而不是内联在 app.py 里：内联的版本无法离线测试 ——
    第一版测试就因此「测了自己复抄的副本」，白跑一轮。
    """
    miss = []
    for d in decided or []:
        if d.get("executed"):
            continue
        if (d.get("action") or "") == "hold":
            continue
        why = str(d.get("note") or "").strip()
        miss.append("%s %s %s→%s" % (d.get("code"), d.get("name") or "",
                                      d.get("action") or "?", why or "（无理由）"))
    for s in ((sl or {}).get("failed") or []):
        miss.append("%s 止损失败→%s" % (s.get("code"), s.get("reason") or ""))
    if not miss:
        return ""
    return ("未成交：" + "；".join(miss))[:limit]


# 侧车写入的进程内互斥（2026-10-14 并发化后必需）。
# ⚠️ 为什么必需：`append_decision_sidecar` 是 `open(d,"a")` + 一次 write + close。
#    单线程下没问题；多线程下两个线程各自缓冲，close 时**交错写**就会拼出半行 JSON，
#    之后 json.loads 整行失败 → 一条决策的复盘材料就没了。
#    症状是「侧车偶发解析失败」，而且只在高并发时出现，极难定位。
_SIDECAR_LOCK = threading.Lock()


def append_decision_sidecar(stock: dict, decision: dict, slot: str = "") -> str:
    """把单只股票的决策**立即**追加到 data/paper_decisions_YYYYMMDD.jsonl。

    为什么要有这个 sidecar（AGENTS.md「长任务每步落盘」）：
    - 决策与成交是**两阶段**的（`run_decisions` 先全部决策，再排序成交），
      中间任何崩溃 / 被 kill / 数据库写失败，DB 里一条记录都不会有，
      但 LLM 调用已经花掉了（15 只 × 6 次 ≈ 90 分钟）。
    - JSONL 逐行追加、崩溃安全、不依赖事务，可直接 `json.loads` 复盘。
    - 返回文件路径；写失败只打印，不影响主流程（决策本身仍会进 DB）。
    """
    try:
        code = (stock or {}).get("code", "")
        if not code:
            return ""
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        os.makedirs(data_dir, exist_ok=True)
        d = os.path.join(data_dir, f"paper_decisions_{datetime.now():%Y%m%d}.jsonl")
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "slot": slot,
            "code": code,
            "name": (stock or {}).get("name", ""),
            "decision": decision,
        }
        with _SIDECAR_LOCK:
            with open(d, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        return d
    except Exception as exc:
        print(f"[paper] sidecar 写入失败（不影响主流程）: {exc}", flush=True)
        return ""


def _decide_one(deps, conf, stock, today, slot: str = "", factor_snap=None):
    """只做决策，**不成交**。返回 None（跳过）或可交给 _execute_decision 的执行包。

    2026-10-05 改为两阶段：以前这里是「决策完立刻按代码字典序成交」，导致同轮
    多个 buy 候选时谁代码靠前谁先拿到现金（见 run_decisions 的排序说明）。
    现在本函数只产出决策，成交统一由 run_decisions 在收集齐全部候选后按 ROI
    排序执行 —— 这样「现金优先给最值得的那只」才成立。
    """
    get_conn, em_kline_fn = deps["get_conn"], deps["em_kline_fn"]
    quote_fn, tx_symbol_fn = deps["quote_fn"], deps["tx_symbol_fn"]
    news_fn, events_fn = deps.get("news_fn"), deps.get("events_fn")
    event_news_fn = deps.get("event_news_fn")
    market_fn = deps.get("market_fn")
    code, name = stock["code"], stock["name"]
    symbol = tx_symbol_fn(code)
    # 1. 免费数据：行情 + K线 + 新闻 + 事件
    quotes = quote_fn([code])
    quote = quotes.get(code) or {}
    if not isinstance(quote.get("price"), (int, float)) or quote["price"] <= 0:
        print(f"[paper] {code} 行情不可得，跳过今日决策", flush=True)
        return
    bars = fetch_ohlcv(em_kline_fn, symbol, 60)
    if len(bars) < 10:
        print(f"[paper] {code} K线不足，跳过今日决策", flush=True)
        return
    news = news_fn(code, limit=10) if news_fn else []
    events = events_fn(code, days=14) if events_fn else []
    # 解禁/禁售/锁定讨论：单独取、单独渲染（新闻块会被 LIMIT 挤掉它）
    event_news: list[dict] = []
    if event_news_fn:
        try:
            event_news = event_news_fn(code, limit=6) or []
        except Exception as exc:                     # noqa: BLE001
            print(f"[paper] {code} 解禁讨论取数失败: {exc}", flush=True)
    # 社媒信号（公众号/B站/微博/X）。取数失败返回空 dict，_social_block 会渲染成
    # 「近期无内容」，不会因为某个采集模块挂掉而让整轮决策失败。
    social_fn = deps.get("social_fn")
    social: dict = {}
    if social_fn:
        try:
            social = social_fn(code, name) or {}
        except Exception as exc:
            print(f"[paper] {code} 社媒信号异常: {exc}", flush=True)
    market_note = ""
    if market_fn:
        mv = market_fn()
        market_note = (f"大盘均量比 {mv.get('overall_ratio')}，{mv.get('overall_label')}"
                       if mv.get("overall_ratio") is not None else "")
    # 2. 上下文组装（经验 point-in-time 注入）
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=_real_dict_cursor(deps))
        account = _account_row(cur) or {"cash": 0, "total_value": 0, "initial_cash": 0}
        positions = _derive_paper_positions(cur)
        past = paper_memory.get_past_context(
            cur, code, n_same=int(conf.get("n_same", 5)),
            n_cross=int(conf.get("n_cross", 3)), as_of=today)
        # 自进化注入（2026-10-12，默认关闭）。Curriculum 选出的「下一轮重点」
        # + 仍有效的规则，追加在同股历史经验之后。
        # ⚠️ **必须在 with get_conn() 块内**——出块连接就关了，再 execute 是 500
        # （app.py 记过同一个坑）。异常一律吞掉：注入是锦上添花，
        # 绝不能因为「经验库读不出来」让整轮决策失败。
        evo_block = ""
        try:
            import self_evolution as _evo
            _ec = {**_evo.DEFAULTS, **(conf.get("self_evolution") or {})}
            if _ec.get("enabled"):
                evo_block = _evo.build_injection(cur, as_of=today,
                                                 limit=int(_ec.get("inject_limit", 6)))
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 自进化注入跳过: {exc}", flush=True)
        # 机构信号注入（2026-10-12，默认关闭）：券商评级分布 / 机构与社保持仓
        # 环比 / 指数成分（含近期调入调出）。同样必须在 with get_conn() 块内。
        inst_block = ""
        try:
            import institution_signals as _inst
            _ic = {**_inst.DEFAULTS, **(conf.get("inst_signals") or {})}
            if _ic.get("enabled"):
                inst_block = _inst.build_injection(cur, code, as_of=today,
                                                   conf=_ic)
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 机构信号注入跳过: {exc}", flush=True)
        # 公众号语义检索片段（Milvus+bge-m3，默认关闭）。
        # 为什么不是「再多截 160 字」：实测社媒块只给正文前 160 字，而近 7 天
        # 文章正文中位数 630 字 —— 我们一直在丢 75% 的内容；而长文（>2500 字）
        # 用检索给**相关段落**比整篇塞进去更准、也更省。
        mp_block = ""
        try:
            import mp_retrieval as _mpr
            _mc = _mpr.load_conf(conf.get("mp_retrieval") or {})
            if _mc.get("enabled"):
                mp_block = _mpr.build_context(cur, code, stock.get("name", ""),
                                              conf=_mc)
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 公众号检索注入跳过: {exc}", flush=True)
        # 策略信号注入（2026-10-17，用户要求「策略参与决策」，默认开启）：
        # ① 卖出策略对该股的近期触发（**影子口径**：策略对照只记录、未实际卖出）
        # ② 该股选股来源（来自哪个聚宽策略 + 回测结论）。
        # 用户 2026-10-17 裁决：默认开（带开关）；「策略触发即直接卖出」不做。
        # 同样必须在 with get_conn() 块内查询；异常一律吞掉。
        strategy_block = ""
        try:
            import paper_strategy as _ps
            _sc = {**_ps.INJECT_DEFAULTS, **(conf.get("strategy_inject") or {})}
            if _sc.get("enabled"):
                strategy_block = _ps.build_injection(cur, code, as_of=today,
                                                     conf=_sc)
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 策略信号注入跳过: {exc}", flush=True)
        # 锚定模式注入（2026-11-07 用户要求「锚定一只票赚钱」）：使命声明 +
        # 进度（成本线/已实现盈亏/做T次数/空仓天数）+ 回补预案。
        # 只对锚定票输出，其他票返回 ""（上下文逐字节不变）。
        # 同样必须在 with get_conn() 块内查询；异常一律吞掉并打印，
        # 不让锚定块的读取失败中断这一只票的决策。
        anchor_block = ""
        try:
            import paper_anchor as _pa
            anchor_block = _pa.build_injection(cur, code,
                                               conf.get("anchor") or {})
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 锚定注入跳过: {exc}", flush=True)
        # 宏观背景注入（2026-10-17 加，**默认关闭**）：全球利率（FRED 6 序列 +
        # 中国 10Y 从 sa_macro_rates 合并）+ 核心宽基 ETF 资金流（净申赎估算）。
        # 两块共用 paper.macro_inject 一个开关；两块都空时上下文逐字节不变；
        # 超长按 max_chars 截断并留痕（截断必须在，否则单块能顶掉整个上下文预算）。
        # 同样必须在 with get_conn() 块内查询（出块连接就关了）；异常一律吞掉。
        macro_block = ""
        try:
            import macro_rates as _mr
            import etf_flows as _ef
            _mi = {**_mr.INJECT_DEFAULTS, **(conf.get("macro_inject") or {})}
            if _mi.get("enabled"):
                _cap = max(200, int(_mi.get("max_chars") or 1500))
                _parts = []
                # ⚠️ 传的是 conn 不是 cur：两个模块内部自己调 conn.cursor()
                #（2026-10-17 真跑逮到 —— 传游标时它们 catch 掉 AttributeError
                #  后返回 ""，两块静默为空、不打任何日志，比报错更危险）。
                _rt = _mr.build_injection(conn, max_chars=_cap)
                if _rt:
                    _parts.append(_rt)
                _efb = _ef.build_injection(conn, max_chars=_cap)
                if _efb:
                    _parts.append(_efb)
                if _parts:
                    macro_block = "\n".join(_parts)
                    if len(macro_block) > _cap:
                        _n = len(macro_block)
                        macro_block = (macro_block[:_cap]
                                       + f"\n[宏观块超长已截断，全文 {_n} 字符]")
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 宏观注入跳过: {exc}", flush=True)
        # 现金/存款机会成本基准注入（2026-11-08 用户要求「存款 baseline 影响
        # 判断」）：定存挂牌（config 手工维护，无在线源）+ 货基 7 日年化 +
        # 中美 10Y + LPR，**纯信息注入**（用户裁决：不加系统侧硬闸）。
        # LPR/货基读 data/cash_baseline.json（101 /cash-baseline 经同步落盘）；
        # 10Y 读 sa_macro_rates（build_injection 内部，零网络）；
        # recent_ret20 用本函数手里现成的 bars 算，不额外查库。
        # enabled 闸门在调用方；块为空时上下文逐字节不变；异常一律吞掉。
        cash_block = ""
        try:
            import cash_baseline as _cb
            _cbc = {**_cb.INJECT_DEFAULTS, **(conf.get("cash_baseline_inject") or {})}
            if _cbc.get("enabled"):
                _r20 = None
                try:
                    if len(bars) >= 21 and bars[-1].get("close") \
                            and bars[-21].get("close"):
                        _r20 = (float(bars[-1]["close"])
                                / float(bars[-21]["close"]) - 1) * 100
                except Exception:      # noqa: BLE001
                    _r20 = None       # bars 形状异常时省掉对照行，不中断决策
                cash_block = _cb.build_injection(
                    conn, code=code, name=(stock or {}).get("name", ""),
                    recent_ret20=_r20, max_chars=_cbc.get("max_chars"))
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 现金基准注入跳过: {exc}", flush=True)
        # 国际期货 + 汇率注入（2026-10-22 用户要求）：布伦特/WTI/黄金/白银/
        # 天然气/铜 + 6 组汇率。两块共用 paper.futures_fx_inject 一个开关，
        # **默认开**（用户明确要求进决策）。两块都空时上下文逐字节不变；
        # 超长按 max_chars 截断并留痕。同样必须在 with get_conn() 块内查询。
        futures_fx_block = ""
        try:
            import futures_watch as _fw
            import fx_watch as _fx
            _ff = {**_fw.INJECT_DEFAULTS, **(conf.get("futures_fx_inject") or {})}
            if _ff.get("enabled"):
                _cap = max(300, int(_ff.get("max_chars") or 1200))
                _stale = max(5, int(_ff.get("stale_minutes") or 45))
                _parts = []
                _fut = _fw.build_injection(conn, stale_minutes=_stale)
                if _fut:
                    _parts.append(_fut)
                _fxb = _fx.build_injection(conn, stale_minutes=_stale)
                if _fxb:
                    _parts.append(_fxb)
                if _parts:
                    futures_fx_block = "\n".join(_parts)
                    if len(futures_fx_block) > _cap:
                        _n = len(futures_fx_block)
                        futures_fx_block = (futures_fx_block[:_cap]
                                            + f"\n[期货/汇率块超长已截断，全文 {_n} 字符]")
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 期货/汇率注入跳过: {exc}", flush=True)
        # 市场温度注入（2026-10-28）：PE 十年分位数 → 总仓位约束参考。
        # **默认开**（paper.market_temp_inject.enabled 默认 true，2026-10-28 用户
        # 明确要求「默认开启加入决策」）。缺键也走默认开。关掉或无数据时上下文
        # 逐字节不变（build_injection 返回 ""，这里不追加）。只读
        # data/market_temperature/ 的磁盘缓存（read() 自带 5 分钟 TTL），
        # 不查库、每只票调用是毫秒级。
        market_temp_block = ""
        try:
            import market_temperature as _mt
            _mtc = {**_mt.INJECT_DEFAULTS, **(conf.get("market_temp_inject") or {})}
            if _mtc.get("enabled"):
                _cap = max(300, int(_mtc.get("max_chars") or 1200))
                market_temp_block = _mt.build_injection(max_chars=_cap)
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] 市场温度注入跳过: {exc}", flush=True)
        # 上一轮辩论评级（2026-10-28）：给 Judge 做「同标的同时段一致性」约束。
        # ⚠️ **必须在 with 块内查** —— 出块连接就关了，再 execute 是 500。
        # 读失败只让本轮失去稳定性约束，绝不能中断这一只票的决策。
        _prev_rating = ""
        try:
            import debate as _debate_cfg
            if _debate_cfg.load_debate_conf(conf).get("stabilize_rating", True):
                _prev_rating = _prev_judge_rating(cur, code, today, slot)
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] {code} 上一轮评级读取跳过: {exc}", flush=True)
    ctx = _build_context(stock, quote, bars, news, events, market_note,
                         account, positions, past, conf, social,
                         event_news=event_news)
    if evo_block:
        ctx += "\n" + evo_block
    if inst_block:
        ctx += "\n" + inst_block
    if strategy_block:
        ctx += "\n" + strategy_block
    if anchor_block:
        ctx += "\n" + anchor_block
    # 因子暴露（2026-10-26）：与「策略信号」并列的第二种独立证据。
    # 用 try 包住：某只票的 theme_scores 形状异常不能中断这一只的决策。
    if factor_snap:
        try:
            factor_block = _factor_block(factor_snap, code)
        except Exception as exc:                     # noqa: BLE001
            factor_block = ""
            print(f"[paper] {code} 因子块渲染失败（忽略）: {exc}", flush=True)
        if factor_block:
            ctx += "\n" + factor_block
    if macro_block:
        ctx += "\n" + macro_block
    if cash_block:
        ctx += "\n" + cash_block
    if futures_fx_block:
        ctx += "\n" + futures_fx_block
    if market_temp_block:
        ctx += "\n" + market_temp_block
    if mp_block:
        ctx += "\n" + mp_block
    # 3. LLM 调用 1：分析师
    report = _llm_call(ANALYST_PROMPT, ctx + f"\n\n数据时点 {today}。请给出分析报告。",
                       task="deep")
    # 被 max_tokens 截断要在**报告正文末尾留痕**，否则页面上看起来和「模型就写了
    # 这么多」完全一样（这正是 2026-10-11 查「报告显示不全」时踩的坑：
    # 展示层 [:1200] 和生成层 max_tokens 两个截断叠在一起，根因分不清）。
    # 只追加标记、不改动原文 —— 原文就是模型实际吐出来的内容，一个字都不丢。
    report_truncated = llm_truncated()
    if report_truncated:
        report += (f"\n\n【⚠ 本报告因模型输出上限（max_tokens）被截断，"
                   f"共 {_LLM_LAST_STOP.get('text_len', len(report))} 字，内容未写完】")
        print(f"[paper] {code} 分析师报告被 max_tokens 截断（"
              f"{_LLM_LAST_STOP.get('text_len')} 字），已在正文末尾标注", flush=True)
    # 4. LLM 调用 2：交易员（结构化）— 第一轮（无辩论）
    # 把交易规则也告诉它，否则它会规划出真实市场做不到的事（比如让 A 股当天买当天卖）
    with get_conn() as conn:
        c2 = conn.cursor()
        _free, _held, _rule = sellable_shares(c2, code, name, today)
        _lim = position_limit_status(c2, conf)
    rules = _rule_brief(code, name, positions.get(code) is not None, _free, _lim)
    # 波动率信息并进交易员提示：让 LLM 自己也能按波动率定止损，而不是拍脑袋。
    # 代码层会用 min() 再夹一次，但先给它数字比事后纠正更省事。
    _ap = atr_pct(bars)
    _vol_hint = ""
    if _ap:
        _vol_hint = (f"\n【波动率】ATR(14)={_ap:.2f}%（占现价），"
                     f"按 1.5×ATR 建议止损宽度约 {_ap * 1.5:.1f}%。"
                     f"该股日均振幅接近 {_ap * 1.6:.1f}%，止损若明显窄于此，"
                     f"一天内被噪声打掉的概率约 {_ap * 1.6 * 0.45:.0f}%。")
    raw_trader = _llm_call(
        TRADER_PROMPT,
        f"【分析报告】\n{report}\n\n【账户现状】\n可用现金 {account['cash']:,.0f} 元，"
        f"总资产 {account['total_value']:,.0f} 元，"
        f"已持有该股 {positions[code]['shares']} 股（成本 {positions[code]['cost']:g}，"
        f"今日可卖 {_free} 股）"
        if code in positions else
        f"【分析报告】\n{report}\n\n【账户现状】\n可用现金 {account['cash']:,.0f} 元，"
        f"总资产 {account['total_value']:,.0f} 元，该股无持仓",
        extra=rules + _vol_hint, task="standard")
    decision = _validate_decision(_extract_json(raw_trader) or {})
    if decision is None:
        decision = {"action": "hold", "confidence": 1, "target_value_pct": 0,
                    "stop_loss_pct": 8, "reasoning": "（交易员输出解析失败，保守观望）"}
        decision["_parse_failed"] = True
    decision["report"] = report
    decision["raw"] = raw_trader
    # 4.5 Bull/Bear 多空辩论（可选增强）
    # 先拿到第一轮交易员决策，如果满足触发条件（action + confidence + code），
    # 再跑 Bull→Bear→Research Manager 辩论，把辩论结果注入后重新跑交易员。
    # 不触发的票成本不变（2 次 LLM），触发的票 5 次 LLM（2 交易员 + 3 辩论）。
    import debate as debate_mod
    debate_conf = debate_mod.load_debate_conf(conf)
    # 先置空再进 try：异常分支要靠它判断「已经拿到多少辩论产物」，
    # 否则 run_debate 成功后���面的步骤抛错时，那几次 LLM 调用白花。
    debate_result = None
    if debate_mod.should_debate(debate_conf, code, decision["action"],
                                decision["confidence"]):
        try:
            # Risk Critic 只对高风险票跑（ST/*ST/退市/北交所），普通票不额外花钱。
            # 动机见 debate.py 顶部：*ST 海利在只有 Bull/Bear 时被 Judge 判了 Buy。
            _want_rc = debate_mod.needs_risk_critic(debate_conf, code, name)
            debate_result = debate_mod.run_debate(
                report, ctx, code, name,
                max_rounds=int(debate_conf.get("max_rounds", 1)),
                risk_critic_check=_want_rc,
                prev_rating=_prev_rating,
                stabilize=bool(debate_conf.get("stabilize_rating", True)))
            # 用**生效**评级（稳定性约束后），不是 Judge 的原始输出 ——
            # 否则「Judge 翻面但未给理由 → 沿用上一轮」这条约束对交易员无效。
            _rating = (debate_result.get("rating")
                       or debate_mod.parse_judge_rating(debate_result["judge_decision"]))
            if debate_result.get("stabilized"):
                print(f"[paper] {code} 裁决稳定性约束：{debate_result['stabilized']}",
                      flush=True)
            # 把辩论结果注入交易员 prompt，重新决策
            debate_block = debate_mod.format_debate_for_trader(debate_result)
            raw_trader_2 = _llm_call(
                TRADER_PROMPT,
                f"【分析报告】\n{report}\n\n【账户现状】\n可用现金 {account['cash']:,.0f} 元，"
                f"总资产 {account['total_value']:,.0f} 元，"
                f"已持有该股 {positions[code]['shares']} 股（成本 {positions[code]['cost']:g}，"
                f"今日可卖 {_free} 股）"
                if code in positions else
                f"【分析报告】\n{report}\n\n【账户现状】\n可用现金 {account['cash']:,.0f} 元，"
                f"总资产 {account['total_value']:,.0f} 元，该股无持仓",
                extra=rules + _vol_hint + debate_block)
            decision_2 = _validate_decision(_extract_json(raw_trader_2) or {})
            if decision_2 is not None:
                decision_2["report"] = report
                decision_2["raw"] = raw_trader_2
                decision_2["debate"] = _pack_debate(debate_result, _rating)
                decision = decision_2
            else:
                # 第二轮解析失败：保留第一轮决策，但**辩论全文照存**
                # （以前这里只留 rounds/llm_calls/rating，把最贵的正文丢了）
                decision["debate"] = _pack_debate(debate_result, _rating,
                                                  round2_failed=True)
            # enforce_rating：把强信号评级变成硬约束（默认关闭）。
            # 放在最后、且**在成交之前** —— 这是「风控必须在 LLM 之外」的延续，
            # 见 AGENTS.md 里 stop_loss_max_pct 那条：写在提示词里 LLM 能自己论证掉。
            _veto_act, _veto_note = debate_mod.apply_rating_veto(
                debate_conf, _rating, decision["action"],
                has_position=(code in positions))
            if _veto_act != decision["action"]:
                print(f"[paper] {code} 辩论否决：{decision['action']} -> {_veto_act}"
                      f"（Judge={_rating}，{_veto_note}）", flush=True)
                decision["action"] = _veto_act
                decision["rating_veto"] = _veto_note
        except Exception as exc:
            print(f"[paper] {code} 辩论失败（保留原决策）: {exc}", flush=True)
            decision["debate_error"] = str(exc)
            # run_debate 已经返回、后面某步抛错时，产物照样落库。
            # 否则「3~4 次 LLM 调用跑完、格式化时炸了」= 全丢。
            if debate_result:
                try:
                    decision["debate"] = _pack_debate(
                        debate_result,
                        # 与正常分支同口径：优先取生效评级（可能已被稳定性约束
                        # 沿用上一轮），否则下一轮 `_prev_judge_rating` 会读到
                        # 未生效的 raw 值，稳定性链条在这里断掉。
                        (debate_result.get("rating")
                         or debate_mod.parse_judge_rating(
                             debate_result.get("judge_decision", ""))),
                        round2_failed=True)
                except Exception:
                    pass
    # 分析师 ⑤裁决 ⇄ 最终动作 的对照（2026-10-28）。**只标记，不改动作。**
    # 动机见 parse_analyst_rating：那份报告从来没被解析过，于是「分析师写 Hold、
    # 交易员却 buy/sell」这种分歧在页面上完全看不见 —— 01888 两轮报告都写
    # Hold，成交却是先买后卖，而没有任何地方把它摆出来。
    if conf.get("analyst_track", True):
        try:
            _ar = parse_analyst_rating(report)
            if _ar:
                decision["analyst_rating"] = _ar
                _aa = _RATING_ACTION[_ar]
                _ta = decision["action"]
                if _aa != _ta:
                    decision["analyst_conflict"] = {
                        "analyst": _ar, "analyst_action": _aa, "trader": _ta}
                    print(f"[paper] {code} 分析师裁决与最终动作不一致："
                          f"分析师 {_ar}({_aa}) vs 交易员 {_ta}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[paper] {code} 分析师裁决对照跳过: {exc}", flush=True)
    # 5. 只交回执行包，不在这里成交（排序权归 run_decisions）
    return {"stock": stock, "quote": quote, "bars": bars, "decision": decision,
            "roi": roi_score(decision)}


def _execute_decision(deps, conf, stock, today, decision, quote,
                      slot: str = "", bars: list | None = None,
                      shares_override: int | None = None,
                      anchor_code: str | None = None) -> tuple[bool, str]:
    """按当前价成交（盘中原价，不再是收盘价）。返回 (是否成交, 备注)。资金约束全部代码强制。

    bars：近 60 日 OHLCV，供追高闸门与 ATR 止损用（_decide_one 已有，不重复拉）。
    止损扫描路径调本函数时传 None —— 止损只减仓，不触发新开仓闸门。

    shares_override（2026-10-11，做 T 用）：指定本次成交的股数，取代
    「卖出 = 全部清仓 / 买入 = 按 target_value_pct 算」。仍然受三道硬约束：
      - 卖出：不超过 `sellable_shares` 的 T+1 可卖数
      - 买入：不超过现金（含手续费）、按 buy_shares_for 的申报单位取整
      - 两边：都要过 slot 幂等守卫与交易时段闸门
    传 None 时行为与原来**逐字节一致**（LLM 路径永远传 None）。
    """
    get_conn = deps["get_conn"]
    code = stock["code"]
    price = float(quote["price"])
    action = decision["action"]
    # 2026-11-20 时间戳升级：sa_paper_trades.trade_date 存**完整成交时刻**；
    # `today` 保持日粒度字符串，供 T+1（sellable_shares）/ 同日闸门 / alpha 窗口
    # 的「日相等」比较使用 —— 两个粒度不能混用。
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # 滑点（2026-10-11）。默认 0 —— 不改变任何现有行为。
    # 为什么必须显式建模：模拟盘原来用 `quote["price"]` 一分不差地成交，
    # 而做 T 的每次往返都在为「必然存在的成交价差」付钱。没有滑点时，
    # 日内 T 的回测会系统性地高估可实现收益，越做越乐观。
    _slip = 0.0
    try:
        _slip = float(conf.get("slippage_bps") or 0) / 10000.0
    except (TypeError, ValueError):
        _slip = 0.0
    if _slip > 0 and action in ("buy", "sell"):
        price = price * (1 + _slip) if action == "buy" else price * (1 - _slip)
    with get_conn() as conn:
        cur = conn.cursor()
        # 幂等守卫下沉到数据层：**同一 slot 内**同股已有任何决策行（含反向）即拒绝。
        # 2026-09-24 实发问题：手动触发+线程并发下 LLM 两次跑出 buy 和 sell
        # 各插入一行（UNIQUE 只限 trade_date+code+side，方向不同不拦），
        # 同日买+卖双开导致持仓推导=0 但两笔都待结算、账目语义错乱。
        # 改为按 slot 判定：同一轮里仍只允许一个方向，但**不同轮次可以各自决策**，
        # 这正是「每 30 分钟判断一次」需要的语义。
        # 2026-11-20 时间戳升级：trade_date 变 timestamp，防重粒度仍是「日+slot」。
        cur.execute("SELECT 1 FROM sa_paper_trades WHERE trade_date::date = %s::date AND slot = %s "
                    "AND code = %s AND status <> 'skipped' LIMIT 1", (today, slot, code))
        if cur.fetchone():
            return False, "该股本轮已有决策，跳过"
        account = _account_row(cur)
        positions = _derive_paper_positions(cur)
        me = positions.get(code)
        fees_c = conf.get("fees")
        # 收市闸门（权威）：真实市场收市后接不到单，模拟盘不能拿收盘价成交。
        # 行情接口收市后照样返回价格，所以必须自己判时段 + 校验快照时间。
        _st = market_session_state(code)
        if not _st["open"]:
            return False, f"{_st['market'] or '市场'}不在交易时段（{_st['reason']}），不成交"
        _fresh, _why = quote_is_fresh(
            quote, max_age_minutes=int(conf.get("quote_max_age_min") or 0))
        if not _fresh:
            return False, f"行情不可用于成交：{_why}"
        if action == "buy":
            # 持仓只数上限的**权威**校验点。run_decisions 里已经先剔过一轮候选
            # （为了省 LLM 调用），但手动触发 / 止损自动卖出后的加仓 / 未来新增
            # 的调用路径都只到这里，所以真正的闸门必须落在这里。
            # 加仓（me 已存在）不占新名额，不受限制。
            # 锚定票豁免（anchor_code 传入时）：空仓躲暴跌后的回补不能被其他
            # 持仓占满卡死 —— 「必须买回」是锚定使命的硬要求。默认 None 时
            # 条件与从前完全一致，非锚定路径行为逐字节不变。
            limit = position_limit_status(cur, conf)
            if not me and limit["full"] and code != anchor_code:
                cur.execute(
                    _insert_trade_sql(),
                    (code, stock["name"], now_ts, slot, "buy", 0, price, 0,
                     decision["confidence"], decision["stop_loss_pct"],
                     decision["reasoning"], decision.get("report", ""),
                     json.dumps({"decision": decision}, ensure_ascii=False),
                     "skipped", 0, "{}"))
                conn.commit()
                return False, (f"持仓只数已达上限 {limit['held']}/{limit['cap']}，"
                               f"不再开新仓（记为 skipped；卖出不受此限）")
            budget = account["total_value"] * float(decision["target_value_pct"]) / 100
            budget = min(budget, account["cash"])
            if shares_override is not None:
                # 做 T 买回：额度按「要买回的股数 × 现价」定，不再由 LLM 的
                # target_value_pct 决定（那一栏对做 T 无意义）。
                budget = min(budget, max(0, int(shares_override)) * price)
            # 追高闸门：**只拦新开仓**，加仓已持仓的票不受影响（不新增风险敞口）。
            # 放在这里而不是只写进提示词，是因为 LLM 会自己把「不要追高」论证掉
            # —— NeurIPS《The Losing Winner》实证 LLM 系统性 reward-hack 代理目标。
            if not me:
                _chase = chase_check(bars or [], conf)
                if _chase:
                    cur.execute(
                        _insert_trade_sql(),
                        (code, stock["name"], now_ts, slot, "buy", 0, price, 0,
                         decision["confidence"], decision["stop_loss_pct"],
                         decision["reasoning"], decision.get("report", ""),
                         json.dumps({"decision": decision, "veto": "chase"},
                                    ensure_ascii=False), "skipped", 0, "{}"))
                    conn.commit()
                    return False, f"追高闸门：{_chase}，禁止新开仓（记为 skipped）"
            # 波动率自适应止损：ATR 止损与 stop_loss_max_pct 上限取**较小**的那个。
            # 两者都是「收紧」方向，所以 min；ATR 关掉时退回 LLM 给的值。
            _bars = bars or []
            _atr_sl, _atr_note = vol_adjusted_stop(_bars, conf)
            _sl = float(decision["stop_loss_pct"] or 0)
            if _atr_sl and _atr_sl > 0:
                decision["stop_loss_pct"] = min(_sl, _atr_sl) if _sl > 0 else _atr_sl
            if decision["stop_loss_pct"] is not None:
                decision["stop_loss_pct"] = min(
                    float(decision["stop_loss_pct"]),
                    float(conf.get("stop_loss_max_pct") or 100))
            max_pos_value = account["total_value"] * float(conf["max_position_pct"]) / 100
            if me:
                budget = min(budget, max(0, max_pos_value - me["shares"] * me["cost"]))
            # 申报单位按品种走：主板/创业板/ETF 100 股整数倍，科创板最少 200 股
            # 且超出后 1 股递增（原来一律 //100*100，科创板会算出 100 股的废单）
            shares = buy_shares_for(code, stock.get("name", ""), budget, price)
            if shares < 1:
                cur.execute(
                    _insert_trade_sql(),
                    (code, stock["name"], now_ts, slot, "buy", 0, price, 0,
                     decision["confidence"], decision["stop_loss_pct"],
                     decision["reasoning"], decision.get("report", ""),
                     json.dumps({"decision": decision, "raw": decision.get("raw", "")},
                                ensure_ascii=False), "skipped", 0, "{}"))
                conn.commit()
                why = ("科创板最少 200 股，预算不足" if is_star_market(code)
                       else "现金或仓位上限不足，不足 1 手")
                return False, f"{why}，未成交（记为 skipped）"
            value = shares * price
            fee = trade_fees(code, stock.get("name", ""), "buy", value, fees_c)
            # 现金约束要把费用算进去：否则「买得起」但「付完钱就变负」
            while shares >= 1 and value + fee["total"] > account["cash"]:
                shares -= 100 if not is_star_market(code) else 1
                if shares < 1:
                    break
                value = shares * price
                fee = trade_fees(code, stock.get("name", ""), "buy", value, fees_c)
            if shares < 1:
                cur.execute(
                    _insert_trade_sql(),
                    (code, stock["name"], now_ts, slot, "buy", 0, price, 0,
                     decision["confidence"], decision["stop_loss_pct"],
                     decision["reasoning"], decision.get("report", ""),
                     json.dumps({"decision": decision}, ensure_ascii=False),
                     "skipped", 0, "{}"))
                conn.commit()
                return False, "现金不足以支付成交额与手续费，未成交（记为 skipped）"
            cur.execute(_insert_trade_sql(),
                        (code, stock["name"], now_ts, slot, "buy", shares, price, value,
                         decision["confidence"], decision["stop_loss_pct"],
                         decision["reasoning"], decision.get("report", ""),
                         json.dumps({"decision": decision}, ensure_ascii=False), "open",
                         fee["total"], json.dumps(fee, ensure_ascii=False)))
            cur.execute("UPDATE sa_paper_account SET cash = cash - %s, updated_at = now() "
                        "WHERE id = 1", (value + fee["total"],))
            conn.commit()
            return True, (f"买入 {shares} 股 × {price:g}，费用 {fee['total']:g}"
                          f"（佣金 {fee['commission']:g}"
                          + (f" + 过户费 {fee['transfer']:g}" if fee["transfer"] else "")
                          + "）")
        if action == "sell":
            if not me:
                cur.execute(
                    _insert_trade_sql(),
                    (code, stock["name"], now_ts, slot, "sell", 0, price, 0,
                     decision["confidence"], None, decision["reasoning"],
                     decision.get("report", ""),
                     json.dumps({"decision": decision}, ensure_ascii=False),
                     "skipped", 0, "{}"))
                conn.commit()
                return False, "无持仓可卖（记为 skipped）"
            # T+1 闸门：A股当天买的当天不能卖。盘中多轮交易后这条必须有，
            # 否则模拟盘会干出真实盘做不到的事，胜率统计直接失真。
            free, held, rule_note = sellable_shares(cur, code, stock.get("name", ""), today)
            if free < held:
                if free < 1:
                    cur.execute(
                        _insert_trade_sql(),
                        (code, stock["name"], now_ts, slot, "sell", 0, price, 0,
                         decision["confidence"], None, decision["reasoning"],
                         decision.get("report", ""),
                         json.dumps({"decision": decision, "rule": rule_note},
                                    ensure_ascii=False), "skipped", 0, "{}"))
                    conn.commit()
                    return False, f"{rule_note}，本次无法卖出（记为 skipped）"
            shares = min(free, held) if free < held else held
            if shares_override is not None:
                # 做 T 高抛：**只卖机动仓那一部分**，不是全清。
                # 这是 AGENTS.md 记了很久的「卖出语义只能清仓」的缺口 ——
                # 原来 shares 完全由 free/held 决定，决策里根本没有「卖多少」这个字段。
                # 仍然不能用超过 T+1 可卖数的那部分（free 是硬上限）。
                shares = min(int(shares_override), free, held)
            if shares < 1:
                return False, f"{rule_note}，无可卖股"
            value = shares * price
            fee = trade_fees(code, stock.get("name", ""), "sell", value, fees_c)
            cur.execute(_insert_trade_sql(),
                        (code, stock["name"], now_ts, slot, "sell", shares, price, value,
                         decision["confidence"], None, decision["reasoning"],
                         decision.get("report", ""),
                         json.dumps({"decision": decision}, ensure_ascii=False), "open",
                         fee["total"], json.dumps(fee, ensure_ascii=False)))
            # 卖出成交了，但它**平掉的那笔买入还没结**。这一行是 2026-09-29 补的，
            # 补的是止损/T+0 卖出后 buy 一直挂着 status='open' 造成的重复结算：
            #   - 结算队列（settle_and_reflect）挑的正是 status='open'，
            #     所以被卖掉的买入 5 个交易日后还会被当「未平仓」再平一次，
            #     _close_trade 里再 cash += value - fee，凭空多出一笔现金；
            #   - 持仓推导只认 shares 的买卖净额，不看 status，所以总资产是对的，
            #     错的只有结算与经验库。
            # 现在按成交价把被平掉的买入就地结算（raw_return 用真实卖价），
            # 并把这条卖出行标成 'closed'（不是持仓了，别再进结算队列）。
            #
            # alpha = 个股区间收益 - 基准指数区间收益。基准取该股所属市场的
            # 指数（上证/深成指/恒指），用**买入日到卖出日**的收盘价算。
            # 胜率统计按 alpha>0 判胜负，所以这里必须算 —— 原来不写 alpha
            # 导致 4 笔已结算全是 NULL，SUM(CASE WHEN alpha>0) 恒为 NULL，
            # 页面胜率恒显 0%（2026-09-29 实测）。
            _alpha, _bench = _alpha_for_round(cur, code, me, price, today, deps)
            # settle_date 传 now_ts（卖出成交时刻，带秒）；today 只给 alpha 的日K窗口用
            _settle_buy_rows(cur, code, shares, price, now_ts,
                             decision.get("report", ""), _alpha, _bench)
            cur.execute("UPDATE sa_paper_trades SET status = 'closed', settle_date = %s, "
                        "settle_price = %s WHERE id = "
                        "(SELECT id FROM sa_paper_trades WHERE code=%s AND trade_date::date=%s::date "
                        " AND slot=%s AND side='sell' AND status='open' ORDER BY id DESC LIMIT 1)",
                        (now_ts, price, code, today, slot))
            # 净回款 = 成交额 - 费用
            cur.execute("UPDATE sa_paper_account SET cash = cash + %s, updated_at = now() "
                        "WHERE id = 1", (value - fee["total"],))
            conn.commit()
            extra = (f" + 印花税 {fee['stamp_duty']:g}" if fee["stamp_duty"] else "")
            return True, (f"卖出 {shares} 股 × {price:g}，费用 {fee['total']:g}"
                          f"（佣金 {fee['commission']:g}{extra}"
                          + (f" + 杂费 {fee['levy']:g}" if fee["levy"] else "") + "）")
        # hold：记录决策理由（可解析性），不占资金、**不产生持仓**。
        # status 用 'none'（无仓位）而不是 'open' —— 否则页面会把这行显示成
        # 「持有中」，和同一行 side 显示的「观望」自相矛盾（2026-09-28 实测
        # 335 行里 308 行是这种）。
        cur.execute(_insert_trade_sql(),
                    (code, stock["name"], now_ts, slot, "hold", 0, None, None,
                     decision["confidence"], None, decision["reasoning"],
                     decision.get("report", ""),
                     json.dumps({"decision": decision}, ensure_ascii=False), "none",
                     0, "{}"))
        conn.commit()
        return False, "观望"


def _insert_trade_sql() -> str:
    return ("INSERT INTO sa_paper_trades "
            "(code, name, trade_date, slot, side, shares, price, value, confidence, "
            " stop_loss_pct, reasoning, report, decision_raw, status, fee_total, fee_detail) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)")


def _ts_str(v) -> str:
    """date/datetime/str → 'YYYY-MM-DD HH:MM:SS'（2026-11-20 时间戳升级）。

    datetime（迁移后的 trade_date）带秒输出；旧 date 对象/字符串原样透传，
    绝不编造时刻。"""
    if hasattr(v, "hour"):
        return v.isoformat(sep=" ", timespec="seconds")
    return str(v or "")


def slot_ts(cycle_date, slot: str) -> str:
    """date + slot('HH:MM'/'HH:MM#N'/'HH:MM-m') → 'YYYY-MM-DD HH:MM:00'。

    **确定性推导**（不用 now()）：sa_paper_cycles 以 (trade_date, slot) 为
    ON CONFLICT 键，同一轮重跑必须得到同一个时间戳，否则幂等失效。
    解析不出时刻的 slot 落 00:00:00。"""
    base = str(cycle_date or "")[:10]
    if not base:
        return ""
    m = re.match(r"^(\d{1,2}):([0-5]\d)", str(slot or "").strip())
    hh = int(m.group(1)) if m else 0
    if not (0 <= hh <= 23):
        hh = 0
    mm = m.group(2) if m else "00"
    return f"{base} {hh:02d}:{mm}:00"


def _weighted_date(d1, shares1, d2, shares2):
    """按股数加权平均两个交易日，返回 date（或无法计算时返回较晚的那个）。

    加仓后持仓的「真实持有期起点」应该往后移：用最早的买入日算 alpha 会把
    基准区间拉长、��统性低估超额收益。取加权平均而不是简单取晚值，是为了让
    起点随仓位结构连续变化，避免加仓一次就跳变。
    纯函数，不碰数据库；入参可以是 date 或 'YYYY-MM-DD' 字符串。
    """
    from datetime import date as _date
    def _to_ord(d):
        if d is None:
            return None
        if isinstance(d, _date):
            return d.toordinal()
        s = str(d)[:10]
        try:
            return _date.fromisoformat(s).toordinal()
        except ValueError:
            return None
    o1, o2 = _to_ord(d1), _to_ord(d2)
    if o1 is None:
        return d2
    if o2 is None:
        return d1
    s1, s2 = float(shares1 or 0), float(shares2 or 0)
    tot = s1 + s2
    if tot <= 0:
        return _date.fromordinal(max(o1, o2))
    w = (o1 * s1 + o2 * s2) / tot
    return _date.fromordinal(int(round(w)))


def _alpha_for_round(cur, code: str, me: dict | None, sell_price: float,
                     today: str, deps: dict) -> tuple[float | None, str]:
    """算这一回合的超额收益 alpha = 个股区间收益 - 基准指数区间收益。

    返回 (alpha, benchmark_symbol)。拿不到基准（K线不足/接口失败）时返回
    (None, "")，调用方把 alpha 留空 —— 统计会自动降级成按 raw_return 判胜负，
    并在返回值里用 win_basis 标明口径，绝不会静默当成 alpha。

    基准口径与 settle_and_reflect 一致：按该股所属市场取指数
    （A 股沪市=上证、深市=深成指、港股=恒指），用买入日到卖出日的收盘价。
    """
    if not me or not me.get("cost"):
        return None, ""
    try:
        em_kline_fn = deps.get("em_kline_fn")
        tx_symbol_fn = deps.get("tx_symbol_fn")
        if not em_kline_fn or not tx_symbol_fn:
            return None, ""
        bench_sym = benchmark_symbol(code)
        closes = fetch_close_series(em_kline_fn, bench_sym, days=30)
        if len(closes) < 2:
            return None, ""
        entry_date = str(me.get("entry_date") or "")[:10]
        if not entry_date:
            return None, ""
        # 买入日之后的基准收盘序列（买入日当天的收盘作为起点）
        later = sorted(d for d in closes if d >= entry_date)
        if len(later) < 2:
            return None, ""
        bench_ret = closes[later[-1]] / closes[later[0]] - 1
        raw_ret = sell_price / float(me["cost"]) - 1
        return raw_ret - bench_ret, bench_sym
    except Exception as exc:
        print(f"[paper] alpha 计算失败 {code}: {exc}", flush=True)
        return None, ""


# _settle_buy_rows 的 SELECT 列顺序。普通游标返回 tuple，靠它还原成 dict。
# 改这条 SELECT 时必须同步改这里，否则字段会**静默错位**（不报错、算出
# 错的份额和收益）。断言见 %LOCALAPPDATA%\Temp\opencode\test_settle_cursor.py
def make_slot(base: str, n: int = 0) -> str:
    """给 slot 加子序号，让**同一分钟内的多次操作**有独立命名空间。

    背景（2026-10-11）：`sa_paper_trades` 的唯一索引是
    (trade_date, slot, code, side)，且 `_execute_decision` 里还有一条
    「同 slot 同 code 已有任何决策就跳过」的守卫（不限方向）。做 T 要同一天
    对同一代码反复高抛低吸，两者都会被挡死。

    n=0 返回 base 本身（**保持现有行为不变**，老轮次不受影响）；
    n>=1 返回 `base#N`，最长 `10:30#2` = 7 字符，在 VARCHAR(16) 内。
    手动轮次形如 `10:30-m`，加序号变 `10:30-m#2` = 9 字符。
    """
    base = (base or "").strip()
    if not n or n <= 0:
        return base
    return "%s#%d" % (base, int(n))


def remainder_slot(slot: str, orig_id) -> str:
    """部分平仓拆出来的 remainder 行用的 slot。

    为什么必须派生（2026-10-11 修，AGENTS.md 记了很久的未修 bug）：
    原来的 `INSERT ... SELECT` 把 trade_date/slot/code/side **原样复制**，
    于是 remainder 行与被拆的行在唯一索引上完全相同，且 INSERT 在 UPDATE
    **之前**执行 -> 必然 `UniqueViolation:
    sa_paper_trades_trade_date_slot_code_side_key`。实测卖出 600406 时
    `(2026-09-25, '', 600406, buy)` 冲突。**只要走非零股数的卖出就必炸**。

    不能置 NULL：AGENTS.md 记过库里 buy 行有 9 行 slot=''、0 行 NULL，
    **空串会冲突而 NULL 在 PG 唯一索引里不冲突** —— 但 NULL 会让这行在
    「同 slot 幂等」和「按轮次分组报表」里彻底隐身，得不偿失。

    所以派生一个只在整条生命周期里唯一的串：`原slot` + `~` + 原行 id。
    长度：slot 最长 16（现已不会超过 9），`~` + id(≤19) 可能超 16 ->
    超长时退回「时间戳后缀」并截断，保证**永不超长、永不冲突**。
    """
    base = (slot or "").strip()
    suffix = "~%s" % orig_id
    cand = "%s%s" % (base, suffix)
    if len(cand) <= 16:
        return cand
    # 极端情况（slot 已很长）：用源行的 created_at 近似，保留可追溯性
    stamp = datetime.now().strftime("%H%M%S%f")[:12]
    return ("%s~%s" % (base[:16 - len(stamp) - 1], stamp))[:16]


_SETTLE_BUY_COLS = ("id", "trade_date", "slot", "shares", "price", "confidence",
                    "stop_loss_pct", "reasoning", "report", "decision_raw",
                    "fee_total")


def _settle_buy_rows(cur, code: str, sell_shares: int, sell_price: float,
                     today: str, report: str = "", alpha: float | None = None,
                     benchmark: str = "") -> int:
    """卖出成交后，把被平掉的那部分买入就地结算（先进先出）。

    为什么必须有这一步：结算队列 settle_and_reflect 挑的是 status='open'。
    卖出只插 sell 行、buy 仍挂 'open' 的话，被止损卖掉的买入会在 5 个交易日后
    被当成「还持有」再结一次 —— _close_trade 会再插一笔反向的「到期平仓」行，
    并执行 cash += value - fee，而那笔现金卖出当天就已经回过账，等于凭空多钱。
    2026-09-29 实测：库里当时有 20 笔这样的行等着被重复结算。

    - 先先进出逐笔核销（buy 的 id 升序），与 _derive_paper_positions 的口径一致
    - 部分平仓时把买入按比例拆成「已平仓的那份」+「仍持有的那份」，不改动原行的
      shares，避免动到还没卖出的仓位
    - raw_return 用**真实卖价**算，经验库和收益率统计才是对的
    - alpha/basename 传入时一并写入。2026-09-29 起必须传：胜率统计按
      alpha_return>0 判胜负（相对基准才是「胜率」该有的含义），不传 alpha
      会让统计降级成按 raw_return 判并在返回值里标明口径已降级。
    """
    left = int(sell_shares or 0)
    if left < 1 or sell_price <= 0:
        return 0
    cur.execute("SELECT " + ", ".join(_SETTLE_BUY_COLS) +
                """ FROM sa_paper_trades
                   WHERE code=%s AND side='buy' AND status='open'
                   ORDER BY id""", (code,))
    rows = cur.fetchall()
    closed = 0
    for r in rows:
        if left <= 0:
            break
        # 调用方 _execute_decision 用的是普通游标（行是 tuple），而本函数按
        # dict 取字段 —— 2026-10-08 实测崩在这行（TypeError: tuple indices
        # must be integers or slices, not str），只要该股有未平仓的买入行，
        # 卖出结算必抛异常 → 事务回滚 → 卖单不落库。
        # 与本文件 _account_row / _derive_paper_positions 同样的兼容写法。
        if not isinstance(r, dict):
            r = dict(zip(_SETTLE_BUY_COLS, r))
        bought = int(r["shares"] or 0)
        if bought < 1:
            continue
        entry = float(r["price"] or 0)
        if not entry:
            left -= bought
            continue
        take = min(bought, left)
        raw_ret = (sell_price / entry - 1)
        if take >= bought:
            # 整笔核销：买入行直接进已结算
            cur.execute("""UPDATE sa_paper_trades
                           SET status='resolved', settle_date=%s, settle_price=%s,
                               raw_return=%s, alpha_return=%s, benchmark=%s,
                               auto_closed=COALESCE(auto_closed, FALSE)
                           WHERE id=%s""",
                        (today, sell_price, raw_ret, alpha, benchmark, r["id"]))
            closed += 1
        else:
            # 部分核销：把没卖出的那部分拆成新行留 'open'，原行变成已平仓的那份
            keep = bought - take
            keep_price = entry
            keep_value = keep * keep_price
            keep_fee = float(r["fee_total"] or 0) * keep / bought
            cur.execute("""INSERT INTO sa_paper_trades
                         (code, name, trade_date, slot, side, shares, price, value,
                           confidence, stop_loss_pct, reasoning, report, decision_raw,
                           status, fee_total, fee_detail)
                           SELECT code, name, trade_date, %s, 'buy', %s, price, %s,
                           confidence, stop_loss_pct, reasoning, report,
                           decision_raw, 'open', %s, fee_detail
                         FROM sa_paper_trades WHERE id=%s""",
                         (remainder_slot(r["slot"], r["id"]), keep, keep_value,
                           round(keep_fee, 4), r["id"]))
            cur.execute("""UPDATE sa_paper_trades
                           SET status='resolved', settle_date=%s, settle_price=%s,
                               raw_return=%s, alpha_return=%s, benchmark=%s,
                               shares=%s, value=%s, fee_total=%s
                           WHERE id=%s""",
                        (today, sell_price, raw_ret, alpha, benchmark, take,
                         take * entry, round(float(r["fee_total"] or 0) * take / bought, 4),
                         r["id"]))
            closed += 1
        left -= take
    return closed


# ---------------- 盘中轮次：免 LLM 止损 + 周期台账 ----------------

# 止损失败告警去重集合：{(交易日, code, 原因)}。
# 盘中每 N 分钟一轮，同一故障会反复失败；不去重等于一天发几十条同一条
# 告警，**报警变成噪音就等于没报警**。键里带交易日，所以隔天能重新报。
_STOPLOSS_ALERTED: set = set()


def check_stop_loss(deps: dict, slot: str = "", max_pct: float | None = None,
                    anchor_code: str | None = None) -> dict:
    """盘中免 LLM 的止损扫描：持仓现价跌破各自 stop_loss_pct 立即市价卖出。

    这是「每 N 分钟判断一次」最值钱的一半 —— 止损是最该发生在盘中的动作，
    却完全不需要 LLM（不烧钱、不等 3~10 秒、不会因解析失败而漏掉）。
    止损线取该股最近一笔**未平仓**买入时记录的值（当时 LLM 定的）；
    max_pct 是止损宽度的**上限**：实际止损取 min(LLM给的值, 上限)，把 LLM 定得
    过宽的止损收紧 —— 防止它给个 -15% 形同虚设的止损。上限只收紧、不会把过窄的
    止损放宽（min 而非 max，见下面 sl = min(sl, cap) 那行的说明）。
    逐股 try/except 隔离。

    anchor_code（**2026-12-15 补**）：锚定股代码。锚定股豁免严格止损
    （2026-11-09 用户要求「锚定策略的股，不适用严格止损」）。
    本参数以前**根本没有**，而 app.py 一直按这个契约传 anchor_code=
    每轮盘中轮次都 TypeError 崩掉（2026-12-15 实测：模拟盘 10:00~14:30 的 9/9
    轮全崩，止损与做T一步没跑）。豁免**必须记账**：静默豁免 = 没人知道风控
    对它没生效，所以入 skipped 并在返回里单独报。
    """
    get_conn, quote_fn = deps["get_conn"], deps["quote_fn"]
    conf = {**DEFAULTS, **(deps.get("conf") or {})}
    today = datetime.now().strftime("%Y-%m-%d")
    cap = float(max_pct if max_pct is not None
                else conf.get("stop_loss_max_pct", 5))
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=_real_dict_cursor(deps))
        # 每只票取「最近一笔 open 买入」上记录的止损线
        cur.execute("""
            SELECT DISTINCT ON (code) code, name, stop_loss_pct
            FROM sa_paper_trades
            WHERE side='buy' AND status='open'
            ORDER BY code, id DESC""")
        stops = {r["code"]: r for r in cur.fetchall()}
        positions = _derive_paper_positions(cur)
    targets = [c for c in positions if c in stops]
    # 锚定股豁免严格止损（2026-11-09 用户要求「锚定策略的股，不适用严格止损」）。但保留一行记录，不能静默。
    anchored: list[str] = []
    if anchor_code:
        _ac = str(anchor_code).strip()
        if _ac in targets:
            targets.remove(_ac)
            anchored.append(_ac)
            print(f"[paper] 锚定股 {_ac} 豁免严格止损（用户要求）", flush=True)
    if not targets:
        # ⚠️ 早退也要给全字段：调用方/前端可能直接取 skipped、off_session、
        #   failed，少一个键就变成 KeyError（与下面「混装类型」同一类坑）。
        return {"date": today, "slot": slot, "checked": 0, "sold": [],
                "skipped": [], "off_session": [], "failed": [], "anchored": []}
    # 收市后**不成交**，但仍然要报：否则「止损触发了却没走」会静默。
    # 停牌/隔夜的止损要等下一个交易时段的第一轮处理。
    off_session = [c for c in targets if not market_session_state(c)["open"]]
    tradable = [c for c in targets if c not in off_session]
    # T+1 预筛：A 股当天买入的部分卖不掉。止损不能对锁定的份额生效，
    # 但要记下来「触发了却卖不掉」，否则会误以为风控在正常工作。
    sellable = {}
    with get_conn() as conn:
        c2 = conn.cursor()
        for code in targets:
            free, held, note = sellable_shares(
                c2, code, stops[code].get("name") or positions[code].get("name") or "",
                today)
            sellable[code] = (free, held, note)
    quotes = quote_fn(tradable) if tradable else {}
    # ⚠️ `skipped` 里**必须是 dict**，不能塞代码字符串。
    # 2026-10-08 加的「止损失败告警」在收尾处按 `s.get("FAILED")` 遍历 skipped，
    # 而 `off_session` 恰好是**代码字符串** —— 收盘后（或任何有标的休市/非交易
    # 时段的轮次）全部标的都进 off_session，于是 check_stop_loss **每轮必崩**：
    # 止损卖单已经提交进库，但返回值、失败告警、周期台账全丢。
    # 实测 2026-10-13 15:35 的 cycle 报 `'str' object has no attribute 'get'`。
    # 这类「混装类型」的坑只有测试覆盖到 off_session 分支才抓得到。
    sold, skipped = [], [
        {"code": c, "name": (positions.get(c) or {}).get("name", ""),
         "reason": "非交易时段（收盘/休市），止损待下一交易时段处理"}
        for c in off_session]
    for c in anchored:
        skipped.append({"code": c, "name": (positions.get(c) or {}).get("name", ""),
                        "reason": "锚定股豁免严格止损（用户 2026-11-09 要求）"})
    for code in tradable:
        try:
            q = quotes.get(code) or {}
            price = q.get("price")
            if not isinstance(price, (int, float)) or price <= 0:
                skipped.append({"code": code, "reason": "行情不可得"})
                continue
            row = stops[code]
            sl_raw = row.get("stop_loss_pct")
            sl = float(sl_raw) if sl_raw not in (None, "") else float(conf.get("stop_loss_pct", 8))
            # 宽度上限：把 LLM 定得过宽的止损收紧。**必须是 min 而不是 max**——
            # 原来写的是 `max(sl, cap)`，而 max(8, 5)=8，等于「取更宽的那个」，
            # 上限从来只会在 LLM 给得更紧时把它**放宽**，恰好与意图相反
            # （DEFAULTS 与 config_schema 的注释都写的是「取小值」）。
            # 2026-09-29 实锤：溜溜梅 LLM 要 8% 止损、配置上限 5%，8% 照走不误，
            # 隔夜跳空后实际亏 8.98%。min 只会收紧、不会放宽，符合「上限」语义。
            sl = min(sl, cap)
            cost = positions[code]["cost"]
            pnl_pct = (float(price) / cost - 1) * 100 if cost else 0.0
            if pnl_pct > -sl:
                continue                  # 还没到止损线，继续拿着
            free, held, rule_note = sellable.get(code, (0, 0, ""))
            if free < 1:
                # 触发了但一股都卖不掉（T+1 锁定）—— 必须记下来，否则会误判风控有效
                skipped.append({"code": code, "name": positions[code].get("name", ""),
                                "pnl_pct": round(pnl_pct, 2), "stop_loss_pct": sl,
                                "reason": f"止损已触发但{rule_note}，本轮无法卖出"})
                print(f"[paper] 止损触发但卖不掉 {code} {positions[code].get('name','')} "
                      f"({pnl_pct:.2f}% <= -{sl:g}%)：{rule_note}", flush=True)
                continue
            decision = {
                "action": "sell", "confidence": 100,
                "target_value_pct": 0, "stop_loss_pct": sl,
                "reasoning": (f"盘中止损：现价 {price:g} 较成本 {cost:.4f} 跌 {pnl_pct:.2f}%，"
                              f"触发止损线 -{sl:g}%（免 LLM 自动执行）"),
            }
            stock = {"code": code, "name": row.get("name") or positions[code].get("name") or ""}
            executed, note = _execute_decision(deps, conf, stock, today, decision,
                                               {"price": float(price)}, slot)
            (sold if executed else skipped).append(
                {"code": code, "name": stock["name"], "pnl_pct": round(pnl_pct, 2),
                 "stop_loss_pct": sl, "note": note})
        except Exception as exc:
            traceback.print_exc()
            skipped.append({"code": code, "reason": f"异常: {exc}",
                            "FAILED": True})
    if sold:
        print(f"[paper] 盘中止损 {len(sold)} 只: "
              f"{[s['code'] for s in sold]}", flush=True)
    if off_session:
        print(f"[paper] {len(off_session)} 只持仓已收市，止损待下一交易时段处理: "
              f"{off_session}", flush=True)

    # 止损失败必须**喊人**（2026-10-08 加）。
    # 为什么：`_execute_decision` 用 `with get_conn()`，里面抛异常会
    # **回滚整个事务** —— 刚插的卖单一起没了，于是「已触发但没卖」。
    # 2026-10-08 实测就是这样丢了 3 只（588000 / 513980 / 01024），
    # 而现象只是「今天没止损」，日志里躺着 traceback 但没人第一时间看见。
    # → 与 AGENTS.md「静默降级比报错危险」同源：风控静默失效最糟。
    #
    # 只报 `failed=True`（执行期异常），**不报** T+1 锁定/行情不可得这类
    # 正常跳过 —— 那不是失效，天天发生，报警会变成噪音而被忽略。
    failed = [s for s in skipped if s.get("FAILED")]
    # 去重：`check_stop_loss` 交易时段每 N 分钟跑一轮，同一个故障会一直失败。
    # 不去重的话一天能发几十条同一条告警，**报警变成噪音就等于没报警**。
    # 同一 (code, reason) 当天只报一次；换股票或错误内容变了会重新报。
    global _STOPLOSS_ALERTED
    today_key = today
    fresh = []
    for s in failed:
        key = (today_key, s.get("code"), str(s.get("reason"))[:80])
        if key in _STOPLOSS_ALERTED:
            continue
        _STOPLOSS_ALERTED.add(key)
        fresh.append(s)
    if fresh:
        lines = "\n".join(
            "· %s %s：%s" % (s.get("code"), s.get("name", ""),
                            str(s.get("reason"))[:120]) for s in fresh)
        print(f"[paper] 🔴 止损失败 {len(fresh)} 只（已触发但未成交）:\n{lines}",
              flush=True)
        _notify = deps.get("notify_fn")
        if _notify:
            try:
                _notify("🔴 模拟盘止损失败",
                        "以下持仓**已跌破止损线**但本轮未能卖出"
                        "（异常导致成交回滚，风险敞口仍在）：\n" + lines,
                        event="paper_stoploss_failed")
            except Exception as n_exc:            # noqa: BLE001
                # 通知本身失败绝不能反过来打断止损循环
                print(f"[paper] 止损失败通知发送失败（不影响止损）: {n_exc}",
                      flush=True)
    return {"date": today, "slot": slot, "checked": len(tradable), "sold": sold,
            "skipped": skipped, "off_session": off_session,
            "failed": [s.get("code") for s in fresh], "anchored": anchored}


def record_cycle(deps: dict, cycle_date: str, slot: str, kind: str = "intraday",
                 trigger: str = "", planned: int = 0, acted: int = 0,
                 holds: int = 0, skipped: int = 0, elapsed_ms: int = 0,
                 error: str = "", note: str = "") -> None:
    """写一条周期台账（同一 date+slot 覆盖写，重试不会堆重复行）。

    `note`：运行中进度文案（2026-10-14 加）。整轮跑完后由调用方清空，
    否则页面会一直显示「已判 12/43」这种中途数字。
    """
    try:
        with deps["get_conn"]() as conn:
            conn.cursor().execute(
                "INSERT INTO sa_paper_cycles "
                "(trade_date, slot, kind, trigger, planned, acted, holds, skipped, "
                " elapsed_ms, error, note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (trade_date, slot) DO UPDATE SET "
                " kind=EXCLUDED.kind, trigger=EXCLUDED.trigger, planned=EXCLUDED.planned, "
                " acted=EXCLUDED.acted, holds=EXCLUDED.holds, skipped=EXCLUDED.skipped, "
                " elapsed_ms=EXCLUDED.elapsed_ms, error=EXCLUDED.error, "
                " note=EXCLUDED.note, created_at=now()",
                (slot_ts(cycle_date, slot), slot, kind, trigger, planned, acted, holds, skipped,
                 elapsed_ms, error[:2000], note[:2000]))
            conn.commit()
    except Exception as exc:
        print(f"[paper] record_cycle 失败: {exc}", flush=True)


# ---------------- 结算与反思 ----------------

_SETTLE_LOCK_KEY = 918273646


def _settle_lock(deps: dict):
    """PG 咨询锁 contextmanager：拿不到就让调用方**跳过本轮结算**。

    🔴 为什么结算也必须上锁（2026-10-13 实测撞出来的）：
    `settle_and_reflect` 原本**完全没有互斥**，而 `_paper_run_cycle` 有（进程内锁 +
    咨询锁）。结算的流程是「查 open 行 → 逐个到期 → INSERT 卖行 → UPDATE 买行 resolved」，
    两步之间没有任何保护，于是**两个进程同时结算同一笔**时：

        进程 A INSERT (2026-10-06, '', 00136, sell)  ✅
        进程 B INSERT 同一行                            💥 UniqueViolation

    这在本机不算罕见：多实例部署（AGENTS.md 记过还有两台远端机器连同一个 PG），
    或者本机同时跑着两个实例（我为了验证连开几个 `import app` 就撞上了）。
    后果不是「重复卖出」—— 唯一索引正好挡住了重复卖出，**账本是对的**；
    后果是**失败的那个进程整轮结算中断**（后面的到期交易全部没结算）。

    会话级锁：连接断开自动释放，进程被 kill 也不会留死锁（这正是选它而不是
    `pg_advisory_xact_lock` 的原因 —— 结算跨多个事务，事务级锁早就没了）。
    """
    conn = None
    holder = {}

    class _Lock:
        def __enter__(self):
            nonlocal conn
            try:
                conn = deps["get_conn"]()
                cur = conn.cursor()
                cur.execute("SELECT pg_try_advisory_lock(%s)", (_SETTLE_LOCK_KEY,))
                holder["got"] = bool(cur.fetchone()[0])
                conn.commit()
            except Exception as exc:                  # noqa: BLE001
                print(f"[paper] 取结算锁失败: {exc}", flush=True)
                holder["got"] = False
            return holder["got"]

        def __exit__(self, *a):
            if conn is not None:
                try:
                    cur = conn.cursor()
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_SETTLE_LOCK_KEY,))
                    conn.commit()
                except Exception:                     # noqa: BLE001
                    pass
                try:
                    conn.close()
                except Exception:                     # noqa: BLE001
                    pass

    return _Lock()


def settle_and_reflect(deps: dict) -> dict:
    """结算到期 open 交易（持有满 holding_days 个交易日自动平仓）+ LLM 复盘 +
    经验入库 + 当日资产快照。价格取不到的交易保持 open 下轮重试。

    ⚠️ 多实例部署时**必须**只有一个进程在结算：已用 PG 咨询锁挡住
    （见 `_settle_lock` 的注释：并发结算会撞 `sa_paper_trades` 的唯一索引）。
    """
    # ⚠️ 必须用 `with`：早先写成 `if not lock.__enter__(): ...` + `try/finally: pass`
    # 的版本**永远不会释放锁**（连接不关 = 会话级锁一直持有）→ 自己把自己锁死。
    with _settle_lock(deps) as got:
        if not got:
            print("[paper] 别的进程正在结算，本轮跳过", flush=True)
            return {"date": datetime.now().strftime("%Y-%m-%d"), "settled": [],
                    "pending": [], "rolled": [],
                    "skipped_reason": "他进程在结算"}
        return _settle_and_reflect_locked(deps)


def _settle_and_reflect_locked(deps: dict) -> dict:
    """真正干活的结算实现。**调用方必须已持有结算咨询锁**（`settle_and_reflect`
    是唯一对外入口，它在 `with _settle_lock(...)` 里调本函数）。"""
    get_conn, em_kline_fn = deps["get_conn"], deps["em_kline_fn"]
    tx_symbol_fn, quote_fn = deps["tx_symbol_fn"], deps["quote_fn"]
    trading_days_fn = deps.get("trading_days_fn")
    notify_fn = deps.get("notify_fn")
    conf = {**DEFAULTS, **(deps.get("conf") or {})}
    hold_days = int(conf["holding_days"])
    today = datetime.now().strftime("%Y-%m-%d")
    settled, pending, rolled = [], [], []
    # 做T票豁免到期强平（2026-10-11）。`_close_trade` 是**全部平仓**，
    # 而做T的前提是「底仓永不动」—— 不豁免的话，持有到第 N 个交易日
    # 底仓和机动仓会被一起清掉，做T 白做。
    exempt = _t_exempt_codes(deps, get_conn)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=_real_dict_cursor(deps))
        cur.execute(
            "SELECT * FROM sa_paper_trades WHERE status = 'open' "
            "AND side IN ('buy','sell') AND trade_date::date < %s::date ORDER BY id", (today,))
        opens = [dict(r) for r in cur.fetchall()]
    for t in opens:
        try:
            code = t["code"]
            if code in exempt:
                rolled.append({"id": t["id"], "code": code,
                               "reason": "做T票豁免到期强平（底仓不动）"})
                continue
            # 目标价触发（2026-10-11）：`expected_up_pct` 从「只用于买入排序」
            # 升级为**离场触发**。涨到目标位就止盈离场，不必等到期满。
            tgt = _target_price_pct(t)
            # 每笔自己的计划持有期；老决策没有这个字段时退回全局值
            hold = _hold_days_of(t) or hold_days
            held = trading_days_fn(str(t["trade_date"])[:10], datetime.now()) \
                if trading_days_fn else 0
            if held < hold and not tgt:
                continue
            symbol = tx_symbol_fn(code)
            closes = fetch_close_series(em_kline_fn, symbol, days=hold + 30)
            dates = sorted(closes)
            entry_dates = [d for d in dates if d >= str(t["trade_date"])[:10]]
            if len(entry_dates) < hold + 1:
                pending.append({"code": code, "reason": "收盘价序列不足，下轮重试"})
                continue
            if tgt:
                # 找第一个「收盘价达到目标」的日子
                entry_price0 = float(t["price"])
                goal = entry_price0 * (1 + tgt / 100.0)
                hit_date = next((d for d in entry_dates if closes[d] >= goal), None)
                if hit_date:
                    settle_date, settle_price = hit_date, closes[hit_date]
                else:
                    if held < hold:
                        continue          # 没到目标也没到期，继续拿
                    settle_date = entry_dates[hold]
                    settle_price = closes[settle_date]
            else:
                settle_date = entry_dates[hold]
                settle_price = closes[settle_date]
            # 论点是否兑现（2026-10-11）。**规则判定，不用 LLM 驱动交易** ——
            # LLM 输出不确定，不能让它决定成交。兑现了就滚动一个持有期继续拿。
            keep = _thesis_intact(t, settle_price, closes, settle_date)
            if keep and held >= hold and not tgt:
                rolled.append({"id": t["id"], "code": code, "settle_date": settle_date,
                               "price": settle_price, "ret_pct": round(
                                   (settle_price / float(t["price"]) - 1) * 100, 3),
                               "reason": keep})
                continue
            entry_price = float(t["price"])
            raw_ret = settle_price / entry_price - 1
            bench_sym = benchmark_symbol(code)
            bench_closes = fetch_close_series(em_kline_fn, bench_sym, days=hold_days + 30)
            b_dates = sorted(d for d in bench_closes
                             if str(t["trade_date"])[:10] <= d <= settle_date)
            # 买卖方向对齐：sell 的 alpha 相对「不卖继续持有」
            if t["side"] == "buy":
                bench_ret = (bench_closes[b_dates[-1]] / bench_closes[b_dates[0]] - 1) \
                    if len(b_dates) >= 2 else None
                alpha = raw_ret - bench_ret if bench_ret is not None else None
            else:
                bench_ret = None
                alpha = -raw_ret  # 卖出后下跌=卖对了
            _close_trade(deps, t, settle_date, settle_price, raw_ret, alpha,
                         bench_sym, hold, conf.get("fees"))
            settled.append({"id": t["id"], "code": code, "side": t["side"],
                            "trade_date": str(t["trade_date"])[:10],
                            "entry_price": entry_price,
                            "reasoning": t.get("reasoning") or "",
                            "report": (t.get("report") or "")[:600],
                            "settle_date": settle_date,
                            "hold_days": hold,
                            "target_pct": tgt,
                            "exit_kind": "target" if tgt else "maturity",
                            "raw_return": raw_ret, "alpha": alpha})
        except Exception as exc:
            traceback.print_exc()
            print(f"[paper] settle {t.get('code')} failed: {exc}", flush=True)
            pending.append({"code": t.get("code"), "reason": f"结算异常: {exc}"})
    # 反思逐笔进行（LLM 串行，放循环外逐条调）
    for s in settled:
        try:
            _reflect_one(deps, conf, s)
        except Exception as exc:
            print(f"[paper] reflect {s['code']} failed: {exc}", flush=True)
    # 经验蒸馏（P7）+ 膨胀控制 + 资产快照
    with get_conn() as conn:
        cur = conn.cursor()
        try:
            paper_memory.maybe_distill(
                cur, _llm_call, today, every=int(conf.get("distill_every", 20)))
        except Exception as exc:
            print(f"[paper] distill failed: {exc}", flush=True)
        try:
            paper_memory.prune(cur, int(conf.get("keep_per_ticker", 30)))
        except Exception as exc:
            print(f"[paper] prune failed: {exc}", flush=True)
        conn.commit()
    # 自进化：补历史经验 + 规则退役（2026-10-12）。
    # 放在**结算主流程之外**：补历史会烧 LLM，绝不能拖住/打断平仓与快照。
    evo_state: dict = {}
    try:
        import self_evolution as _evo
        _ec = {**_evo.DEFAULTS, **(conf.get("self_evolution") or {})}
        if _ec.get("enabled") and _ec.get("backfill"):
            with get_conn() as conn2:
                cur2 = conn2.cursor(cursor_factory=_real_dict_cursor(deps))
                _bf = _evo.backfill(cur2, _llm_call,
                                    max_rows=int(_ec.get("max_backfill", 20)),
                                    keep_per_ticker=int(conf.get("keep_per_ticker", 30)))
                cur2.execute("SELECT count(*) AS n FROM sa_paper_reflections")
                _n = cur2.fetchone()
                _n = (_n.get("n") if isinstance(_n, dict) else _n[0]) if _n else 0
                conn2.commit()
            _bf["lessons_total"] = int(_n)
            _bf["added_count"] = len(_bf.get("added") or [])
            _bf["failed_count"] = len(_bf.get("failed") or [])
            evo_state = _bf
            if _bf["added_count"]:
                print(f"[paper] 自进化补经验 {_bf['added_count']} 条"
                      f"（经验库现共 {int(_n)} 条）", flush=True)
            if _bf["failed_count"]:
                print(f"[paper] 自进化补经验失败 {_bf['failed_count']} 条: "
                      f"{_bf['failed'][:3]}", flush=True)
    except Exception as exc:
        print(f"[paper] 自进化 backfill 失败（不影响结算）: {exc}", flush=True)
    snap = _snapshot_equity(deps)
    # 目标模式：结算完净值就该判定目标（达标/到期）。放在快照之后——进度要用
    # 当日收盘总资产，提前判会用到昨天的数。失败不阻塞结算主流程。
    try:
        import paper_goal
        closed = paper_goal.evaluate_active(deps, notify=True)
        if closed:
            snap = {**(snap or {}), "goals_closed": [
                {"id": c["id"], "status": c["status"], "return_pct": c["return_pct"]}
                for c in closed]}
    except Exception as exc:
        print(f"[paper] 目标判定失败（不影响结算）: {exc}", flush=True)
    if notify_fn and settled:
        def _kind(s):
            return "达标止盈" if s.get("exit_kind") == "target" else "到期平仓"
        lines = "\n".join(
            f"{s['side']} {s['code']}：{_kind(s)}，收益 {s['raw_return'] * 100:+.1f}%"
            + (f"，alpha {(s['alpha']) * 100:+.1f}%" if s.get("alpha") is not None else "")
            + (f"，计划持有 {s.get('hold_days')} 日" if s.get("hold_days") else "")
            for s in settled)
        try:
            notify_fn("🧪 模拟交易结算", f"今日结算 {len(settled)} 笔：\n{lines}",
                      event="paper_settle")
        except Exception:
            pass
    if rolled:
        for r in rolled[:10]:
            print(f"[paper] {r.get('code')} 未平仓：{r.get('reason')}", flush=True)
    return {"date": today, "settled": settled, "pending": pending,
            "rolled": rolled, "equity": snap, "evolution": evo_state}


# ---------------- 闭环：每笔持有期 / 目标价 / 论点兑现 / 做T豁免（2026-10-11） ----------------

def _decision_of(t: dict) -> dict:
    """从 decision_raw 里取出 LLM 的原始决策结构（取不到返回空 dict）。"""
    raw = t.get("decision_raw")
    if isinstance(raw, dict):
        return raw.get("decision") or raw
    if isinstance(raw, str) and raw.strip():
        try:
            j = json.loads(raw)
            return (j.get("decision") or j) if isinstance(j, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _hold_days_of(t: dict) -> int | None:
    """这笔**自己**的计划持有期。没有则返回 None（由调用方退回全局值）。"""
    d = _decision_of(t)
    v = d.get("hold_days")
    try:
        v = int(v)
        return v if 1 <= v <= 20 else None
    except (TypeError, ValueError):
        return None


def _target_price_pct(t: dict) -> float | None:
    """目标涨幅（离场的第二种触发）。没有则 None。

    ⚠️ 只在 **buy** 行上取：sell 行的 expected_up_pct 语义是「预期涨回来多少」，
    拿它当止盈目标会导致刚卖出就又触发买回。
    """
    if str(t.get("side")) != "buy":
        return None
    v = _decision_of(t).get("expected_up_pct")
    try:
        v = float(v)
        return v if 1.0 <= v <= 40.0 else None
    except (TypeError, ValueError):
        return None


def _thesis_intact(t: dict, settle_price: float, closes: dict, settle_date: str) -> str:
    """到期末，**当初的论点还成立吗**？成立返回理由串（=继续持有），否则返回空。

    判定全部用**规则**而不是 LLM —— LLM 输出不确定，不能让它决定是否成交。
    三条全过才算论点未破：
      1. 到期末仍不亏（有浮盈）
      2. 没跌破买入时自己设的止损线
      3. 没出现「冲高后大幅回吐」——最高价回撤超过止损幅度，说明预期已实现又吐回去了
    """
    entry = float(t.get("price") or 0)
    if entry <= 0:
        return ""
    ret = (float(settle_price) / entry - 1) * 100
    if ret <= 0:
        return ""
    sl = float(t.get("stop_loss_pct") or 0) or 5.0
    if float(settle_price) < entry * (1 - sl / 100.0):
        return ""
    upto = [v for d, v in closes.items() if d <= settle_date]
    if not upto:
        return ""
    peak = max(float(x) for x in upto)
    dd = (peak - float(settle_price)) / peak * 100 if peak > 0 else 0.0
    if dd > sl * 2:
        return ""                       # 冲高后回吐太多，预期已实现又吐回去
    return ("论点未破：浮盈 %.1f%%、未破 %.0f%% 止损、距最高点仅回撤 %.1f%%"
            " → 延长一个持有期继续持有" % (ret, sl, dd))


def _t_exempt_codes(deps: dict, get_conn) -> set:
    """做T票集合：**有过做T记录** 或 **在 `paper.t_exempt_codes` 里显式标记**。

    不新增表：① 有 `[做T]` 标记的流水就说明是做T票；② 还没做过第一次T的
    用配置预标记，格式沿用既有的 `tplus0_extra` 逗号分隔约定。
    读库失败时返回**空集**（= 不豁免），宁可多平一次也不要静默豁免。
    """
    out = set()
    conf = {**DEFAULTS, **(deps.get("conf") or {})}
    for c in str(conf.get("t_exempt_codes") or "").replace("，", ",").split(","):
        c = c.strip()
        if c:
            out.add(c)
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute("""SELECT DISTINCT code FROM sa_paper_trades
                           WHERE reasoning LIKE %s""", ("[做T]%",))
            out |= {r[0] for r in cur.fetchall() if r[0]}
    except Exception as exc:              # noqa: BLE001
        print(f"[paper] 读做T豁免名单失败（按不豁免处理）: {exc}", flush=True)
    return out


def _close_trade(deps, t, settle_date, settle_price, raw_ret, alpha, bench_sym, hold_days,
                 fee_conf: dict | None = None):
    """平仓落库：写反向成交行 + 回填结算字段 + 现金调整（**净回款要扣手续费**）。"""
    get_conn = deps["get_conn"]
    code, side, name = t["code"], t["side"], t["name"]
    shares = int(t["shares"] or 0)
    value = shares * settle_price if shares else 0
    # 平仓也是一笔真实卖出，同样有佣金+印花税+过户费
    fee = trade_fees(code, name, "sell" if side == "buy" else "buy", value, fee_conf)
    with get_conn() as conn:
        cur = conn.cursor()
        # 反向成交行（auto_close 标记到期强平；status='resolved' 不再进入结算队列）
        cur.execute(
            "INSERT INTO sa_paper_trades "
            "(code, name, trade_date, slot, side, shares, price, value, confidence, "
            " stop_loss_pct, reasoning, report, decision_raw, status, auto_closed, "
            " fee_total, fee_detail) "
            "VALUES (%s,%s,%s,'',%s,%s,%s,%s,NULL,NULL,%s,'',%s,'resolved',TRUE,%s,%s)",
            (code, name, settle_date, "sell" if side == "buy" else "buy",
             shares, settle_price, value, "到期自动平仓",
             json.dumps({"auto_close_of": t["id"]}, ensure_ascii=False),
             fee["total"], json.dumps(fee, ensure_ascii=False)))
        cur.execute(
            "UPDATE sa_paper_trades SET status = 'resolved', settle_date = %s, "
            "settle_price = %s, raw_return = %s, alpha_return = %s, benchmark = %s, "
            "auto_closed = TRUE "
            "WHERE id = %s",
            (settle_date, settle_price, raw_ret, alpha, bench_sym, t["id"]))
        if side == "buy":       # 买入到期平仓：现金回流（净回款 = 成交额 - 费用）
            cur.execute("UPDATE sa_paper_account SET cash = cash + %s WHERE id = 1",
                        (value - fee["total"],))
        else:                   # 卖出到期回补：现金扣回（含费用）
            cur.execute("UPDATE sa_paper_account SET cash = cash - %s WHERE id = 1",
                        (value + fee["total"],))
        conn.commit()


def _reflect_one(deps, conf, s):
    """单笔复盘：Reflector 生成 2-4 句经验并入库。

    s 直接携带原始决策行（id/trade_date/entry_price/reasoning/report），不再回查——
    同股多笔并发结算时按 id 回查会拿错行。
    """
    get_conn = deps["get_conn"]
    trade_id = s["id"]
    digest = (f"{s['side']} {s['code']} @ {s['entry_price']:g}："
              f"{(s['reasoning'] or '')[:120]}")
    bench_ret = (s["raw_return"] - (s["alpha"] or 0)) if s.get("alpha") is not None else None
    hold_n = int(s.get("hold_days") or conf["holding_days"])
    kind = "涨到目标位止盈" if s.get("exit_kind") == "target" else "到期满平仓"
    user = (
        f"【当时决策】{digest}\n"
        f"【分析报告要点】{(s.get('report') or '')[:600]}\n"
        f"【计划持有】{hold_n} 个交易日\n"
        f"【离场方式】{kind}\n"
        f"【结果】{s['trade_date']} 入场 → {s['settle_date']} 结算，区间收益 "
        f"{s['raw_return'] * 100:+.1f}%"
        + (f"，同期基准收益 {bench_ret * 100:+.1f}%，超额 alpha {(s['alpha']) * 100:+.1f}%"
           if bench_ret is not None else "（基准数据缺失，alpha 无法计算）")
        + "\n请核验：当初说的那件事发生了吗？")
    lesson = _llm_call(REFLECTOR_PROMPT, user, task="deep")
    with get_conn() as conn:
        cur = conn.cursor()
        paper_memory.store_lesson(
            cur, trade_id=trade_id, code=s["code"], action=s["side"],
            decision_digest=digest, raw_return=s["raw_return"],
            alpha_return=s["alpha"] if s.get("alpha") is not None else 0.0,
            holding_days=hold_n, benchmark="",
            lesson_text=lesson[:2000], resolved_at=s["settle_date"])
        conn.commit()


def _snapshot_equity(deps) -> dict:
    """写当日资产快照（现金 + 持仓按最新收盘价估值），返回快照 dict。"""
    get_conn, em_kline_fn = deps["get_conn"], deps["em_kline_fn"]
    tx_symbol_fn = deps["tx_symbol_fn"]
    today = datetime.now().strftime("%Y-%m-%d")
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=_real_dict_cursor(deps))
        account = _account_row(cur)
        if account is None:
            return {}
        positions = _derive_paper_positions(cur)
    market_value = 0.0
    for code, p in positions.items():
        closes = fetch_close_series(em_kline_fn, tx_symbol_fn(code), days=10)
        if closes:
            market_value += p["shares"] * closes[max(closes)]
    total = account["cash"] + market_value
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO sa_paper_equity (snap_date, cash, market_value, total, daily_return) "
            "SELECT %s, %s, %s, %s, "
            "(%s - COALESCE((SELECT total FROM sa_paper_equity WHERE snap_date < %s "
            " ORDER BY snap_date DESC LIMIT 1), %s)) / "
            "NULLIF(COALESCE((SELECT total FROM sa_paper_equity WHERE snap_date < %s "
            " ORDER BY snap_date DESC LIMIT 1), %s), 0) "
            "ON CONFLICT (snap_date) DO UPDATE SET "
            "cash = EXCLUDED.cash, market_value = EXCLUDED.market_value, "
            "total = EXCLUDED.total, daily_return = EXCLUDED.daily_return",
            (today, account["cash"], market_value, total,
             total, today, account["initial_cash"], today, account["initial_cash"]))
        cur.execute("UPDATE sa_paper_account SET total_value = %s, updated_at = now() "
                    "WHERE id = 1", (total,))
        conn.commit()
    return {"date": today, "cash": account["cash"], "market_value": market_value,
            "total": total}


# ---------------- 总览 ----------------

def reconcile_account(deps, fix: bool = False) -> dict:
    """用成交流水重算现金，和账面 cash 对账。

    为什么需要：cash 是被增量 UPDATE 的（每次买减、每次卖加），不是从流水
    推导的。一旦某笔 UPDATE 因为并发/异常没落地，账面就会和流水永久对不上，
    而且没有任何地方会报警 —— 表现就是「总资产涨了但说不清是哪来的」
    （2026-09-28 实测差 5000，来自早期守护线程重复启动、两个循环并发下单的时期）。

    fix=False 只报告；fix=True 才把 cash 改写成流水推算值。
    """
    with deps["get_conn"]() as conn:
        cur = conn.cursor()
        cur.execute("SELECT initial_cash, cash FROM sa_paper_account WHERE id = 1")
        row = cur.fetchone()
        if not row:
            return {"ok": False, "error": "模拟账户不存在"}
        initial, cash_book = float(row[0]), float(row[1])
        cur.execute("""SELECT
              COALESCE(SUM(CASE WHEN side='buy'  THEN shares*price + fee_total END),0),
              COALESCE(SUM(CASE WHEN side='sell' THEN shares*price - fee_total END),0)
            FROM sa_paper_trades
            WHERE status <> 'skipped' AND side IN ('buy','sell')""")
        # 注意只能取一次：aggregate 查询只返回一行，第二次 fetchone() 是 None
        r = cur.fetchone()
        buy_sum, sell_sum = float(r[0]), float(r[1])
        cash_calc = round(initial - buy_sum + sell_sum, 2)
        drift = round(cash_book - cash_calc, 2)
        applied = False
        if fix and abs(drift) >= 0.01:
            cur.execute("UPDATE sa_paper_account SET cash = %s, updated_at = now() "
                        "WHERE id = 1", (cash_calc,))
            conn.commit()
            applied = True
    note = ("账面 cash 与成交流水一致 ✓" if abs(drift) < 0.01 else
            "账面比流水多 %.2f 元（早期并发下单时期的遗留，非当前代码路径）" % drift)
    return {"ok": True, "fixed": applied, "initial_cash": initial,
            "buy_total": round(buy_sum, 2), "sell_total": round(sell_sum, 2),
            "cash_book": round(cash_book, 2), "cash_calculated": cash_calc,
            "drift": drift, "note": note}


def account_overview(deps: dict) -> dict:
    """前端总览：账户 + 持仓（按最新收盘估值）+ 近30日快照 + 胜率统计。"""
    get_conn, em_kline_fn = deps["get_conn"], deps["em_kline_fn"]
    tx_symbol_fn, quote_fn = deps["tx_symbol_fn"], deps["quote_fn"]
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=_real_dict_cursor(deps))
        account = _account_row(cur)
        positions = _derive_paper_positions(cur)
        cur.execute("SELECT snap_date, cash, market_value, total, daily_return "
                    "FROM sa_paper_equity ORDER BY snap_date DESC LIMIT 30")
        equity = [dict(r) for r in cur.fetchall()]
        # 统计：2026-09-29 重写。原来的口径有三个错，页面显示成「已结算 4 笔 /
        # 胜率 0%」：
        #   ① 按**行**统计，不按回合。一笔完整的「买入→卖出」会算成 2 行，
        #      而且卖出行本来就被排除在分母外，于是买入胜率和卖出胜率是
        #      两个互不相干的口径，页面却并排显示。
        #   ② wins 用 SUM(CASE WHEN alpha_return>0 ...)，而主动卖出路径
        #      （_settle_buy_rows）根本不写 alpha_return，全是 NULL。
        #      SQL 里 NULL>0 得 NULL，SUM 全 NULL 得 NULL → 前端 ||0 兜成 0
        #      → 胜率恒为 0%。这就是「胜率显示 0%」的直接原因。
        #   ③ 只取 status='resolved'，漏了 status='closed'（卖出平仓），
        #      于是已结算的笔数被系统性低估。
        # 现在：只认**已平仓的买入**（raw_return 非空，即有了结价），
        # 一行买入 = 一个回合，分母/分子都不再被 NULL 污染；
        # alpha 缺失时 wins 退回按 raw_return 判，并在返回值里标明口径。
        cur.execute("""
            SELECT COUNT(*)                                   AS n,
                   COUNT(*) FILTER (WHERE raw_return > 0)     AS wins_raw,
                   COUNT(*) FILTER (WHERE alpha_return > 0)   AS wins_alpha,
                   COUNT(*) FILTER (WHERE alpha_return IS NOT NULL) AS n_alpha,
                   AVG(raw_return)                            AS avg_raw,
                   AVG(alpha_return)                          AS avg_alpha
            FROM sa_paper_trades
            WHERE status IN ('resolved','closed') AND side = 'buy'
              AND raw_return IS NOT NULL""")
        r = cur.fetchone()
        n_all = int(r["n"] or 0)
        n_alpha = int(r["n_alpha"] or 0)
        # 有 alpha 就按 alpha 判（相对基准的胜负，这才是「胜率」该有的含义），
        # 全部缺失时退回 raw_return 判，并把 alpha_wins 置 0 提醒口径已降级。
        if n_alpha:
            wins = int(r["wins_alpha"] or 0)
            basis = "alpha"
        else:
            wins = int(r["wins_raw"] or 0)
            basis = "raw"
        avg_raw = float(r["avg_raw"]) if r["avg_raw"] is not None else None
        avg_alpha = float(r["avg_alpha"]) if r["avg_alpha"] is not None else None
        stats = {
            "n": n_all,
            "wins": wins,
            "avg_raw": avg_raw,
            "avg_alpha": avg_alpha,
            "n_alpha": n_alpha,
            # 前端据此显示「胜率(相对基准)」还是「胜率(绝对收益)」，
            # 避免把两种口径混为一谈。
            "win_basis": basis,
        }
    quotes = quote_fn(list(positions.keys())) if positions else {}
    pos_out = []
    market_value = 0.0
    for code, p in positions.items():
        q = quotes.get(code) or {}
        price = q.get("price")
        if not isinstance(price, (int, float)) or price <= 0:
            closes = fetch_close_series(em_kline_fn, tx_symbol_fn(code), days=5)
            price = closes[max(closes)] if closes else None
        mv = p["shares"] * price if price else 0
        market_value += mv
        pos_out.append({"code": code, "name": p["name"], "shares": p["shares"],
                        "avg_cost": round(p["cost"], 4), "price": price,
                        "market_value": round(mv, 2),
                        "pnl_pct": round((price / p["cost"] - 1) * 100, 2)
                        if price and p["cost"] else None})
    total = (account["cash"] + market_value) if account else 0
    # account 里的 total_value 是数据库列，只在结算(_snapshot_equity)时刷新，
    # 所以盘中一直是陈的。页面拿它和 total / 持仓浮盈一起显示就会「对不上」
    # （2026-09-28 实发：卡片显示 100000、汇总显示 105244）。
    # 这里回填**实时**值，并把列里的旧值单独命名为 stored_total_value 备查。
    if account:
        account = {**account,
                   "stored_total_value": account.get("total_value"),
                   "total_value": round(total, 2)}
    unrealized = round(sum((p["market_value"] - p["shares"] * p["avg_cost"])
                           for p in pos_out if p.get("avg_cost")), 2)
    # 已实现 = 总盈亏 - 未实现。必须单独返回，否则页面只显示「持仓浮盈」时
    # 用户会发现它和「总资产涨幅」差一个数（差的就是平仓那部分）却无从解释。
    realized = round((total - account["initial_cash"]) - unrealized, 2) \
        if account and account.get("initial_cash") else 0.0
    try:
        # cap 来自 **config**，不是 sa_paper_account 那一行 —— 那一行只有
        # initial_cash/cash/total_value 三个字段，从里面取 max_positions 永远是 None
        cap = int((deps.get("conf") or {}).get("max_positions") or 0)
    except (TypeError, ValueError):
        cap = 0
    return {"account": account, "positions": pos_out,
            "market_value": round(market_value, 2), "total": round(total, 2),
            "equity": equity, "stats": stats,
            "positions_count": len(pos_out), "max_positions": cap,
            "positions_full": bool(cap > 0 and len(pos_out) >= cap),
            "positions_room": (max(0, cap - len(pos_out)) if cap > 0 else None),
            "position_pnl": unrealized, "realized_pnl": realized,
            "total_pnl": round(total - account["initial_cash"], 2)
            if account and account.get("initial_cash") else None,
            "total_pnl_pct": round((total / account["initial_cash"] - 1) * 100, 2)
            if account and account.get("initial_cash") else None}


def reset_account(deps: dict, initial_cash: float) -> dict:
    """清空三张业务表并重置账户（前端确认后调用）。"""
    get_conn = deps["get_conn"]
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM sa_paper_reflections")
        cur.execute("DELETE FROM sa_paper_equity")
        cur.execute("DELETE FROM sa_paper_trades")
        cur.execute("DELETE FROM sa_paper_account")
        cur.execute("INSERT INTO sa_paper_account (id, initial_cash, cash, total_value) "
                    "VALUES (1, %s, %s, %s)", (initial_cash,) * 3)
        conn.commit()
    return {"ok": True, "initial_cash": initial_cash}


def deposit(deps: dict, amount: float, note: str = "") -> dict:
    """加本金（入金，2026-11-08 用户要求）：现金、初始资金、总资产三项同步增加。

    三个字段**必须一起动**，少一个都是坑：
    - `cash`：可用现金多了（锚定镜像建仓等要花钱的地方直接受益）；
    - `initial_cash`：收益率分母（total_return = total/initial - 1）。
      只加 cash 不加它，入金当天会被算成「暴赚」；`reconcile_account`
      用 initial_cash + 流水对账，不同步会永久报 drift；
    - `total_value`：`run_decisions` 的买入预算按它 × target_value_pct 算，
      不同步则加进来的钱下一轮才可用（快照是日更的）。

    审计走侧车 `data/paper_deposits.jsonl`（加本金低频，不值得为它建表；
    决策侧车同款套路，写失败只打印不影响入金）。
    """
    get_conn = deps["get_conn"]
    try:
        amt = round(float(amount), 2)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "金额无效"}
    if amt <= 0:
        return {"ok": False, "reason": "加本金金额必须 > 0"}
    if amt > 100_000_000:
        return {"ok": False, "reason": "单次加本金超过上限 1 亿（防误触）"}
    with get_conn() as conn:
        cur = conn.cursor()
        acc = _account_row(cur)
        if acc is None:
            return {"ok": False, "reason": "模拟账户未初始化（先跑一轮或重置账户）"}
        cur.execute("UPDATE sa_paper_account SET cash = cash + %s, "
                    "initial_cash = initial_cash + %s, total_value = total_value + %s, "
                    "updated_at = now() WHERE id = 1", (amt, amt, amt))
        acc2 = _account_row(cur)
        conn.commit()
    _deposit_sidecar(amt, note, acc2)
    print(f"[paper] 加本金 {amt:g}（备注 {note or '无'}），"
          f"现金 {acc2['cash']:g} / 总资产 {acc2['total_value']:g}", flush=True)
    return {"ok": True, "amount": amt, "cash": acc2["cash"],
            "initial_cash": acc2["initial_cash"],
            "total_value": acc2["total_value"]}


def _deposit_sidecar(amount: float, note: str, acc: dict) -> None:
    """入金审计侧车（追加 JSONL；失败只打印）。"""
    try:
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        os.makedirs(data_dir, exist_ok=True)
        p = os.path.join(data_dir, "paper_deposits.jsonl")
        rec = {"ts": datetime.now().isoformat(timespec="seconds"),
               "amount": amount, "note": note,
               "cash_after": acc.get("cash"), "initial_after": acc.get("initial_cash"),
               "total_after": acc.get("total_value")}
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"[paper] 入金侧车写入失败（不影响入金）: {exc}", flush=True)


# ---------------- 回合配对（页面「每笔交易」列表用） ----------------
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def rounds(deps: dict, code: str = "", only_closed: bool = False,
           only_open: bool = False) -> list[dict]:
    """配对出每笔模拟交易的完整过程。返回按最近活动倒序。

    only_closed / only_open 可分别只看已平仓 / 持有中。
    """
    get_conn = deps["get_conn"]
    # 2026-11-20 懒加载：列表接口不再回传 reasoning/report/decision_raw 全文。
    # decision_raw 是 jsonb 大文本（实测 200 行 1.7MB，跨公网回传 13~18s），
    # 曾把 /api/paper/rounds 拖到 42s、前端 Promise.all 整体超时 —— 用户看到
    # 的就是「模拟持仓为空」。这里只传 160 字预览 + 长度；全文由
    # GET /api/paper/trade-text?ids= 按用户展开的那一行取（trade_texts）。
    sql = ("SELECT id, code, name, trade_date, slot, side, shares, price, value, "
           "fee_total, confidence, stop_loss_pct, "
           "left(COALESCE(reasoning, ''), 160) AS reasoning_head, "
           "COALESCE(char_length(reasoning), 0) AS reasoning_len, "
           "COALESCE(char_length(report), 0) AS report_len, "
           "status, auto_closed, settle_date, settle_price, raw_return, "
           "alpha_return, benchmark, created_at "
           "FROM sa_paper_trades WHERE side IN ('buy','sell') "
           "AND status <> 'skipped'")
    params: list = []
    if code:
        sql += "AND code = %s "
        params.append(code)
    sql += "ORDER BY code, id"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(sql, params)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    # ---- 逐只股票独立先进先出核销 ----
    # 2026-09-29 修：第一版把**全表**按 id 顺序塞进同一个 FIFO 队列，结果
    # 512710 的卖出行 id=165 去核销了排在它前面的 000839 买入 id=10，
    # 于是国安股份@2.83 被算成「买入 512710@0.61 卖出」—— 显示成 +29571%。
    # 持仓是按 code 分别推导的（_derive_paper_positions），配对也必须按 code 分组，
    # 否则成交价对不上。ORDER BY code, id 让同code连续，再按 code 切分。
    closed: list[dict] = []
    by_code: dict[str, list[dict]] = {}
    for r in rows:
        by_code.setdefault(r["code"], []).append(r)

    for _code in sorted(by_code):
        closed.extend(_fifo_rounds(by_code[_code]))
    return _sort_rounds(closed, only_closed, only_open)


def _fifo_rounds(rows: list[dict]) -> list[dict]:
    """单只股票的先进先出配对（buy 先进队列，sell 从队首扣）。"""
    open_lots: list[dict] = []      # 未被卖掉的买入
    closed: list[dict] = []         # 已配对的片段
    for r in rows:
        shares = int(r["shares"] or 0)
        if shares <= 0:
            continue
        if r["side"] == "buy":
            open_lots.append(r)
            continue
        # sell：从最早的买入开始扣
        left = shares
        while left > 0 and open_lots:
            lot = open_lots[0]
            lot_sh = int(lot["shares"] or 0)
            take = min(lot_sh, left)
            if take < 1:
                open_lots.pop(0)
                continue
            entry_fee = float(lot["fee_total"] or 0)
            sell_fee = float(r["fee_total"] or 0)
            # 费用按股数分摊到本片段，净投入/净回款都算真实值
            e_in = entry_fee * take / lot_sh if lot_sh else 0.0
            s_out = sell_fee * take / shares if shares else 0.0
            net_in = take * float(lot["price"] or 0) + e_in
            net_out = take * float(r["price"] or 0) - s_out
            closed.append({
                "code": r["code"], "name": r["name"] or lot["name"],
                "entry": {
                    # 2026-11-20 时间戳升级：trade_date 已带成交时刻，全串输出
                    "id": lot["id"], "date": _ts_str(lot["trade_date"]),
                    "slot": lot["slot"] or "",
                    # decided_at = 这一条决策**实际产出**的时刻（2026-10-08 加）。
                    # 不能拿 slot 当决策时间：slot 是轮次开始时刻，而行是决策跑完
                    # 才写的，实测 created_at - slot = p50 11.9 / max 32.6 分钟
                    # （400 行采样，从不为负）。
                    "decided_at": (lot["created_at"].isoformat()
                                   if lot.get("created_at") else ""),
                    "price": float(lot["price"] or 0),
                    "shares": take, "fee": round(e_in, 2),
                    "net_in": round(net_in, 2),
                    "confidence": lot["confidence"],
                    "stop_loss_pct": (float(lot["stop_loss_pct"])
                                      if lot["stop_loss_pct"] is not None else None),
                    # 2026-11-20 懒加载：列表只带 160 字预览 + 长度，全文经
                    # GET /api/paper/trade-text?ids={id} 按需取。列表截断但
                    # **不悄悄弄丢**——按钮永远标注「全文 N 字」，点开即取全文
                    # （沿用 2026-10-11 的原则：展示层不得静默丢数据）。
                    "reasoning_head": lot["reasoning_head"] or "",
                    "reasoning_len": int(lot["reasoning_len"] or 0),
                    "report_len": int(lot["report_len"] or 0),
                },
                "exit": {
                    "id": r["id"], "date": _ts_str(r["trade_date"]),
                    "slot": r["slot"] or "",
                    "decided_at": (r["created_at"].isoformat()
                                   if r.get("created_at") else ""),
                    "price": float(r["price"] or 0),
                    "shares": take, "fee": round(s_out, 2),
                    "net_out": round(net_out, 2),
                    "confidence": r["confidence"],
                    # 卖出侧同买入侧：预览 + 长度，全文懒加载。report_len=0
                    # 表示**免 LLM**（盘中止损本来就没有报告），前端据此显示
                    # 「免 LLM 自动执行，无分析报告」而不是空白。
                    "reasoning_head": r["reasoning_head"] or "",
                    "reasoning_len": int(r["reasoning_len"] or 0),
                    "report_len": int(r["report_len"] or 0),
                },
                "pnl": round(net_out - net_in, 2),
                "pnl_pct": round((net_out / net_in - 1) * 100, 2) if net_in else None,
                "raw_return": (float(lot["raw_return"])
                               if lot["raw_return"] is not None else None),
                "alpha_return": (float(lot["alpha_return"])
                                 if lot["alpha_return"] is not None else None),
                "benchmark": lot["benchmark"] or "",
                "settled": bool(lot["settle_date"]),
                "auto_closed": bool(lot["auto_closed"] or r["auto_closed"]),
                "_last": str(r["trade_date"]),
            })
            left -= take
            if take >= lot_sh:
                open_lots.pop(0)
            else:
                lot["shares"] = lot_sh - take
                lot["fee_total"] = entry_fee - e_in
                break
    # ---- 剩余未卖出的买入 = 持有中的回合 ----
    for lot in open_lots:
        sh = int(lot["shares"] or 0)
        if sh <= 0:
            continue
        fee = float(lot["fee_total"] or 0)
        closed.append({
            "code": lot["code"], "name": lot["name"],
            "entry": {
                "id": lot["id"], "date": str(lot["trade_date"])[:10],
                "slot": lot["slot"] or "",
                "decided_at": (lot["created_at"].isoformat()
                               if lot.get("created_at") else ""),
                "price": float(lot["price"] or 0),
                "shares": sh, "fee": round(fee, 2),
                "net_in": round(sh * float(lot["price"] or 0) + fee, 2),
                "confidence": lot["confidence"],
                "stop_loss_pct": (float(lot["stop_loss_pct"])
                                  if lot["stop_loss_pct"] is not None else None),
                # 懒加载口径与已平仓回合一致（2026-11-20）
                "reasoning_head": lot["reasoning_head"] or "",
                "reasoning_len": int(lot["reasoning_len"] or 0),
                "report_len": int(lot["report_len"] or 0),
            },
            "exit": None,
            "pnl": None, "pnl_pct": None,
            "raw_return": (float(lot["raw_return"])
                           if lot["raw_return"] is not None else None),
            "alpha_return": (float(lot["alpha_return"])
                             if lot["alpha_return"] is not None else None),
            "benchmark": lot["benchmark"] or "",
            "settled": bool(lot["settle_date"]),
            "auto_closed": bool(lot["auto_closed"]),
            "holding_days": _tdays(str(lot["trade_date"])[:10], today()),
            "_last": str(lot["trade_date"]),
        })
    return closed


def _sort_rounds(closed: list[dict], only_closed: bool,
                 only_open: bool) -> list[dict]:
    """过滤 + 计算持有天数 + 按最近活动倒序。"""
    if only_closed:
        closed = [r for r in closed if r["exit"]]
    if only_open:
        closed = [r for r in closed if not r["exit"]]
    for r in closed:
        if r["exit"]:
            r["holding_days"] = _tdays(r["entry"]["date"], r["exit"]["date"])
        r.pop("_last", None)
    closed.sort(key=lambda r: (r["exit"]["date"] if r["exit"] else r["entry"]["date"]),
                reverse=True)
    return closed


def _tdays(d1: str, d2: str) -> int:
    """两个日期之间的自然日数（>=0）。解析失败返回 None。"""
    try:
        a = date.fromisoformat(str(d1)[:10])
        b = date.fromisoformat(str(d2)[:10])
        return max(0, (b - a).days)
    except (ValueError, TypeError):
        return None


def trade_texts(deps: dict, ids) -> list[dict]:
    """按 sa_paper_trades.id 取决策理由 / LLM 报告**全文**（懒加载出口）。

    列表接口（rounds / paper_trades）只传 160 字预览 + 长度，用户展开某一行
    时前端才带 id 调这里 —— 一次只取一两行的全文（几 KB），替代原来整包
    回传 1.7MB jsonb 的 42s 卡死。ids 非法项静默跳过，最多 100 个。
    """
    clean: list[int] = []
    for v in (ids or []):
        try:
            n = int(str(v).strip())
        except (TypeError, ValueError):
            continue
        if n > 0 and n not in clean:
            clean.append(n)
        if len(clean) >= 100:
            break
    if not clean:
        return []
    with deps["get_conn"]() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, reasoning, report FROM sa_paper_trades "
                    "WHERE id = ANY(%s)", (clean,))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        r["reasoning"] = r["reasoning"] or ""
        r["report"] = r["report"] or ""
        r["report_len"] = len(r["report"])
    rows.sort(key=lambda r: clean.index(r["id"]))
    return rows


def today() -> date:
    return datetime.now().date()
