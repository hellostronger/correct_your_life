# -*- coding: utf-8 -*-
"""实盘风控硬规则（2026-12-13）。

背景：把 2026-01~12 的实盘流水复盘（`_loss_attribution.py`，可复跑）落地成规则。
复盘结论：
  · 累计亏损约 60 万 CNY，其中 **74% 来自个股特质**（操作），26% 来自市场 beta；
  · **45% 的买入资金**砸在「已跌 45% 以上」的标的上（深跌抄底），四类买点**全部**亏损；
  · 盈利批次平均持有 **12 天**，亏损批次平均持有 **93 天**（处置效应）；
  · 11-13~11-18 暴跌日批量割肉，比「什么都不做」少赚 **19.5 万**；
  · 主题（AI/算力）占持仓市值一度 **96.8%**，前 5 大持仓占 **80.7%**；
  · 年化双边换手约 **17 倍**，月均 27.5 笔。

这里落地 6 条规则：
  R1 单票上限 / 主题合计上限 —— 集中度闸门（禁加仓，不禁卖出）
  R2 浮亏超过阈值 **禁止加仓**（禁止下跌中摊平成本）
  R3 暴跌日 **禁止卖出类建议**（不在地板上批量割肉）
  R4 亏损单持有超期 **必须复核**（时间止损，只提示不拦截）
  R5 月交易笔数上限（降换手，只提示不拦截）
  R6 减仓**不清仓**（防卖飞：12/07→12/08 智谱 500 股实亏 1.39 万 CNY）

**本模块只产判断与文案，不下单、不写任何账户数据。**
它刻意不 import app（app 一 import 就连库建表，耗时 80 秒起）。
"""
from __future__ import annotations

import datetime as dt

# 卖出类动作：这些会真的减仓，R3 暴跌日闸门管的就是它们。
SELL_ACTIONS = ("t_sell", "hard_stop", "trend_reduce", "spike_reduce")
# 单向减仓（不减到 0）：R6「减仓不清仓」只夹这几类，不碰做 T 的机动仓。
SINGLE_SELL_ACTIONS = ("hard_stop", "trend_reduce", "spike_reduce")
# 加仓类动作：接回、做 T 买回 —— R2/R1 闸门管的就是它们。
ADD_ACTIONS = ("t_buy",)
# 追回（卖飞提醒）：本质是**买回自己卖掉的仓位**，不是加仓摊平，
# 所以只受 R1（单票超限）约束，不受 R2（浮亏禁加仓）约束。
REFILL_ACTIONS = ("t_fly",)

# 集中度占比的分母口径（页面与 API 都照实显示这句话，不许换口径却不说）。
# 选它而不是「账户总资产」的原因：
#   ① sa_daily_pnl 现在是空表，且它是**日终快照**（可能停在几天前）——
#      用它做实时市值的分母，等于拿今天的市值除以昨天的总资产；
#   ② 三个使用方（持仓徽标 / 体检端点 / 做T闸门）必须同一个分母，
#      否则页面上显示的占比和闸门实际判的占比会变成两个数。
# 现金（锚点里的真实现金）不计入分母 —— 现金不涨不跌，摊进分母只会稀释集中度。
BASIS_TEXT = "持仓市值合计（实时市值折人民币，不含现金）"

RISK_DEFAULTS = {
    "enabled": True,
    # ---- R1 集中度 ----
    "max_position_pct": 15.0,        # 单票市值占持仓市值合计上限（%）
    "max_theme_pct": 30.0,           # 同一主题合计占持仓市值合计上限（%）
    "themes": {                      # 主题 -> 逗号分隔的代码清单
        "ai": ("02513,00100,09696,01024,00136,688795,688825,301308,"
               "300058,603366,600478,000158,00992,01888"),
    },
    # ---- R2 禁止下跌中加仓 ----
    "no_add_dd_pct": 15.0,           # 浮亏达到这个幅度就禁止任何加仓建议（%）
    # ---- R3 暴跌日禁卖 ----
    "crash_day_pct": -5.0,           # 单日跌幅 ≤ 这个值 = 暴跌日（%）
    # ---- R4 亏损单限时复核 ----
    "stale_review_days": 30,         # 亏损单持有超过这么多**自然日**必须复核
    #                                  （30 自然日 ≈ 20 个交易日）
    # ---- R5 降换手 ----
    "max_trades_per_month": 8,       # 每月交易笔数上限（超过只提示）
    # ---- R6 减仓不清仓 ----
    "min_keep_pct": 20.0,            # 减仓后至少保留当前持仓的这个比例（%）
}


