"""风控仲裁：让 **agent 参与** 规则命中的裁决（2026-12-13）。

为什么要有它
------------
R1~R6 是**阈值**：浮亏 15%、单票 15%、主题 30%、暴跌 -5%、超期 30 天、保留 20%。
阈值来自一次全年亏损复盘，是**通用结论**；但同一根阈值落在不同标的上含义完全不同：

* 浮亏 20% —— 是一路腰斩途中，还是大盘拖累下的震荡回撤？
* 单票占比 25% —— 是 AI 主题整体看好，还是单票赌博？
* 单日 -8% —— 是个股利空，还是全市场杀跌？

机械阈值分不出这些，于是用户裁决（2026-12-13）：
**全部规则 agent 都能放行**；但**只在规则命中时才叫它**
（实盘建议每 15 分钟一轮、约 32 只票，每轮都问 = 每天几千次 LLM 调用）。

三条不可协商的纪律
------------------
1. **代码层仍是硬约束**：agent 只能**解除**一条已命中的拦截，不能凭空新增拦截，
   也碰不到 T+1 / 申报单位 / 可卖股数 / 费用这些代码层闸门。
   （与 debate.apply_rating_veto 同款思路：风控必须在 LLM 之外。）
2. **失败即维持**：LLM 没配置 / 超时 / 输出解析不了 / 命中条数超上限 / 理由为空
   —— 一律**按原判定**（不放行）。放行是需要理由的例外，不是「拿不到就默认放行」。
3. **每条放行都留痕**：写进 advisory 的 detail（落库），页面上能查到
   「哪条规则、因为什么、谁放行的」。

模块不 import app（app 一 import 就连库建表）；LLM 调用通过 ask_fn 注入，
默认走 llm_advisor.ask（本项目所有 LLM 调用的统一出口）。
"""
from __future__ import annotations

import json
import re
import time

# 规则条文：给 agent 看（它得知道这条规则想防什么，才能判断是否误伤）
RULE_TEXT = {
    "R1": "单票占比 ≤15%、主题合计 ≤30%（达到即受限）—— 防止集中度押注",
    "R2": "浮亏 ≥15% 禁止加仓 —— 复盘里最贵的一条：45% 的资金砸在已腰斩的标的上，四类买点全亏",
    "R3": "单日跌幅 ≤-5% 不给卖出建议 —— 暴跌日割肉容易卖在地板上，是最大单笔伤害",
    "R4": "亏损单持有 >30 自然日必须复核 —— 别再自动扛",
    "R5": "每月交易 ≤8 笔（买卖合计）—— 降低频率比提高胜率更现实",
    "R6": "减仓后至少保留 20% 持仓 —— 防止一刀切清仓",
}

_ARB_SYSTEM = """你是这个股票系统的「风控仲裁员」。
系统刚对一条实盘建议套用了几条硬规则（全是阈值规则），这些规则来自一次全年亏损复盘。
阈值是死的，但每条命中的完整上下文都在下面，由你逐条裁决。

裁决只有两种：
- uphold（维持拦截）：这条规则在这只票、这个时点上确实成立，按规则办。
- override（放行）：这条规则在这只票上**被机械阈值误伤**，这条建议应该照常执行。

裁决原则：
1. 规则是默认值，不是圣旨。阈值是复盘得出的通用结论，而每只票的情形不同
   （浮亏 20% 可能是一路腰斩途中，也可能是大盘拖累下的震荡回撤；
   单票占比 25% 可能是主题集中，也可能是单票赌博）。
2. **放行必须写得出具体理由**：必须引用上下文里的具体数字或事实
   （例如「当日放量站回 MA20」「这是主题 ETF 的分散配置」「浮亏来自系统性下跌而非个股问题」）。
   空泛的「可以」「风险可控」不算理由；写不出理由就 uphold。
3. **不得编造**：只能使用上下文里给出的数字，不得补充你记忆中的行情、新闻、财报。
4. 你只能**解除**拦截，不能**新增**拦截，也不能改股数。
5. 拿不准就 uphold —— 放行是例外，例外要付理由的代价。
6. 一条建议可能命中多条规则；放行其中一条不等于放行整条建议，请逐条独立裁决。

输出**严格 JSON**，不要任何多余文字：
{"verdicts":[{"id":"h1","decision":"uphold|override","reason":"...","risk":"..."}]}
每条命中都要有且只有一条裁决，id 与输入一致。"""

_JSON_RE = re.compile(r"\{.*\}", re.S)
_BT = chr(96)
_FENCE_RE = re.compile(_BT * 3 + r"(?:json)?\s*(.*?)" + _BT * 3, re.S)


