"""LLM 提款建议模块：把提款计划的达成数据喂给模型，生成个性化建议。

⚠️ **调模型的活儿已经搬到 model_client.py**（2026-12-21）：端点、协议、模型名、
档位、兜底链、错误分类全在那边统一管 —— 换模型/换端点只动那一个模块。

这里只留「提款建议」这个业务本身：prompt、上下文拼装。

旧名字（load_llm_conf / save_llm_conf / ask / mask_key / TIERS /
list_upstream_models …）在本模块做**转发**，所以 app.py、wx_chat.py 这些调用点
一行都不用改。

设计：
- 建议文本存云库 sa_plan_advice（一计划多条历史），页面取最新一条。
- 本模块不 import app（避免循环依赖）：上下文由 app.py 组装好传进来。

零成本提醒：调用产生 API 费用；auto_advice 每日每计划至多一次，不会盘中反复触发。
"""

from datetime import datetime

from model_client import (BASE_DIR, CONFIG_FILE, DEFAULT_LLM_CONF, TASK_HINT, TIERS,
                          ask, describe_tiers, list_models as list_upstream_models,
                          load_conf as load_llm_conf, mask_key, model_for,
                          openai_base, save_conf as save_llm_conf, status)

SYSTEM_PROMPT = """\
你是「提款计划」场景的个人持仓顾问，服务于一个本地股票管理系统。用户会给你一段
纯文本上下文：提款计划（目标金额/截止日/进度/系统达成路径与卖出凑钱建议）、
当前持仓明细（成本/现价/浮动盈亏/量能倍数）、自选观察池（未持仓的潜在买入候选，
含行情/市值/量能/行业板块）、板块轮动（评分靠前板块与持仓股板块归属）、
未来数日解禁/增发事件、近期相关新闻标题、大盘量能与指数概况。

请基于且仅基于这些数据，输出一份 Markdown 操作建议，结构固定为：

### 📌 现状判断
（提款达成难度与时间充裕度、组合整体健康度，一两段）

### 💰 卖出建议
（逐只：卖谁 → 为什么 → 建议数量与预计回笼资金 → 时点。优先兑现浮盈高且
量能萎缩/板块走弱的持仓；临近解禁（供给冲击）或增发新股上市（摊薄）的
持仓考虑提前处理；以系统 sell_plan 为基础调整时说明理由）

### 📥 买入建议
（从自选观察池出发：买谁 → 建议投入金额（须留足提款所需，不得为买入挪走
凑钱资金）→ 理由（板块轮动评分靠前、放量、消息面等）。没有合适机会就明确
写「暂无，建议持币」，不要硬凑）

### ⚠️ 风险点
（最多 5 条：集中度、事件冲击、行情依赖、流动性等）

### 🔁 备选路径
（目标不现实时：降目标/延日期/场外补本金的量化权衡）

要求：
- 数字必须来自上下文，禁止编造行情或预测具体点位；不确定就说不确定。
- 每条建议尽量指回上下文里的具体数据（如「浮盈 +12%」「板块评分第 3」「10-14 解禁」）。
- 中文、口语化但专业；总长 700 字以内。
- 结尾单独一行：> ⚠️ 以上由 AI 依据持仓数据生成，仅供参考，不构成投资建议。
"""


def ask_advice(context_text: str, conf: dict | None = None) -> str:
    """调 Claude 生成提款建议，返回 Markdown 文本。失败抛 RuntimeError。"""
    return ask(SYSTEM_PROMPT,
               f"以下是本次提款计划的完整上下文，请生成建议：\n\n{context_text}",
               conf)


def build_context_text(view: dict, held: list[dict], news_titles: list[str],
                       market_note: str, watch_lines: list[str] | None = None,
                       event_lines: list[str] | None = None,
                       sector_lines: list[str] | None = None) -> str:
    """把计划视图 + 持仓明细 + 新闻 + 市场概况拼成喂给模型的纯文本。

    可选增强段（app.py 组好格式化行传进来，None/空 = 省略该段）：
    watch_lines 自选观察池（买入候选）、event_lines 未来解禁/增发事件、
    sector_lines 板块轮动与个股板块归属。
    """
    w, d = view["withdrawn"], float(view["target_amount"])
    lines = [
        f"【计划】截止日 {view['target_date']}（剩 {view['trading_days_left']} 个交易日），"
        f"目标提取 {d:,.0f} 元；已提 {w:,.0f} 元（{w / d * 100:.0f}%），还需 {view['need_now']:,.0f} 元。",
        f"【系统判定】{view.get('difficulty') or '—'}；持仓总市值（折人民币）{view['holdings_mv']:,.0f} 元，"
        + (f"缺口 {view['gap']:,.0f} 元，需组合上涨 {view.get('required_total_pct'):g}%。"
           if view.get("gap", 0) > 0 and view.get("required_total_pct") is not None
           else "市值已覆盖目标，直接卖出凑钱即可。"),
        f"【市场概况】{market_note or '（暂无）'}",
        "【持仓明细】",
    ]
    for h in held:
        lines.append(
            f"- {h['name']}（{h['code']}）：{h['net_shares']} 股，成本 {h['avg_cost']:g}，"
            f"现价 {h.get('price') or '—'}，浮动 {h.get('pnl_pct') if h.get('pnl_pct') is not None else '—'}%，"
            f"市值 {h.get('market_value_cny', h.get('market_value', 0)):,.0f} 元"
            + (f"（量能为前 5 日均量的 {h['vol_ratio']} 倍）" if h.get("vol_ratio") else ""))
    if view.get("sell_plan"):
        lines.append("【系统卖出凑钱建议（按浮盈降序）】")
        for s in view["sell_plan"]:
            lines.append(f"- 卖 {s['name']}（{s['code']}）{s.get('sell_shares') or '?'} 股，"
                         f"回笼约 {s['sell_value']:,.0f} 元（当前浮动 {s['pnl_pct'] if s['pnl_pct'] is not None else '—'}%）")
    if watch_lines:
        lines.append("【自选观察池（未持仓，潜在买入候选）】")
        lines.extend(watch_lines)
    if sector_lines:
        lines.append("【板块轮动】")
        lines.extend(sector_lines)
    if event_lines:
        lines.append("【未来数日解禁/增发事件（抛压与摊薄）】")
        lines.extend(event_lines)
    if news_titles:
        lines.append("【近期新闻标题】")
        lines.extend(f"- {t}" for t in news_titles[:12])
    lines.append(f"（数据时点 {datetime.now().strftime('%Y-%m-%d %H:%M')}，价格为盘中/收盘快照）")
    return "\n".join(lines)