def _conf(raw: dict | None) -> dict:
    """配置合并：浅层键直接覆盖，themes 做一层深合并（其余主题不丢）。"""
    c = dict(RISK_DEFAULTS)
    raw = raw or {}
    for k, v in raw.items():
        if k == "themes":
            th = dict(RISK_DEFAULTS["themes"])
            if isinstance(v, dict):
                for tk, tv in v.items():
                    th[str(tk)] = tv
            c["themes"] = th
        else:
            c[k] = v
    return c


def _codes(v) -> list[str]:
    """主题清单 -> 代码列表。接受逗号串 / 列表 / None。"""
    if not v:
        return []
    if isinstance(v, (list, tuple, set)):
        items = [str(x) for x in v]
    else:
        items = str(v).replace("，", ",").split(",")
    return [x.strip() for x in items if str(x).strip()]


def theme_of(code: str, conf: dict | None = None) -> str:
    """代码属于哪个主题；不属于任何主题返回空串。"""
    c = _conf(conf)
    code = str(code or "")
    for name, lst in (c.get("themes") or {}).items():
        if code in _codes(lst):
            return str(name)
    return ""


def _num(v, default=None):
    """安全取数：None / bool / NaN / Inf / 非数值 -> default。"""
    try:
        if isinstance(v, bool) or v is None:
            return default
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f
    except (TypeError, ValueError):
        return default


def gate_add(code: str, name: str, pnl_pct, weight_pct=None,
             conf: dict | None = None) -> dict:
    """R1 + R2：这次加仓允许吗？返回 {allowed, rule, why}。

    R2 浮亏线：浮亏达到 `no_add_dd_pct` 就**禁止加仓** —— 这是复盘里最贵的一条：
    45% 的资金砸在已腰斩的标的上，四类买点全亏。
    R1 单票线：这一只已经占持仓市值合计 `max_position_pct` 以上，再加就是加大赌注。
    """
    c = _conf(conf)
    if not c.get("enabled", True):
        return {"allowed": True, "rule": "", "why": ""}
    dd = _num(pnl_pct)
    lim = _num(c.get("no_add_dd_pct"), 15.0)
    if dd is not None and lim is not None and dd <= -abs(lim):
        return {"allowed": False, "rule": "R2",
                "why": ("R2 浮亏禁加仓：浮亏 %.1f%% 已达禁加仓线 %.1f%% —— "
                        "**下跌中不加仓**（只可减、不可摊平）"
                        % (abs(dd), abs(lim)))}
    w = _num(weight_pct)
    wlim = _num(c.get("max_position_pct"), 15.0)
    if w is not None and wlim is not None and w >= abs(wlim):
        return {"allowed": False, "rule": "R1",
                "why": ("R1 单票上限：%s %s 已占持仓市值 %.1f%%（上限 %.1f%%）—— "
                        "**超限票不再加仓**"
                        % (code, (name or "")[:8], w, abs(wlim)))}
    return {"allowed": True, "rule": "", "why": ""}


def gate_sell(quote: dict | None, conf: dict | None = None) -> dict:
    """R3：暴跌日禁止卖出类建议。返回 {allowed, rule, why}。

    暴跌日的定义：**这一只**当日跌幅 ≤ `crash_day_pct`。
    复盘里 11-09/11-10/11-18 三笔最伤的卖出都落在暴跌当天/次日，
    合计 -12.8 万 HKD；11-11 快照对比「不动」少赚 19.5 万 CNY。
    """
    c = _conf(conf)
    if not c.get("enabled", True):
        return {"allowed": True, "rule": "", "why": ""}
    lim = _num(c.get("crash_day_pct"), -5.0)
    if lim is None:
        return {"allowed": True, "rule": "", "why": ""}
    chg = _num((quote or {}).get("change_pct"))
    if chg is None:
        px = _num((quote or {}).get("price"))
        prev = _num((quote or {}).get("prev_close"))
        if px is not None and prev:
            chg = (px / prev - 1) * 100
    if chg is None:
        return {"allowed": True, "rule": "", "why": ""}
    if chg <= lim:
        return {"allowed": False, "rule": "R3",
                "why": ("R3 暴跌日禁卖：当日 %.2f%% ≤ %.1f%% —— "
                        "**暴跌日不执行卖出类建议**（地板上批量割肉是最大单笔伤害）"
                        % (chg, lim))}
    return {"allowed": True, "rule": "", "why": ""}