def _extract_json(text: str) -> dict | None:
    """从模型输出里抠 JSON（容忍 json 围栏和前言）。"""
    t = (text or "").strip()
    if not t:
        return None
    if _BT in t:
        for p in _FENCE_RE.findall(t):
            try:
                d = json.loads(p.strip())
                if isinstance(d, dict):
                    return d
            except (ValueError, TypeError):
                continue
    try:
        d = json.loads(t)
        return d if isinstance(d, dict) else None
    except (ValueError, TypeError):
        pass
    m = _JSON_RE.search(t)
    if m:
        try:
            d = json.loads(m.group(0))
            return d if isinstance(d, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def _f(v, default=0.0) -> float:
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f
    except (TypeError, ValueError):
        return default


def build_hit_context(hit: dict, item: dict, hid: str) -> dict:
    """一条命中 + 建议上下文 -> 给 agent 看的事实条目。"""
    rule = str(hit.get("rule") or "")
    eff = str(hit.get("effect") or "")
    act = str(hit.get("action") or "")
    eff_txt = {
        "hold": "拦截动作（动作降级为不做，股数清零）",
        "clamp_shares": "夹股数（建议股数被下调，动作保留）",
        "zero_big_drop": "取消加仓（大跌降本的分档加仓计划被清零）",
    }.get(eff, eff)
    return {
        "id": hid,
        "code": str(item.get("code") or ""),
        "name": str(item.get("name") or ""),
        "rule": rule,
        "rule_text": RULE_TEXT.get(rule, ""),
        "hit_reason": str(hit.get("why") or ""),
        "effect": eff_txt,
        "blocked_action": act,
        "suggest_action": str(item.get("action") or ""),
        "suggest_shares": int(_f(item.get("shares_suggest"), 0)),
        "suggest_why": str(item.get("why") or "")[:300],
        "held": int(_f(item.get("shares"), 0)),
        "cost": round(_f(item.get("cost"), 0.0), 4),
        "price": round(_f(item.get("price"), 0.0), 4),
        "pnl_pct": round(_f(item.get("pnl_pct"), 0.0), 2),
        "weight_pct": item.get("weight_pct"),
        "today_pct": item.get("today_pct"),
    }


def build_user_prompt(ctxs: list) -> str:
    lines = ["以下是本轮需要裁决的规则命中（每条一个 id）：", ""]
    for c in ctxs:
        lines.append("[%s] %s %s" % (c.get("id"), c.get("code"), c.get("name")))
        lines.append("  规则：%s —— %s" % (c.get("rule"), c.get("rule_text")))
        lines.append("  命中原因：%s" % c.get("hit_reason"))
        lines.append("  命中效果：%s（被拦动作：%s）" % (c.get("effect"), c.get("blocked_action")))
        lines.append("  原建议：动作 %s、股数 %s" % (c.get("suggest_action"), c.get("suggest_shares")))
        if c.get("suggest_why"):
            lines.append("  原建议理由：%s" % c.get("suggest_why"))
        lines.append("  持仓：%s 股，成本 %s，现价 %s，浮亏 %s%%" % (
            c.get("held"), c.get("cost"), c.get("price"), c.get("pnl_pct")))
        if c.get("weight_pct") is not None:
            lines.append("  占持仓市值合计：%s%%" % c.get("weight_pct"))
        if c.get("today_pct") is not None:
            lines.append("  当日涨跌：%s%%" % c.get("today_pct"))
        lines.append("")
    lines.append("请逐条输出裁决 JSON（id 与上面一致）：")
    return "\n".join(lines)


# ---- 同一票同一规则同一理由的裁决缓存（避免每 15 分钟重复问）----
_CACHE: dict = {}


def _cache_key(ctx: dict) -> str:
    return "|".join([
        str(ctx.get("code")), str(ctx.get("rule")),
        str(ctx.get("blocked_action")), str(ctx.get("hit_reason"))[:120],
    ])


def clear_cache() -> None:
    """清空裁决缓存（测试用）。"""
    _CACHE.clear()


def parse_verdicts(text: str) -> dict:
    """解析 agent 输出 -> {id: {decision, reason, risk}}。解析不了返回空 dict。"""
    d = _extract_json(text or "")
    if not d:
        return {}
    out = {}
    for v in (d.get("verdicts") or []):
        if not isinstance(v, dict):
            continue
        hid = str(v.get("id") or "").strip()
        if not hid:
            continue
        dec = str(v.get("decision") or "").strip().lower()
        if dec not in ("override", "uphold"):
            # 认不得的写法一律按维持（fail-closed）
            dec = "uphold"
        out[hid] = {"decision": dec,
                    "reason": str(v.get("reason") or "").strip()[:400],
                    "risk": str(v.get("risk") or "").strip()[:400]}
    return out


def _uphold_all(out: dict, ctxs: list, reason: str) -> dict:
    """把一批命中全部标成「维持拦截」并写明原因。

    为什么必须显式回一条 uphold，而不是让调用方自己推断「没有裁决就是维持」：
    「没问成」和「问了、判定维持」在审计上是两件事 —— 页面与日志要能分开看。
    """
    for c in ctxs or []:
        out["verdicts"][c.get("id")] = {
            "decision": "uphold", "reason": reason, "risk": ""}
    return out


def arbitrate(ctxs: list, conf: dict | None = None,
              ask_fn=None, llm_conf: dict | None = None) -> dict:
    """对一批命中做一次 LLM 裁决。返回：

    {called, why, verdicts: {id: {decision, reason, risk}}, model, llm_used,
     cached: [id], skipped: [id]}

    **失败即维持**：任何异常路径都不会返回 override。
    """
    conf = conf or {}
    out = {"called": False, "why": "", "verdicts": {}, "model": "",
           "llm_used": False, "cached": [], "skipped": []}
    if not ctxs:
        out["why"] = "没有命中，无需仲裁"
        return out
    if not conf.get("enabled", True):
        out["why"] = "仲裁未启用（risk.arbitration.enabled=false）"
        return out

    ttl = int(_f(conf.get("cache_seconds"), 7200) or 7200)
    max_hits = int(_f(conf.get("max_hits_per_call"), 20) or 20)
    allow_override = bool(conf.get("allow_override", True))

    now = time.time()
    todo = []
    for c in ctxs:
        key = _cache_key(c)
        hit = _CACHE.get(key)
        if hit and (now - hit[0]) < ttl:
            out["cached"].append(c.get("id"))
            out["verdicts"][c.get("id")] = dict(hit[1])
            continue
        todo.append(c)

    over = todo[max_hits:]
    if over:
        # 超出单次上限的命中**维持原判定**（不放行），并在 why 里说明。
        out["skipped"] = [c.get("id") for c in over]
        for c in over:
            out["verdicts"][c.get("id")] = {
                "decision": "uphold", "reason": "超出单次仲裁上限，按原判定维持",
                "risk": ""}
        todo = todo[:max_hits]

    if not todo:
        out["why"] = "全部命中命中缓存，未调用 LLM"
        out["called"] = False
        return out

    # 没配 LLM -> 维持原判定（不放行）
    if llm_conf is None:
        try:
            import llm_advisor
            llm_conf = llm_advisor.load_llm_conf()
        except Exception as exc:               # noqa: BLE001
            out["why"] = "读 LLM 配置失败（%s），按原判定维持" % str(exc)[:80]
            return _uphold_all(out, todo, out["why"])
    if not (llm_conf or {}).get("enabled") or not (llm_conf or {}).get("api_key"):
        out["why"] = "LLM 未启用或没配 key，按原判定维持"
        return _uphold_all(out, todo, out["why"])

    if ask_fn is None:
        try:
            import llm_advisor
            ask_fn = llm_advisor.ask
        except Exception as exc:           # noqa: BLE001
            out["why"] = "LLM 出口不可用（%s），按原判定维持" % str(exc)[:80]
            return _uphold_all(out, todo, out["why"])

    system = _ARB_SYSTEM
    user = build_user_prompt(todo)
    # ⚠️ max_tokens **不能自己写小**：MiniMax-M3.1-Flash 是推理模型，思考 token
    # 算在这个预算里 —— 给 2000 会被思考吃光（stop_reason=max_tokens、content 空），
    # 看起来像「模型不回答」，其实是预算不够。沿用 llm.max_tokens 全局值（131072）。
    _mt = int(_f(conf.get("max_tokens"), 0) or 0)
    if not _mt:
        _mt = int(_f((llm_conf or {}).get("max_tokens"), 0) or 0) or 8000
    try:
        raw = ask_fn(system, user, conf=llm_conf, max_tokens=_mt,
                     thinking=False, task=str(conf.get("task") or ""))
    except Exception as exc:               # noqa: BLE001
        out["why"] = "LLM 调用失败（%s），按原判定维持" % str(exc)[:120]
        return _uphold_all(out, todo, out["why"])

    out["called"] = True
    out["llm_used"] = True
    out["model"] = str(llm_conf.get("model") or "")
    parsed = parse_verdicts(raw)
    if not parsed:
        out["why"] = "LLM 输出解析不了（不是预期 JSON），按原判定维持"
        out["raw"] = (raw or "")[:400]
        for c in todo:
            out["verdicts"][c.get("id")] = {
                "decision": "uphold", "reason": "仲裁输出解析失败，按原判定维持",
                "risk": ""}
        return out

    for c in todo:
        v = parsed.get(c.get("id"))
        if not v:
            out["verdicts"][c.get("id")] = {
                "decision": "uphold", "reason": "仲裁未覆盖这条命中，按原判定维持",
                "risk": ""}
            continue
        dec = v.get("decision", "uphold")
        reason = str(v.get("reason") or "").strip()
        # 放行必须写得出具体理由：空理由 -> 维持（fail-closed）
        if dec == "override" and (not allow_override or len(reason) < 6):
            dec = "uphold"
            reason = reason or "放行理由为空，按原判定维持"
        elif dec == "override":
            reason = reason + ("｜风险提示：" + v["risk"] if v.get("risk") else "")
        out["verdicts"][c.get("id")] = {"decision": dec, "reason": reason,
                                       "risk": v.get("risk", "")}
        _CACHE[_cache_key(c)] = (now, dict(out["verdicts"][c.get("id")]))

    out["why"] = "已仲裁 %d 条命中（缓存 %d 条、超上限 %d 条）" % (
        len(todo), len(out["cached"]), len(out["skipped"]))
    return out