def hold_days(first_date, today: str | None = None) -> int | None:
    """持仓自然日数。first_date 认 'YYYY-MM-DD' 或 datetime。"""
    if not first_date:
        return None
    s = str(first_date)[:10]
    try:
        d0 = dt.date.fromisoformat(s)
    except ValueError:
        return None
    t = (today or dt.date.today().isoformat())[:10]
    try:
        d1 = dt.date.fromisoformat(t)
    except ValueError:
        d1 = dt.date.today()
    return (d1 - d0).days


def month_trade_count(trades, month: str) -> int:
    """某个月的实盘交易笔数（sa_trades 行）。month 形如 '2026-12'。"""
    if not month:
        return 0
    m = str(month)[:7]
    n = 0
    for t in trades or []:
        if not isinstance(t, dict):
            continue
        d = str(t.get("trade_date") or t.get("date") or "")[:7]
        if d == m:
            n += 1
    return n


def position_audit(rows, total_cny=None, conf: dict | None = None) -> dict:
    """逐票集中度体检。rows 是 app._holdings_with_pnl 的输出。

    返回 {"total_cny", "positions", "rows", "breaches", "top1_pct", "top5_pct"}。
    """
    c = _conf(conf)
    out_rows = []
    mv_sum = 0.0
    for r in rows or []:
        if int(_num(r.get("net_shares"), 0) or 0) <= 0:
            continue
        mv = _num(r.get("market_value_cny"), 0.0) or 0.0
        mv_sum += mv
        out_rows.append({"code": r.get("code"), "name": r.get("name"),
                         "mv_cny": mv, "shares": int(_num(r.get("net_shares"), 0) or 0),
                         "pnl_pct": _num(r.get("pnl_pct")),
                         "pnl_cny": _num(r.get("pnl_cny")),
                         "first_date": str(r.get("first_date") or "")[:10],
                         "theme": theme_of(r.get("code"), c)})
    total = _num(total_cny)
    if not total:
        total = mv_sum
    lim = _num(c.get("max_position_pct"), 15.0) or 15.0
    for x in out_rows:
        x["weight_pct"] = round(x["mv_cny"] / total * 100, 2) if total else 0.0
        x["over_limit"] = bool(x["weight_pct"] >= abs(lim))
    out_rows.sort(key=lambda x: -x["mv_cny"])
    breaches = [x for x in out_rows if x["over_limit"]]
    top5 = sum(x["mv_cny"] for x in out_rows[:5])
    return {"total_cny": round(total, 2), "basis": BASIS_TEXT,
            "positions": len(out_rows),
            "max_position_pct": abs(lim),
            "rows": out_rows,
            "breaches": breaches,
            "top1_pct": out_rows[0]["weight_pct"] if out_rows else 0.0,
            "top5_pct": round(top5 / total * 100, 2) if total else 0.0}


def theme_exposure(rows, total_cny=None, conf: dict | None = None) -> dict:
    """主题敞口：{主题: {pct, mv_cny, codes, over}}。"""
    c = _conf(conf)
    pa = position_audit(rows, total_cny, c)
    total = pa["total_cny"] or 0.0
    lim = _num(c.get("max_theme_pct"), 30.0) or 30.0
    agg = {}
    for x in pa["rows"]:
        th = x.get("theme")
        if not th:
            continue
        a = agg.setdefault(th, {"theme": th, "mv_cny": 0.0, "codes": [], "pct": 0.0, "over": False})
        a["mv_cny"] += x["mv_cny"]
        a["codes"].append(x["code"])
    for a in agg.values():
        a["mv_cny"] = round(a["mv_cny"], 2)
        a["pct"] = round(a["mv_cny"] / total * 100, 2) if total else 0.0
        a["over"] = bool(a["pct"] >= abs(lim))
        a["codes"] = sorted(a["codes"])
    return agg


def stale_losses(rows, conf: dict | None = None, today: str | None = None) -> list:
    """R4：浮亏且持有超期的仓位（只提示，不拦截）。"""
    c = _conf(conf)
    lim = int(_num(c.get("stale_review_days"), 30) or 30)
    out = []
    for r in rows or []:
        if int(_num(r.get("net_shares"), 0) or 0) <= 0:
            continue
        pnl = _num(r.get("pnl_pct"))
        if pnl is None or pnl >= 0:
            continue
        days = hold_days(r.get("first_date"), today)
        if days is None or days <= lim:
            continue
        out.append({"code": r.get("code"), "name": r.get("name"),
                    "pnl_pct": pnl, "hold_days": days,
                    "market_value_cny": _num(r.get("market_value_cny"), 0.0) or 0.0,
                    "why": ("R4 亏损单超期：浮亏 %.1f%%、已持有 %d 自然日（>%d）—— "
                            "**必须复核**，别再自动扛" % (abs(pnl), days, lim))})
    out.sort(key=lambda x: x["market_value_cny"], reverse=True)
    return out


def evaluate_gates(item: dict, *, quote=None, avg_cost=None, held=None,
                     weight_pct=None, sellable=None, conf: dict | None = None) -> list:
    """**纯判定**：算出这条建议会命中哪几条 R1~R6，**一个字节都不改 item**。

    为什么要把判定和执行拆开（2026-12-13）：闸门命中之后要交给 **agent 仲裁**
    （「risk_arbitrator.py」）——agent 可以放行某条规则，而「放行」在物理上
    没法靠「先改了再改回来」实现（容易漏字段、漏还原）。
    所以拆成两段：先纯判定拿到命中列表，**仲裁之后**再由 `apply_hits` 把
    **被维持的**命中落到 item 上。

    命中条目：
      {"rule": "R3", "why": "...", "action": "t_sell", "block": True,
       "effect": "hold"}          # 动作被拦（action→hold、股数清零）
      {"rule": "R6", ..., "block": False, "effect": "clamp_shares", "shares": 1600}
      {"rule": "R2", ..., "block": False, "effect": "zero_big_drop"}
    block=True  = 动作被拦；block=False = 只提示或夹了股数（动作还在）。
    """
    c = _conf(conf)
    hits: list = []
    if not c.get("enabled", True) or not isinstance(item, dict):
        return hits
    action = str(item.get("action") or "hold")
    px = _num(item.get("price"))
    pnl_pct = _num(item.get("pnl_pct"))
    if pnl_pct is None and avg_cost and px:
        pnl_pct = (px / float(avg_cost) - 1) * 100

    # ---- R3 暴跌日禁卖 ----
    if action in SELL_ACTIONS:
        g = gate_sell(quote, c)
        if not g["allowed"]:
            hits.append({"rule": g["rule"], "why": g["why"], "action": action,
                         "block": True, "effect": "hold"})
            action = "hold"

    # ---- R2 + R1 禁加仓（接回 = 加仓）----
    if action in ADD_ACTIONS:
        g = gate_add(item.get("code"), item.get("name"), pnl_pct, weight_pct, c)
        if not g["allowed"]:
            hits.append({"rule": g["rule"], "why": g["why"], "action": action,
                         "block": True, "effect": "hold"})
            action = "hold"

    # ---- R1 追回（卖飞提醒）只受单票上限约束 ----
    if action in REFILL_ACTIONS:
        g = gate_add(item.get("code"), item.get("name"), None, weight_pct, c)
        if not g["allowed"]:
            hits.append({"rule": g["rule"], "why": g["why"], "action": action,
                         "block": True, "effect": "hold"})
            action = "hold"

    # ---- R2/R1 作用于「大跌降本分档加仓」（只提示，不改主动作）----
    bd = item.get("big_drop")
    if isinstance(bd, dict) and int(_num(bd.get("add_shares"), 0) or 0) > 0:
        g = gate_add(item.get("code"), item.get("name"),
                     bd.get("pnl_pct") if bd.get("pnl_pct") is not None else pnl_pct,
                     weight_pct, c)
        if not g["allowed"]:
            hits.append({"rule": g["rule"], "why": g["why"],
                         "action": "big_drop_add", "block": False,
                         "effect": "zero_big_drop"})

    # ---- R6 减仓不清仓（夹股数，不拦动作）----
    if action in SINGLE_SELL_ACTIONS and held:
        keep = _num(c.get("min_keep_pct"), 20.0) or 20.0
        floor_sh = int(held * keep / 100.0)
        cur_sh = int(_num(item.get("shares_suggest"), 0) or 0)
        if floor_sh > 0 and cur_sh > (held - floor_sh):
            new_sh = max(0, held - floor_sh)
            if sellable is not None:
                new_sh = min(new_sh, int(sellable))
            if new_sh < cur_sh:
                why = ("R6 减仓不清仓：原建议减 %d 股会跌破底仓线（至少保留持仓 "
                       "%d%% = %d 股），已下调为 %d 股"
                       % (cur_sh, keep, floor_sh, new_sh))
                hits.append({"rule": "R6", "why": why, "action": action,
                             "block": False, "effect": "clamp_shares",
                             "shares": new_sh})
    return hits


def apply_hits(item: dict, hits: list) -> list:
    """把 `evaluate_gates` 的命中**落到 item 上**（原地修改）。

    只执行被保留的命中（agent 放行的不执行）。
    文案与旧实现逐字对应，不能改口径（页面上那句
    「｜ 风控拦截：...」是用户看的）。
    """
    if not isinstance(item, dict):
        return []
    applied: list = []
    for h in hits or []:
        if not isinstance(h, dict):
            continue
        eff = h.get("effect")
        reason = str(h.get("why") or "")
        if eff == "hold":
            item["action"] = "hold"
            item["shares_suggest"] = 0
            item["action_label"] = "不做（风控拦截）"
            item["risk_blocked"] = True
            item["why"] = ((item.get("why") or "") +
                           "  ｜ 风控拦截：" + reason).strip()
        elif eff == "zero_big_drop":
            bd = item.get("big_drop")
            if isinstance(bd, dict):
                bd["add_shares"] = 0
                bd["total_add_pct"] = 0.0
                bd["blocked"] = reason
                bd["skip_reason"] = reason
                bd["summary"] = (str(bd.get("summary") or "") +
                                 "  ｜ 风控拦截：" + reason).strip()
        elif eff == "clamp_shares":
            item["shares_suggest"] = int(_num(h.get("shares"), 0) or 0)
            item["why"] = ((item.get("why") or "") + "  ｜ " + reason).strip()
        applied.append(h)
    return applied


def apply_gates(item: dict, *, quote=None, avg_cost=None, held=None,
                 weight_pct=None, sellable=None, conf: dict | None = None) -> list:
    """对一条建议应用 R1/R2/R3/R6 闸门，**原地修改 item**，返回命中列表。

    item 至少要有 action / why；big_drop 是可选的（大跌降本建议）。
    命中后动作会被降级为 hold，并在 why 末尾追加原因 —— 绝不静默拦掉。

    两段式的关系：本函数 = 纯判定 + 执行（旧路径，不带 agent 仲裁）。
    带 agent 仲裁的路径用 `evaluate_gates` + `apply_hits` 两段式。
    """
    hits = evaluate_gates(item, quote=quote, avg_cost=avg_cost, held=held,
                          weight_pct=weight_pct, sellable=sellable, conf=conf)
    return apply_hits(item, hits)


def audit(rows, trades=None, conf: dict | None = None, today: str | None = None,
          month: str | None = None, total_cny=None) -> dict:
    """组合级风控体检（持仓页 / API 用）。只读，不改任何数据。

    total_cny = 占比分母，**由调用方给**（app._risk_mv_total：持仓市值合计，
    折人民币、不含现金）。不给就退回「行里带 total_cny」的老用法，
    再没有才用持仓市值合计兜底 —— 三处（持仓徽标 / 体检端点 / 做T闸门）
    必须同一个分母，否则页面上显示的占比和闸门判的占比会变成两个数。
    """
    c = _conf(conf)
    today = today or dt.date.today().isoformat()
    month = month or today[:7]
    total = _num(total_cny)
    if total is None:
        for r in rows or []:
            if r.get("total_cny") is not None:
                total = _num(r.get("total_cny"))
                break
    pa = position_audit(rows, total, c)
    th = theme_exposure(rows, pa["total_cny"], c)
    stale = stale_losses(rows, c, today)
    n_tr = month_trade_count(trades, month)
    tlim = int(_num(c.get("max_trades_per_month"), 8) or 8)
    findings = []
    if pa["breaches"]:
        findings.append({"rule": "R1", "level": "block",
                         "text": ("%d 只单票占比 ≥%.0f%%（上限）：%s"
                                  % (len(pa["breaches"]), abs(_num(c.get("max_position_pct"), 15.0) or 15.0),
                                     "、".join("%s %.1f%%" % (b["code"], b["weight_pct"])
                                              for b in pa["breaches"][:5])))})
    for a in th.values():
        if a.get("over"):
            findings.append({"rule": "R1", "level": "warn",
                             "text": ("主题「%s」合计 %.1f%% ≥%.0f%%（上限）：%s"
                                      % (a["theme"], a["pct"],
                                         abs(_num(c.get("max_theme_pct"), 30.0) or 30.0),
                                         "、".join(a["codes"][:8])))})
    if stale:
        findings.append({"rule": "R4", "level": "warn",
                         "text": ("%d 只亏损单持有超期（>%d 自然日）：%s"
                                  % (len(stale), int(_num(c.get("stale_review_days"), 30) or 30),
                                     "、".join("%s %.1f%%/%d天" % (s["code"], abs(s["pnl_pct"]),
                                                                s["hold_days"])
                                              for s in stale[:5])))})
    if n_tr > tlim:
        findings.append({"rule": "R5", "level": "warn",
                         "text": ("本月已交易 %d 笔（买卖合计，上限 %d）—— 复盘显示年化换手 17 倍，"
                                  "降低频率比提高胜率更现实" % (n_tr, tlim))})
    return {"enabled": bool(c.get("enabled", True)), "today": today, "month": month,
            "total_cny": pa["total_cny"], "basis": BASIS_TEXT,
            "positions": pa["positions"],
            "concentration": {"top1_pct": pa["top1_pct"], "top5_pct": pa["top5_pct"],
                              "max_position_pct": pa["max_position_pct"],
                              "breaches": pa["breaches"], "rows": pa["rows"]},
            "themes": th, "stale_losses": stale,
            "month_trades": {"month": month, "count": n_tr, "limit": tlim,
                             "over": bool(n_tr > tlim)},
            "findings": findings,
            "rules": [
                {"id": "R1", "text": "单票 ≤%.0f%%、主题 ≤%.0f%%（达到即受限）"
                 % (abs(_num(c.get("max_position_pct"), 15.0) or 15.0),
                    abs(_num(c.get("max_theme_pct"), 30.0) or 30.0))},
                {"id": "R2", "text": "浮亏 ≥%.0f%% 禁止加仓"
                 % abs(_num(c.get("no_add_dd_pct"), 15.0) or 15.0)},
                {"id": "R3", "text": "单日跌幅 ≤%.0f%% 不给卖出建议"
                 % abs(_num(c.get("crash_day_pct"), -5.0) or 5.0)},
                {"id": "R4", "text": "亏损单持有 >%d 自然日必须复核"
                 % int(_num(c.get("stale_review_days"), 30) or 30)},
                {"id": "R5", "text": "每月交易 ≤%d 笔"
                 % int(_num(c.get("max_trades_per_month"), 8) or 8)},
                {"id": "R6", "text": "减仓至少保留持仓 %d%%"
                 % int(_num(c.get("min_keep_pct"), 20.0) or 20)},
            ]}