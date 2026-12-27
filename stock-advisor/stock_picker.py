# -*- coding: utf-8 -*-
"""选股打分器（2026-12-15）。

用户处在「迷茫期」，需要一个**能给出可执行建议**的选股机制，
维度是净值（历史胜率/净值证据）、政策、前景、板块轮动。

本模块的立场（三条不可协商，别的都可以商量）：

1. **「高胜率」是数字，不是形容词。**
   模块里任何出现胜率的地方，数字都必须来自**真实回测/真实成交记录**，
   并且必须同时给出：样本量、胜率定义、样本区间、是否含成本。
   样本不足 `min_trades_for_rate`（默认 30，与 `strategy_gate.py` 的
   「交易数 <30 样本不足以谈胜率」同口径）时，**只写「样本不足以谈胜率」，
   不写胜率数字**。压根没跑过回测 → 状态 `待验证`。

2. **缺数据 ≠ 中性分。**
   没有政策证据、没有板块数据、因子样本不足 —— 一律标 `missing`
   （不占权重、不进分母），**绝不用 50 分的中性分充数**。
   否则页面看起来每只票都有模有样的分数，实际是编的。
   （与 AGENTS.md 里「数据缺字段不算命中」同一条纪律。）

3. **建议 ≠ 下单。**
   本模块只产出分数与建议文本，**绝不下单、绝不写账户数据**。

另外：**数据过期必须显式降级**（照 `sector.py` 的 degraded 做法）——
板块快照停在 4 天前还说「半导体主线」是误导，宁可标「板块数据已过期」。

模块分层（刻意这样切，为了能离线测）：

    纯计算层（本文件上半部分，零 IO）
        score_evidence / score_policy / score_sector /
        score_fundamental / score_technical
        combine / gate_candidate / decide / build_result
        backtest_score / win_rate_note
    编排层（本文件下半部分，唯一碰 deps 的地方）
        collect(deps, conf) / scan(deps, conf)

编排层只依赖 `deps` 里的可调用对象，**不 import app**（app 一 import 就连库建表，
耗时 80 秒起，见 `risk_rules.py` 顶部的同款说明）。
"""

from __future__ import annotations

import datetime as dt

# ---------------------------------------------------------------------------
# 配置默认值（真值在 config.yaml 的 stock_picker 段，这里是兜底）
# ---------------------------------------------------------------------------

DEFAULTS = {
    "enabled": True,
    # 五个分项的权重（合计 100）。**权重由后端下发**，前端不硬编。
    "weights": {
        "evidence": 30,      # 净值/胜率证据
        "policy": 25,        # 政策面
        "sector": 20,        # 板块轮动
        "fundamental": 15,   # 前景/基本面
        "technical": 10,     # 技术面
    },
    "top_n": 10,             # 候选池展示条数
    "max_candidates": 80,    # 打分上限（先取分数靠前的，避免一次拉几百只行情）
    "buy_score": 65.0,       # 总分 ≥ 这个数才可能给「买」
    "watch_score": 45.0,     # [watch_score, buy_score) → 「等」
    "stale_days": 3,         # 数据超过这个天数算过期 → 降权 + 标注
    "degraded_factor": 0.5,  # 过期分项乘的系数（0.5 = 减半）
    "min_trades_for_rate": 30,   # 谈胜率的最小样本（同 strategy_gate 口径）
    "hold_days": 10,         # 回测持有交易日
    "cost_bps": 30.0,        # 回测单笔双边成本（bps，30 = 0.3%）
    "news_window_days": 14,  # 政策/新闻证据窗口
    "min_confidence": 0.4,   # 给「买」建议要求的最低置信度（有真实数据的权重占比）
    # 🔴 缺分项**不参与归一**（分母只算有分的项）⇒ 缺项的票会被小分母放大。
    # 2026-12-28 生产实测：688146 中船特气缺 sector(20) ⇒ 分母 100 缩到 80 重新归一，
    # 65.09 越过买入线 65 —— 这是**假买入**（板块分按本池均值 34.1 补上则是 58.89 观望）。
    # 所以：缺失权重合计 ≥ 这个数时不给「买」，只给「观望」。0 = 关掉这道闸门。
    "buy_max_missing_weight": 20.0,
    "systemic_penalty": 0.8, # 有**系统性缺失**维度时，置信度再乘这个系数
    # ---- 市场规则闸门 ----
    # 港股没有历史估值 -> 只能纯动量选股；2026-12-15 真机实测港股 55 笔
    # 胜率 34.55%、均笔 -2.88%（比抛硬币还差）。这种规则给的「可买」建议
    # 是要害人的，所以该市场实测胜率低于门槛时不给「买」。
    # **没有证据不拦**：样本不足只是「待验证」，不是负证据。
    "market_rule_gate": True,
    "market_rule_min_win_rate": 50.0,
    # ---- 回测（真实胜率从这里挣出来）----
    "backtest_top_n": 5,       # 每期选几只
    "momentum_days": 60,       # 动量窗口（交易日）
    "backtest_start": "",      # 回测起始日（空 = 用库里最早的数据）
    # 政策面关键词（命中标题即算政策线索）。**没命中不等于没政策**，只代表没有文本证据。
    "policy_keywords": ["政策", "补贴", "国产替代", "专项", "规划", "试点",
                        "关税", "出口管制", "招标", "订单", "批复", "立项"],
}

# 分项的展示名（后端下发，前端照此渲染）
COMP_LABELS = {
    "evidence": "净值/胜率证据",
    "policy": "政策面",
    "sector": "板块轮动",
    "fundamental": "前景/基本面",
    "technical": "技术面",
}

DISCLAIMER = "仅供建议，不构成下单指令；数据以各分项标注的日期为准，行情与数据可能滞后。"


def conf_of(raw: dict | None = None) -> dict:
    """配置合并：浅层覆盖；weights 做一层深合并（缺一项不塌成 0）。"""
    c = dict(DEFAULTS)
    raw = raw or {}
    for k, v in raw.items():
        if k == "policy_keywords" and isinstance(v, str):
            # 网页上配的是逗号串（config_schema 里类型是 str）
            c[k] = [x.strip() for x in v.replace("，", ",").split(",") if x.strip()]
        elif k == "weights" and isinstance(v, dict):
            w = dict(DEFAULTS["weights"])
            for wk, wv in v.items():
                if wv is not None:
                    w[str(wk)] = wv
            c["weights"] = w
        else:
            c[k] = v
    return c


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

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


def _clamp(v, lo=0.0, hi=100.0):
    if v is None:
        return None
    return max(lo, min(hi, float(v)))


def _days_between(earlier: str | None, later: str | None) -> int | None:
    """两个 YYYY-MM-DD 相差几天（later - earlier）。任一为空/非法 -> None。"""
    if not earlier or not later:
        return None
    try:
        d1 = dt.date.fromisoformat(str(earlier)[:10])
        d2 = dt.date.fromisoformat(str(later)[:10])
    except ValueError:
        return None
    return (d2 - d1).days


def _today() -> str:
    return dt.date.today().isoformat()


def _comp(key, score, weight, detail, source, as_of=None, status="ok", extra=None):
    """统一分项结构。前端照这个形状渲染，别在前端猜字段。"""
    out = {
        "key": key,
        "label": COMP_LABELS.get(key, key),
        "score": None if score is None else round(float(score), 1),
        "weight": weight,
        "detail": detail or "",
        "source": source or "",
        "as_of": as_of or "",
        "status": status,      # ok / missing / degraded
    }
    if extra:
        out.update(extra)
    return out


# ---------------------------------------------------------------------------
# ① 净值/胜率证据
# ---------------------------------------------------------------------------

def score_evidence(code, ctx, conf):
    """这一项回答「凭什么相信这只」。

    两个来源，**都不是编的**：
      ① 该票**实盘历史操作**的胜率（按卖出笔数，样本不足不给数）；
      ② 因子合成方向（`factor_zoo` 已验证算子的样本内 rank IC —— 是方向，不是胜率）。

    两者都没有 → 整项 `missing`（不占权重）。
    """
    weight = float(conf["weights"].get("evidence") or 0)
    c = (ctx.get("codes") or {}).get(code) or {}
    tw = c.get("trade_win") or {}
    n = int(_num(tw.get("n"), 0) or 0)
    wins = int(_num(tw.get("wins"), 0) or 0)
    min_n = int(conf.get("min_trades_for_rate") or 30)

    subs = []
    if n >= min_n:
        wr = wins / float(n) * 100.0
        subs.append({"kind": "trade_win_rate", "score": _clamp(wr), "weight": 0.6,
                     "detail": "该票实盘卖出 %d 笔、盈利 %d 笔，胜率 %.1f%%"
                               % (n, wins, wr)})
    elif n > 0:
        subs.append({"kind": "trade_win_rate", "score": None, "weight": 0.6,
                     "detail": "实盘样本仅 %d 笔（<%d），**样本不足以谈胜率**"
                               % (n, min_n)})
    else:
        subs.append({"kind": "trade_win_rate", "score": None, "weight": 0.6,
                     "detail": "没有该票的实盘成交样本"})

    fac = c.get("factor") or {}
    comp = _num(fac.get("composite"))
    level = str(fac.get("confidence") or "none")
    if comp is not None and level in ("medium", "strong"):
        subs.append({"kind": "factor_ic", "score": _clamp(50 + comp * 50), "weight": 0.4,
                     "detail": "因子合成 %+.2f（%s，%d 个算子，样本内 rank IC 方向）"
                               % (comp, level, int(_num(fac.get("n_used"), 0) or 0))})
    else:
        subs.append({"kind": "factor_ic", "score": None, "weight": 0.4,
                     "detail": "因子样本内 IC 不足（confidence=%s），方向不作为依据" % level})

    usable = [s for s in subs if s["score"] is not None]
    if not usable:
        return _comp("evidence", None, weight,
                     "；".join(s["detail"] for s in subs),
                     "实盘成交记录 + 因子快照", status="missing")
    wsum = sum(s["weight"] for s in usable)
    score = sum(s["score"] * s["weight"] for s in usable) / wsum
    return _comp("evidence", score, weight, "；".join(s["detail"] for s in subs),
                 "实盘成交记录 + 因子快照",
                 as_of=str(fac.get("as_of") or "") or None)


# ---------------------------------------------------------------------------
# ② 政策面
# ---------------------------------------------------------------------------

def score_policy(code, ctx, conf):
    """政策/前景的**文本证据**分。

    证据来自三处：新闻（`sa_news`）、候选池原文（公众号/社媒抓取）、
    研报评级（`institution_signals`）。

    关键：一条证据都没有 → `missing`，不是 50 分。
    """
    weight = float(conf["weights"].get("policy") or 0)
    c = (ctx.get("codes") or {}).get(code) or {}
    pol = c.get("policy") or {}
    news = pol.get("news") or []
    evid = pol.get("evidence") or []
    rating = pol.get("rating") or ""
    kws = [str(k) for k in (conf.get("policy_keywords") or [])]

    pos = neg = pol_hit = 0
    hits = []
    for n in news:
        title = str(n.get("title") or "")
        sen = str(n.get("sentiment") or "")
        if sen in ("pos", "正面", "利好"):
            pos += 1
        elif sen in ("neg", "负面", "利空"):
            neg += 1
        # 命中政策关键词的是「政策线索」；没命中但有消息的，也算**文本证据存在**
        # （否则一条负面消息会被当成「没证据」-> missing，风险信号就丢了）
        is_kw = any(k in title for k in kws)
        if is_kw:
            pol_hit += 1
        hits.append({"title": title, "source": n.get("source") or "",
                     "publish_time": n.get("publish_time") or "",
                     "url": n.get("url") or "",
                     "kind": "policy_keyword" if is_kw else "news"})
    for e in evid:
        title = str(e.get("title") or "")
        if any(k in title for k in kws):
            pol_hit += 1
        hits.append({"title": title, "source": e.get("source") or e.get("media") or "",
                     "publish_time": e.get("publish_time") or e.get("first_seen") or "",
                     "url": e.get("url") or "", "kind": "evidence"})

    if not hits and not rating:
        return _comp("policy", None, weight,
                     "没有找到政策/前景的文本证据（**没有证据不等于没政策**）",
                     "sa_news / 候选池原文 / 研报评级", status="missing")

    score = 50.0
    bits = []
    if pol_hit:
        score += min(20.0, 6.0 * pol_hit)
        bits.append("政策关键词命中 %d 条" % pol_hit)
    elif hits:
        bits.append("有 %d 条文本证据但无政策关键词命中（按中性计）" % len(hits))
    if pos:
        score += min(20.0, 5.0 * pos)
        bits.append("正面消息 %d 条" % pos)
    if neg:
        score -= min(25.0, 8.0 * neg)
        bits.append("负面消息 %d 条" % neg)
    if rating:
        r = str(rating)
        if any(k in r for k in ("买入", "增持", "强烈推荐", "推荐")):
            score += 10.0
        elif any(k in r for k in ("卖出", "减持")):
            score -= 10.0
        bits.append("研报评级：%s" % r)
    if evid:
        score += min(10.0, 3.0 * len(evid))
        bits.append("候选池原文证据 %d 条" % len(evid))
    bits.append("新闻窗口 %d 天" % int(conf.get("news_window_days") or 14))
    return _comp("policy", _clamp(score), weight, "；".join(bits),
                 "sa_news / 候选池原文 / 研报评级",
                 as_of=(news[0].get("publish_time") if news else None))


# ---------------------------------------------------------------------------
# ③ 板块轮动
# ---------------------------------------------------------------------------

def score_sector(code, ctx, conf):
    """板块轮动分：取该票**最热**的所属板块分数（主线优先）。

    板块数据过期（`stale_days` 超限）→ 分数打 `degraded_factor` 折，
    并在 detail 里写明「已 N 天未更新」。宁可打折，不能装作是今天的。
    """
    weight = float(conf["weights"].get("sector") or 0)
    c = (ctx.get("codes") or {}).get(code) or {}
    boards = c.get("boards") or []
    sec = ctx.get("sector") or {}
    scores = ctx.get("sector_scores") or {}
    stale_days = int(_num(sec.get("stale_days"), 0) or 0)
    stale = bool(sec.get("stale")) or stale_days > int(conf.get("stale_days") or 3)

    best = None
    best_hk = False
    best_stale = False
    best_stale_days = 0
    best_as_of = sec.get("as_of") or ""
    for b in boards:
        bid = str(b.get("code") or b.get("board_code") or "")
        info = scores.get(bid) or b
        # 港股通(沪/深) 是**成分指数**不是板块：每只港股都属于它，
        # 拿它打分等于没打分 —— 必须跳过（港股板块口径见 hk_sector.py）。
        if str(info.get("kind") or "") == "index":
            continue
        s = _num(info.get("score"))
        if s is None:
            continue
        if best is None or s > best[0]:
            best = (s, info)
            best_hk = bid.upper().startswith("HK")
            if best_hk:
                # 港股板块的新鲜度看**港股日线**，跟 A 股板块快照不是一个新鲜度
                hk = sec.get("hk") or {}
                best_stale_days = int(_num(hk.get("stale_days"), 0) or 0)
                best_stale = (bool(hk.get("stale"))
                              or best_stale_days > int(conf.get("stale_days") or 3))
                best_as_of = hk.get("as_of") or ""
            else:
                best_stale = stale
                best_stale_days = stale_days
                best_as_of = sec.get("as_of") or ""
    if best is None:
        return _comp("sector", None, weight,
                     "该票没有可用的板块评分（板块库缺数据或该票未归类）",
                     "sa_sector_snapshots", as_of=sec.get("as_of"), status="missing")

    s, info = best
    detail = "最热板块 %s（%.1f 分）" % (info.get("name") or best[0], s)
    if info.get("note"):
        # 港股板块把口径写清楚（缺哪一项、按什么权重归一）——
        # 免得有人拿港股 78 分去跟 A 股 78 分比，那不是同一把尺子。
        detail += "；" + str(info["note"])
    status = "ok"
    if best_stale:
        s = s * float(conf.get("degraded_factor") or 0.5)
        detail += ("；⚠️ 板块数据已 %d 天未更新（%s）—— 本项已按 %.0f%% 折算"
                   % (best_stale_days,
                      ((sec.get("hk") or {}).get("note") or "港股日线停更") if best_hk
                      else (sec.get("error") or "采集失败"),
                      float(conf.get("degraded_factor") or 0.5) * 100))
        status = "degraded"
    return _comp("sector", _clamp(s), weight, detail,
                 "sa_hk_kline 自算板块指数" if best_hk else "sa_sector_snapshots",
                 as_of=best_as_of, status=status)


# ---------------------------------------------------------------------------
# ④ 前景 / 基本面
# ---------------------------------------------------------------------------

def score_fundamental(code, ctx, conf):
    """基本面分。**亏损票直接 0 分**（复盘里四类买点全亏在深跌/亏损标的上）。

    字段缺失按「可用项归一」，并在 detail 里写明缺了几项 —— 不把缺字段当满足条件。
    """
    weight = float(conf["weights"].get("fundamental") or 0)
    c = (ctx.get("codes") or {}).get(code) or {}
    f = c.get("fund") or {}
    if not f:
        return _comp("fundamental", None, weight, "没有基本面数据", "自选基本面表",
                     status="missing")

    profit_ok = f.get("profit_ok")
    if profit_ok is False:
        return _comp("fundamental", 0.0, weight,
                     "TTM 亏损（%s）—— 亏损票不给基本面分" % (f.get("profit") or "亏损"),
                     "自选基本面表", as_of=f.get("report_date"))

    items = []      # (得分, 权重, 说明)
    missing = 0

    if profit_ok is True:
        items.append((60.0, 2.0, "TTM 盈利"))
    else:
        missing += 1

    np_yoy = _num(f.get("np_yoy"))
    if np_yoy is None:
        missing += 1
    else:
        items.append((_clamp(50 + np_yoy * 0.5), 1.5,
                      "净利同比 %+.1f%%" % np_yoy))
    rev_yoy = _num(f.get("rev_yoy"))
    if rev_yoy is None:
        missing += 1
    else:
        items.append((_clamp(50 + rev_yoy * 0.3), 1.0,
                      "营收同比 %+.1f%%" % rev_yoy))

    pe = _num(f.get("pe"))
    if pe is None:
        missing += 1
    elif pe <= 0:
        items.append((20.0, 1.0, "PE %s（亏损或无效）" % pe))
    elif pe <= 20:
        items.append((85.0, 1.0, "PE %.1f（低）" % pe))
    elif pe <= 40:
        items.append((55.0, 1.0, "PE %.1f（合理）" % pe))
    else:
        items.append((25.0, 1.0, "PE %.1f（偏高）" % pe))

    pb = _num(f.get("pb"))
    if pb is None:
        missing += 1
    elif pb < 1:
        items.append((80.0, 1.0, "PB %.2f（破净）" % pb))
    elif pb <= 3:
        items.append((55.0, 0.8, "PB %.2f" % pb))
    else:
        items.append((30.0, 0.8, "PB %.2f（偏高）" % pb))

    dy = _num(f.get("div_yield"))
    if dy is None:
        missing += 1
    elif dy >= 3:
        items.append((80.0, 0.8, "股息率 %.2f%%（高）" % dy))
    elif dy > 0:
        items.append((55.0, 0.8, "股息率 %.2f%%" % dy))

    if not items:
        return _comp("fundamental", None, weight,
                     "基本面字段全部缺失（缺 %d 项）" % missing, "自选基本面表",
                     status="missing")
    wsum = sum(w for _, w, _ in items)
    score = sum(s * w for s, w, _ in items) / wsum
    detail = "；".join(t for _, _, t in items)
    if missing:
        detail += "；缺 %d 项字段（按可用项归一，不把缺字段当满足）" % missing
    return _comp("fundamental", score, weight, detail, "自选基本面表",
                 as_of=f.get("report_date"))


# ---------------------------------------------------------------------------
# ⑤ 技术面
# ---------------------------------------------------------------------------

def score_technical(code, ctx, conf):
    """技术面分：均线多头排列 + 现价位置 + 量比。缺 MA → missing。"""
    weight = float(conf["weights"].get("technical") or 0)
    c = (ctx.get("codes") or {}).get(code) or {}
    ma = c.get("ma") or {}
    q = c.get("quote") or {}
    price = _num(q.get("price"))
    if not ma or price is None:
        return _comp("technical", None, weight, "没有均线/价格数据", "日K均线",
                     status="missing")

    items = []
    ma5, ma10, ma20, ma60 = (_num(ma.get("ma5")), _num(ma.get("ma10")),
                              _num(ma.get("ma20")), _num(ma.get("ma60")))
    if None not in (ma5, ma10, ma20):
        if ma5 > ma10 > ma20:
            items.append((80.0, 2.0, "多头排列（MA5>MA10>MA20）"))
        elif ma5 < ma10 < ma20:
            items.append((20.0, 2.0, "空头排列（MA5<MA10<MA20）"))
        else:
            items.append((50.0, 2.0, "均线纠缠"))
    if ma20 is not None:
        items.append((70.0 if price > ma20 else 30.0, 1.5,
                      "现价 %.2f %s MA20 %.2f" % (price, "站上" if price > ma20 else "跌破", ma20)))
    if ma60 is not None:
        items.append((65.0 if price > ma60 else 35.0, 1.0,
                      "现价 %s MA60 %.2f" % ("站上" if price > ma60 else "跌破", ma60)))
    # ⚠️ quote 里的 volume 是**原始成交量**（数字），不是量比。
    # 之前写成 (q.get("volume") or {}).get("ratio") —— 对数字调用 .get 直接
    # AttributeError，于是**每只票**的技术面都变成「打分异常 -> missing」，
    # 整池被误判成「技术面系统性缺失」（101 真机 2026-12-15 实测发现）。
    # 现在：只有真的是 dict 才取 ratio；没有量比就**不参与这一项**
    # （绝不拿原始成交量冒充量比 —— 量级差百万倍，那是另一个口径）。
    vol = q.get("volume")
    ratio = _num(vol.get("ratio")) if isinstance(vol, dict) else None
    if ratio is not None:
        items.append((60.0 if ratio >= 1 else 40.0, 0.8, "量比 %.2f" % ratio))

    if not items:
        return _comp("technical", None, weight, "均线数据不足", "日K均线", status="missing")
    wsum = sum(w for _, w, _ in items)
    score = sum(s * w for s, w, _ in items) / wsum
    return _comp("technical", score, weight, "；".join(t for _, _, t in items), "日K均线",
                 as_of=(q.get("updated_at") or "")[:10] or None)


# ---------------------------------------------------------------------------
# 合成
# ---------------------------------------------------------------------------

SCORERS = {
    "evidence": score_evidence,
    "policy": score_policy,
    "sector": score_sector,
    "fundamental": score_fundamental,
    "technical": score_technical,
}


def combine(components: list, conf: dict, exclude=None) -> dict:
    """加权合成。**缺失项不占权重**（分母只算有分的项），但要记缺失比例。

    `exclude` = 系统性缺失的维度（**所有**票都缺的那种：数据源挂了/过期了）。
    这类缺失不是个股问题，把它从分母里剔掉（否则整池一起被压死），
    但会在 build_result 里给整体置信度打折并显式写进 data_health。

    缺失多 → 置信度低。低置信度的「买」建议会被 decide 降档。
    """
    exclude = set(exclude or ())
    pool = [c for c in components if c.get("key") not in exclude]
    usable = [c for c in pool if c.get("score") is not None]
    total_w = sum(float(c.get("weight") or 0) for c in usable)
    if not usable or total_w <= 0:
        return {"total": 0.0, "confidence": 0.0, "n_missing": len(pool),
                "n_scored": 0, "missing_keys": [c.get("key") for c in pool],
                "missing_weight": round(sum(float(c.get("weight") or 0)
                                            for c in pool), 2),
                "scored_weight": 0.0,
                "base_weight": round(sum(float(c.get("weight") or 0)
                                         for c in pool) or 1.0, 2)}
    total = sum(float(c["score"]) * float(c.get("weight") or 0) for c in usable) / total_w
    base_w = sum(float(c.get("weight") or 0) for c in pool) or 1.0
    missing = [c for c in pool if c.get("score") is None]
    # 置信度 = 有分权重占比 × (1 - 降级项折扣)，降级项最多打五折
    degraded = [c for c in usable if c.get("status") == "degraded"]
    ratio = total_w / base_w
    penalty = 1.0 - 0.5 * (sum(float(c.get("weight") or 0) for c in degraded) / total_w)
    conf_ratio = _clamp(ratio * penalty, 0.0, 1.0)
    return {"total": round(total, 1), "confidence": round(conf_ratio, 2),
            "n_missing": len(missing), "n_scored": len(usable),
            "missing_keys": [c.get("key") for c in missing],
            "missing_weight": round(sum(float(c.get("weight") or 0)
                                        for c in missing), 2),
            "scored_weight": round(total_w, 2), "base_weight": round(base_w, 2)}


# ---------------------------------------------------------------------------
# 闸门（复用 risk_rules 的 R1/R2 口径，不自创规则）
# ---------------------------------------------------------------------------

def gate_candidate(code, name, ctx, conf, risk_conf=None) -> list:
    """选股建议也要过实盘风控闸门。

    复用 `risk_rules.gate_add`（R2 浮亏禁加仓 / R1 单票上限），
    **why 文案用 risk_rules 的原文**，不在这里另写一套说法。

    另外两条不是 R 规则，单列：
      · 市场温度 band=cold → 全局不新增仓位（择时，不是风控规则）；
      · 该票所属主题已超限 → 提示（与 R1 主题上限同源）。
    """
    hits: list = []
    hold = (ctx.get("holdings") or {}).get(code) or {}
    pnl_pct = _num(hold.get("pnl_pct"))
    weight_pct = _num(hold.get("weight_pct"))

    try:
        import risk_rules as RR
        g = RR.gate_add(code, name, pnl_pct, weight_pct, risk_conf)
        if not g.get("allowed"):
            hits.append({"rule": g.get("rule") or "R1/R2", "why": g.get("why") or "",
                         "kind": "risk_rule", "block": True})
    except Exception as exc:                    # noqa: BLE001
        hits.append({"rule": "gate_error", "kind": "risk_rule", "block": True,
                     "why": "风控闸门不可用（%s），按最保守处理：不建议买入"
                            % (type(exc).__name__)})

    themes = ctx.get("themes") or {}
    th = hold.get("theme") or ""
    if th and th in themes and themes[th].get("over"):
        hits.append({"rule": "R1-theme", "kind": "risk_rule", "block": True,
                     "why": "主题「%s」已占持仓市值 %.1f%%（上限 %.1f%%）—— 同赛道不再加码"
                            % (th, float(themes[th].get("pct") or 0),
                               float(themes[th].get("limit") or 0))})

    # 市场温度（择时，不是风控规则）：**hot 才拦**。
    # 口径见 market_temperature.BANDS —— 温度是 PE 十年分位：
    #   hot(>=50) = 偏贵 -> advice「不可提高仓位」；cold(<30) = 偏便宜 -> advice「可逐步买入」。
    # 2026-12-15 实测写反过一次（把 cold 当成该拦），这里按 advice 原文走。
    band = ((ctx.get("market") or {}).get("band") or {})
    mkt = ctx.get("market") or {}
    if str(band.get("key")) == "hot":
        hits.append({"rule": "市场温度", "kind": "regime", "block": True,
                     "why": "市场温度 %.1f（%s，%s）—— 高位不追，**不可提高仓位**"
                            % (_num(mkt.get("temp"), 0) or 0,
                               band.get("label") or "高温",
                               band.get("advice") or "不可提高仓位")})
    elif str(band.get("key")) == "cold":
        hits.append({"rule": "市场温度", "kind": "regime", "block": False,
                     "why": "市场温度 %.1f（%s，%s）—— 估值偏低，分批建仓可以更主动些"
                            % (_num(mkt.get("temp"), 0) or 0,
                               band.get("label") or "低温",
                               band.get("advice") or "可提高仓位")})
    return hits


# ---------------------------------------------------------------------------
# 结论
# ---------------------------------------------------------------------------

def decide(score: float, confidence: float, gates: list, held: bool, conf: dict,
           missing_weight: float | None = None, missing_keys=None) -> dict:
    """分数 + 闸门 → 结论。三档：可考虑买入 / 观望 / 不建议买。"""
    buy_at = float(conf.get("buy_score") or 65)
    watch_at = float(conf.get("watch_score") or 45)
    blockers = [g for g in gates if g.get("block")]
    reasons = [g.get("why") for g in gates if g.get("why")]

    if blockers:
        action = "avoid"
    elif score >= buy_at:
        action = "buy"
    elif score >= watch_at:
        action = "watch"
    else:
        action = "avoid"

    # 置信度不足的「买」降档成「观望」：分项缺太多时不该给买入建议。
    min_conf = float(conf.get("min_confidence") or 0.4)
    if action == "buy" and confidence < min_conf:
        action = "watch"
        reasons.append("分项缺失较多（置信度 %.0f%% < %d%%），先补数据再决定"
                       % (confidence * 100, int(min_conf * 100)))

    # 🔴 缺分项闸门（2026-12-28）：缺失的分项**不参与归一**（分母只算有分的项），
    # 缺项的票因此被小分母放大 ——「少一个分项」不能变成「更容易过买入线」。
    # 缺失权重合计 ≥ buy_max_missing_weight（默认 20 = 缺一整个分项）时不给「买」。
    max_missing = _num(conf.get("buy_max_missing_weight"), 20.0)
    if (action == "buy" and max_missing and missing_weight is not None
            and float(missing_weight) >= float(max_missing)):
        action = "watch"
        names = "、".join(COMP_LABELS.get(str(k), str(k)) for k in (missing_keys or [])) or "部分分项"
        reasons.append("缺「%s」分项（缺失权重 %.0f ≥ 门槛 %.0f）—— 缺失分项不参与归一，"
                       "缺项的票会被小分母放大，先补数据再决定"
                       % (names, float(missing_weight), float(max_missing)))

    if action == "buy":
        text = "可考虑加仓（已持有）" if held else "可考虑新建仓"
    elif action == "watch":
        text = "观望，等信号更明确"
    else:
        text = "不建议买"

    if action == "avoid" and not blockers:
        reasons.append("总分 %.1f < 观望线 %.1f" % (score, watch_at))
    return {"action": action, "action_text": text, "reasons": reasons,
            "n_blockers": len(blockers)}


# ---------------------------------------------------------------------------
# 实盘成交胜负（真实胜率来源之一）
# ---------------------------------------------------------------------------

def compute_trade_wins(trades: list, conf=None) -> dict:
    """按票统计**实盘卖出**的胜负。

    口径与 `sandbox_runner._trade_stats` 对齐（别自创一套）：
      · 只从**卖出**那一笔算盈亏（买入本身没有盈亏）；
      · 成本价用**最近一笔买入价**（移动平均近似，不是严格 FIFO）；
      · 卖出时找不到对应买入 -> 该笔跳过（不进分母）。

    返回 {code: {"n": 卖出笔数, "wins": 盈利笔数}}。
    样本量由调用方按 `min_trades_for_rate` 判定 —— 不到 30 笔不给胜率数字。
    """
    conf = conf_of(conf)
    fee_bps = float(conf.get("trade_fee_bps") or 10.0)
    min_fee = float(conf.get("trade_min_fee") or 5.0)
    out: dict = {}
    last_buy: dict = {}
    for t in sorted(trades or [], key=lambda x: (str(x.get("code") or ""),
                                                str(x.get("trade_date") or ""))):
        code = str(t.get("code") or "")
        if not code:
            continue
        side = str(t.get("side") or "").lower()
        px = _num(t.get("price"))
        shares = _num(t.get("shares"), 0) or 0
        if px is None or shares <= 0:
            continue
        if side in ("buy", "b", "买入"):
            last_buy[code] = px
            continue
        if side not in ("sell", "s", "卖出"):
            continue
        buy_px = last_buy.get(code)
        if not buy_px:
            continue                      # 找不到对应买入 -> 跳过，不进分母
        fee = max(min_fee, px * shares * fee_bps / 10000.0)
        pnl = (px - buy_px) * shares - fee
        rec = out.setdefault(code, {"n": 0, "wins": 0})
        rec["n"] += 1
        if pnl > 0:
            rec["wins"] += 1
    return out


# ---------------------------------------------------------------------------
# 历史选股（point-in-time）—— 回测的输入
# ---------------------------------------------------------------------------

def _market_of(code: str) -> str:
    """市场归属。5 位 = 港股，6 位 = A 股（含 ETF）。

    与 app._market_of 的口径一致（代码长度判定）。
    """
    c = str(code or "")
    return "hk" if len(c) == 5 else "a"


def _z(v: float, arr: list) -> float:
    """横截面 z 分（总体标准差；全等时返回 0）。"""
    if not arr:
        return 0.0
    n = len(arr)
    mean = sum(arr) / n
    var = sum((x - mean) ** 2 for x in arr) / n
    sd = var ** 0.5
    if sd <= 1e-12:
        return 0.0
    return (v - mean) / sd


def build_historical_picks(prices: dict, valuations: dict, conf=None) -> list:
    """按月截面，用**当时可得**的量价 + 估值挑票（不许用未来数据）。

    为什么要有这个函数：`backtest_score` 只负责「买了之后赚没赚」，
    但「买哪只」这一步也必须是可复现的规则，否则胜率衡量的是运气。

    规则（简单、可解释、只用当时可得的数据）：
      · 动量：近 `momentum_days`（默认 60）个交易日涨幅
      · 估值：截面内 PE 分位（越低越好；PE 缺失 = 该票不参与估值子分）
      · 得分 = 动量 z + 低 PE z，各 0.5 权重

    参数
        prices:     {code: {"YYYY-MM-DD": close}}
        valuations: {code: {"YYYY-MM-DD": pe_ttm}}
    返回
        [{"date": 截面日, "code": code}, ...]（按时间序）
    """
    conf = conf_of(conf)
    top_n = int(conf.get("backtest_top_n") or 5)
    mom_days = int(conf.get("momentum_days") or 60)
    start = str(conf.get("backtest_start") or "")

    all_days = set()
    for ser in (prices or {}).values():
        all_days.update(ser.keys())
    days = sorted(all_days)
    if not days:
        return []

    # 每个自然月的最后一个交易日 = 截面日
    month_last: dict = {}
    for d in days:
        month_last[d[:7]] = d
    cut_dates = sorted(month_last.values())
    if start:
        cut_dates = [d for d in cut_dates if d >= start]
    if not cut_dates:
        return []
    idx = {d: i for i, d in enumerate(days)}

    picks: list = []
    for d in cut_dates:
        i = idx[d]
        if i < mom_days:
            continue
        mom = {}
        for code, ser in (prices or {}).items():
            c0 = _num(ser.get(d))
            c1 = _num(ser.get(days[i - mom_days]))
            if c0 and c1 and c0 > 0:
                mom[code] = c0 / c1 - 1.0
        if len(mom) < 10:
            continue
        pe_map = {}
        pe_list = []
        for code in mom:
            vser = (valuations or {}).get(code) or {}
            pe = None
            for vd in sorted((k for k in vser if k <= d), reverse=True)[:1]:
                pe = _num(vser.get(vd))
            if pe is not None and pe > 0:
                pe_map[code] = pe
                pe_list.append(pe)
        mom_list = list(mom.values())
        scored = []
        for code, m in mom.items():
            z_mom = _z(m, mom_list)
            if code in pe_map:
                s = 0.5 * z_mom + 0.5 * (-_z(pe_map[code], pe_list))
            else:
                s = z_mom
            scored.append((s, code))
        scored.sort(reverse=True)
        for _, code in scored[:top_n]:
            # has_valuation 要记下来：**港股没有历史估值**（库里 sa_stock_valuation
            # 只有 A 股），港股只能按纯动量参与 —— 两个口径混在一起算一个胜率是错的。
            picks.append({"date": d, "code": code,
                          "has_valuation": bool(code in pe_map),
                          "market": _market_of(code)})
    return picks


# ---------------------------------------------------------------------------
# 组装结果
# ---------------------------------------------------------------------------

def _market_rule_summary(ctx: dict, conf: dict) -> dict:
    """各市场「这条选股规则」的实测表现（页面/接口直接展示）。

    数据只来自真实回测的 by_market —— **没有数字就是没有证据**（pending），
    不拿别处的胜率来凑。
    """
    conf = conf_of(conf)
    bt = ctx.get("backtest") or {}
    bm = bt.get("by_market") or {}
    thr = float(conf.get("market_rule_min_win_rate") or 50)
    gate_on = bool(conf.get("market_rule_gate", True))
    out = {"min_win_rate": thr, "gate": gate_on, "markets": {}}
    for mk in ("a", "hk"):
        st = bm.get(mk) or {}
        wr = _num(st.get("win_rate"))
        label = st.get("label") or ("A股" if mk == "a" else "港股")
        n = int(_num(st.get("n_trades"), 0) or 0)
        row = {"label": label, "n_trades": n, "win_rate": wr,
               "rule": st.get("rule") or "",
               "avg_net_pct": _num(st.get("avg_net_pct")),
               "status": (st.get("status") or ("ok" if wr is not None else "pending")),
               "gated": bool(gate_on and wr is not None and wr < thr)}
        if wr is None:
            row["note"] = (("样本不足（%d 笔），不足以谈胜率" % n) if n
                           else "还没有该市场的回测样本")
        out["markets"][mk] = row
    return out


def _market_rule_gate(code: str, ctx: dict, conf: dict) -> dict:
    """市场规则闸门：这条规则在这个市场**实测**是负期望，就不给「买」。

    为什么要有：港股没有历史估值（库里 sa_stock_valuation 只有 A 股），
    只能纯动量选股；2026-12-15 真机实测港股 55 笔胜率 34.55%、均笔 -2.88%
    —— 比抛硬币还差。这种规则给出的「可买」建议是要害人的，直接降档成「观望」。

    **没有证据不拦**：样本不足/没回测 -> 不拦（没有证据 ≠ 负证据），
    只在 market_rule 摘要里写明「该市场规则待验证」。
    """
    conf = conf_of(conf)
    if not conf.get("market_rule_gate", True):
        return {}
    bt = ctx.get("backtest") or {}
    bm = bt.get("by_market") or {}
    mk = _market_of(code)
    st = bm.get(mk) or {}
    wr = _num(st.get("win_rate"))
    if wr is None:
        return {}
    thr = float(conf.get("market_rule_min_win_rate") or 50)
    label = st.get("label") or ("A股" if mk == "a" else "港股")
    n = int(_num(st.get("n_trades"), 0) or 0)
    why = ("%s这条选股规则实测胜率 %.1f%%（%d 笔，%s）"
           % (label, wr, n, st.get("rule") or ""))
    if wr < thr:
        return {"block": True,
                "why": why + "，低于门槛 %.0f%% —— 该市场这条规则实测是负期望，不给「买」建议" % thr}
    return {}


def build_result(ctx: dict, conf: dict | None = None) -> dict:
    """把 ctx（数据上下文）变成最终返回结构。

    ctx 契约见文件末尾 `collect()` 的说明。
    """
    conf = conf_of(conf)
    codes = ctx.get("codes") or {}
    universe = list(ctx.get("universe") or [])
    risk_conf = ctx.get("risk_conf")

    # ---- 第一遍：算分项 ----
    per: dict = {}
    for code in universe:
        comps = []
        for key, fn in SCORERS.items():
            try:
                comps.append(fn(code, ctx, conf))
            except Exception as exc:            # noqa: BLE001
                comps.append(_comp(key, None, float(conf["weights"].get(key) or 0),
                                   "打分异常：%s" % type(exc).__name__, "", status="missing"))
        per[code] = comps

    # ---- 系统性缺失：**所有**票都缺的分项 = 数据源挂了/过期，不是个股问题 ----
    # 这一步很关键：板块快照停更 4 天时，如果每只票都按「缺这一项」扣置信度，
    # 整池会被一起压死，谁都拿不到「买」的建议 —— 那是数据事故，不是选股结论。
    # 所以：系统性缺失的分项从分母里剔掉，但整体置信度打折，并在 data_health 里写明。
    coverage: dict = {}
    for key, w in (conf["weights"] or {}).items():
        if not w:
            continue
        coverage[key] = sum(1 for code in universe
                             if any(x.get("key") == key and x.get("score") is not None
                                    for x in per.get(code) or []))
    systemic = ([k for k, n in coverage.items() if n == 0] if universe else [])
    if systemic:
        health = dict(ctx.get("health") or {})
        health["systemic_missing"] = systemic
        health["systemic_note"] = ("这些分项本轮对**所有**票都不可用（数据源挂了或过期）："
                                   + "、".join(COMP_LABELS.get(k, k) for k in systemic)
                                   + "；已从置信度分母中剔除，但整体置信度按比例打折")
    else:
        health = dict(ctx.get("health") or {})
        health["systemic_missing"] = []
    sp = float(conf.get("systemic_penalty") or 1.0) if systemic else 1.0

    items = []
    for code in universe:
        c = codes.get(code) or {}
        comps = per.get(code) or []
        comb = combine(comps, conf, exclude=systemic)
        comb["confidence"] = round(_clamp((comb["confidence"] or 0) * sp, 0.0, 1.0), 2)
        name = c.get("name") or ""
        gates = gate_candidate(code, name, ctx, conf, risk_conf)
        held = bool((ctx.get("holdings") or {}).get(code))
        dec = decide(comb["total"], comb["confidence"], gates, held, conf,
                     missing_weight=comb.get("missing_weight"),
                     missing_keys=comb.get("missing_keys"))
        # 市场规则闸门：该市场这条规则实测是负期望 -> 不给「买」（降成观望）
        mg = _market_rule_gate(code, ctx, conf)
        if mg.get("block") and dec["action"] == "buy":
            dec["action"] = "watch"
            dec["action_text"] = "观望（该市场规则实测胜率不足）"
            dec["reasons"].append(mg["why"])
        items.append({
            "code": code, "name": name,
            "total": comb["total"], "confidence": comb["confidence"],
            "missing_weight": comb.get("missing_weight"),
            "missing_keys": comb.get("missing_keys") or [],
            "components": {k: v for k, v in ((x["key"], x) for x in comps)},
            "component_list": comps,
            "action": dec["action"], "action_text": dec["action_text"],
            "reasons": dec["reasons"], "gates": gates,
            "held": held,
            "weight_pct": _num(((ctx.get("holdings") or {}).get(code) or {}).get("weight_pct")),
            "pnl_pct": _num(((ctx.get("holdings") or {}).get(code) or {}).get("pnl_pct")),
            "price": _num((c.get("quote") or {}).get("price")),
            "change_pct": _num((c.get("quote") or {}).get("change_pct")),
            "evidence": (c.get("policy") or {}).get("hits") or [],
            "data_as_of": {
                "price": ((c.get("quote") or {}).get("updated_at") or "")[:10],
                "factor": (c.get("factor") or {}).get("as_of") or "",
                "sector": (ctx.get("sector") or {}).get("as_of") or "",
                "fundamental": (c.get("fund") or {}).get("report_date") or "",
            },
        })

    items.sort(key=lambda x: -x["total"])
    top_n = int(conf.get("top_n") or 10)
    top = items[:top_n]
    buys = [x for x in top if x["action"] == "buy"]

    return {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "as_of": ctx.get("as_of") or "",
        "universe": {"n": len(universe),
                     "n_candidates": int(_num((ctx.get("universe_meta") or {}).get("n_candidates"), 0) or 0),
                     "codes": universe[:200]},
        "weights": conf["weights"],
        "thresholds": {"buy_score": conf["buy_score"], "watch_score": conf["watch_score"],
                       "min_trades_for_rate": conf["min_trades_for_rate"]},
        "market": ctx.get("market") or {},
        "market_rule": _market_rule_summary(ctx, conf),
        "data_health": health,
        "components": top[0]["component_list"] if top else [],
        "candidates": top,
        "n_buy": len(buys),
        "n_watch": sum(1 for x in top if x["action"] == "watch"),
        "n_avoid": sum(1 for x in top if x["action"] == "avoid"),
        "win_rate": ctx.get("win_rate") or win_rate_note(None),
        "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------------------
# 回测（纯计算）——「高胜率」必须在这里挣出来
# ---------------------------------------------------------------------------

def backtest_score(picks, prices, conf=None, benchmark_prices=None, markets=None) -> dict:
    """把「这套打分规则选出来的票」在历史上跑一遍，算真实胜率。

    参数
        picks: [{"date": "2026-01-30", "code": "000158"}, ...]（按时间序）
        prices: {code: {"2026-01-30": 12.3, ...}}  日收盘价
        benchmark_prices: 同结构，基准（如沪深300），算超额收益用

    口径（写进输出，别只给一个胜率数字）：
        · 每笔 = 一次选股；买入价 = 选股日收盘；卖出价 = 持有 N 个交易日后的收盘
        · 成本 = 双边 cost_bps（默认 30bps = 0.3%）
        · 胜率 = 盈利笔数 / 总笔数（按**卖出笔数**算，与 `sandbox_runner._trade_stats` 同口径）
        · 样本 < min_trades_for_rate → 不给胜率数字，只说样本不足
    """
    conf = conf_of(conf)
    hold = int(conf.get("hold_days") or 10)
    cost = float(conf.get("cost_bps") or 0) / 10000.0
    min_n = int(conf.get("min_trades_for_rate") or 30)

    trades = []
    for p in picks or []:
        code = str(p.get("code") or "")
        d0 = str(p.get("date") or "")[:10]
        series = (prices or {}).get(code) or {}
        if not code or not d0 or not series:
            continue
        dates = sorted(d for d in series if d >= d0)
        if len(dates) <= hold:
            continue
        buy = _num(series[dates[0]])
        sell = _num(series[dates[hold]])
        if buy is None or sell is None or buy <= 0:
            continue
        gross = sell / buy - 1.0
        net = gross - 2 * cost
        trades.append({"code": code, "date": d0, "sell_date": dates[hold],
                       "buy": buy, "sell": sell,
                       "gross_pct": round(gross * 100, 3), "net_pct": round(net * 100, 3),
                       "win": net > 0,
                       "market": (markets or {}).get(code) or p.get("market")
                                 or _market_of(code),
                       # 这次选股**有没有用上估值子分**：港股没有历史估值，
                       # 只能纯动量 —— 与 A 股口径不同，必须分开报胜率。
                       "has_valuation": bool(p.get("has_valuation"))})

    n = len(trades)
    wins = sum(1 for t in trades if t["win"])
    avg_net = (sum(t["net_pct"] for t in trades) / n) if n else 0.0
    avg_win = (sum(t["net_pct"] for t in trades if t["win"]) / wins) if wins else 0.0
    losses = n - wins
    avg_loss = (sum(t["net_pct"] for t in trades if not t["win"]) / losses) if losses else 0.0

    # 等权组合净值曲线：同一选股日的所有票按平均收益累乘
    curve = []
    equity = 100.0
    by_date: dict = {}
    for t in trades:
        by_date.setdefault(t["date"], []).append(t["net_pct"])
    for d in sorted(by_date):
        avg = sum(by_date[d]) / len(by_date[d]) / 100.0
        equity *= (1 + avg)
        curve.append({"date": d, "equity": round(equity, 4),
                      "n": len(by_date[d]), "avg_pct": round(avg * 100, 3)})
    peak = -1e18
    max_dd = 0.0
    for pt in curve:
        peak = max(peak, pt["equity"])
        if peak > 0:
            max_dd = min(max_dd, pt["equity"] / peak - 1.0)

    # 基准 = **池内等权平均**（同一批截面日、同一持有期、同样扣成本）。
    # 为什么不用指数：库里没有沪深300日线（实测 sa_market_kline 里 000300/399300 都是 0 行），
    # 拿某只票当基准是误导；池内等权至少是**同口径**的对照组。
    # **分市场各算一份**：A 股池与港股池成分不同、交易日历也不同，
    # 混在一起算等于拿两把尺子量同一张表。整体基准按当日各市场的选股数加权合成，
    # 与策略曲线（每期等权所有选中的票）保持同一口径。
    pool_by_market: dict = {}
    for code in (prices or {}):
        pool_by_market.setdefault(_market_of(code), []).append(code)
    bench_daily: dict = {}          # mk -> {date: 等权收益}
    bench_market_total: dict = {}   # mk -> 该市场基准净值涨幅
    for mk, clist in pool_by_market.items():
        groups: dict = {}
        for d in sorted(by_date):
            rets = []
            for code in clist:
                ser = (prices or {}).get(code) or {}
                ds = sorted(x for x in ser if x >= d)
                if len(ds) <= hold:
                    continue
                b = _num(ser[ds[0]])
                s2 = _num(ser[ds[hold]])
                if b and s2 and b > 0:
                    rets.append(s2 / b - 1.0 - 2 * cost)
            if rets:
                groups[d] = sum(rets) / len(rets)
        bench_daily[mk] = groups
        eq = 100.0
        for d in sorted(groups):
            eq *= (1 + groups[d])
        bench_market_total[mk] = round(eq / 100.0 * 100 - 100, 3)
    # by_date 里存的是**收益率浮点**，不是交易字典 —— 市场分布要另外统计
    mkt_by_date: dict = {}          # date -> {market: 只数}
    for t in trades:
        mk = t.get("market") or "a"
        row = mkt_by_date.setdefault(t["date"], {})
        row[mk] = row.get(mk, 0) + 1
    bench_groups: dict = {}
    for d in sorted(by_date):
        cnt = mkt_by_date.get(d) or {}
        tot = float(sum(cnt.values())) or 1.0
        acc = 0.0
        for mk, c in cnt.items():
            r = (bench_daily.get(mk) or {}).get(d)
            if r is None:
                continue
            acc += r * (c / tot)
        if acc:
            bench_groups[d] = acc
    bench_equity = 100.0
    for d in sorted(bench_groups):
        bench_equity *= (1 + bench_groups[d])
    bench_total = round(bench_equity / 100.0 * 100 - 100, 3)
    total_ret = round(equity / 100.0 * 100 - 100, 3)
    excess = round(total_ret - bench_total, 3)

    # ---- 分市场统计：A 股（动量+低PE）与港股（仅动量）口径不同，不能混成一个数 ----
    by_market: dict = {}
    for t in trades:
        by_market.setdefault(t.get("market") or "a", []).append(t)
    market_stats = {}
    mom_days = int(conf.get("momentum_days") or 60)
    for mk, ts in sorted(by_market.items()):
        nn = len(ts)
        ww = sum(1 for t in ts if t["win"])
        n_val = sum(1 for t in ts if t.get("has_valuation"))
        # 规则口径必须写清楚：A 股是「动量+低PE」，港股没有历史估值 -> 只能纯动量。
        # 两个口径混在一起算一个胜率是错的，所以**分市场报**。
        rule = ("动量 %d 日 + 截面低PE（%d/%d 笔实际用到估值）"
                % (mom_days, n_val, nn) if n_val else
                "仅动量 %d 日（无历史估值 —— 库里 sa_stock_valuation 只有 A 股）"
                % mom_days)
        st = {"label": "A股" if mk == "a" else "港股",
              "n_trades": nn, "n_wins": ww, "n_losses": nn - ww,
              "avg_net_pct": round(sum(t["net_pct"] for t in ts) / nn, 3) if nn else 0.0,
              "rule": rule,
              "win_rate": None, "status": "insufficient"}
        if nn >= min_n:
            st["win_rate"] = round(ww / float(nn) * 100, 2)
            st["status"] = "ok"
        else:
            st["note"] = ("样本不足（%d 笔 < %d 笔），**不足以谈胜率**"
                          % (nn, min_n))
        market_stats[mk] = st

    total_ret = round(equity / 100.0 * 100 - 100, 3)
    out = {
        "n_trades": n,
        "n_wins": wins,
        "n_losses": losses,
        "avg_net_pct": round(avg_net, 3),
        "avg_win_pct": round(avg_win, 3),
        "avg_loss_pct": round(avg_loss, 3),
        "total_return_pct": total_ret,
        "max_drawdown_pct": round(max_dd * 100, 3),
        "hold_days": hold,
        "cost_bps": float(conf.get("cost_bps") or 0),
        "win_rate_definition": "盈利卖出笔数 / 总卖出笔数（净收益含双边成本）",
        "avg_pick_return_pct": round(avg_net, 3),
        "benchmark": {"label": "池内等权平均（同一截面日 / 同一持有期 / 同样成本，**分市场各算一份**）",
                      "total_return_pct": bench_total,
                      "by_market": {mk: {"label": "A股" if mk == "a" else "港股",
                                         "total_return_pct": bench_market_total.get(mk),
                                         "n_codes": len(pool_by_market.get(mk) or [])}
                                    for mk in sorted(bench_market_total)}},
        "curve_note": ("曲线口径：每期等权 %d 只、持有 %d 个交易日、批次间不复投重叠。"
                       "这是**信号质量**指标，不是真实组合收益（未含冲击成本与容量限制）。"
                       % (int(conf.get("backtest_top_n") or 5), hold)),
        "sample_range": ("%s ~ %s" % (trades[0]["date"], trades[-1]["date"]))
                        if trades else "",
        "curve": curve[-120:],
        "by_market": market_stats,
        # 两个口径混在一起时，整体胜率只作参考，分市场数字才是结论
        "mixed_rule": bool(len({("v" if t.get("has_valuation") else "m")
                                for t in trades}) > 1),
    }
    if excess is not None:
        out["excess_pct"] = excess
    if n >= min_n:
        out["win_rate"] = round(wins / float(n) * 100, 2)
        out["status"] = "ok"
    else:
        out["win_rate"] = None
        out["status"] = "insufficient"
        out["note"] = ("样本不足（%d 笔 < %d 笔），**不足以谈胜率**；"
                       "样本量这么小时胜率纯属噪声" % (n, min_n))
    return out


def win_rate_note(bt: dict | None) -> dict:
    """把回测结果翻译成**可以直接印在页面上**的一句话。

    没有回测 → `待验证`；样本不足 → 只说样本不足；够样本 → 给数字 + 口径。
    """
    if not bt:
        return {"status": "pending", "note": "待验证（本机制尚未在本环境跑出真实回测样本）",
                "n_trades": 0, "win_rate": None}
    n = int(_num(bt.get("n_trades"), 0) or 0)
    if bt.get("status") == "ok" or bt.get("win_rate") is not None:
        bm = bt.get("by_market") or {}
        note = ("胜率 %.1f%%（%d 笔卖出样本；%s；持有 %d 个交易日；"
                "双边成本 %.0f bps；样本区间 %s）"
                % (float(bt["win_rate"]), n, bt.get("win_rate_definition") or "",
                   int(_num(bt.get("hold_days"), 0) or 0),
                   float(_num(bt.get("cost_bps"), 0) or 0),
                   bt.get("sample_range") or ""))
        if bm:
            parts = []
            for mk in sorted(bm):
                st = bm[mk] or {}
                if st.get("win_rate") is not None:
                    parts.append("%s %.1f%%（%d 笔，%s）"
                                 % (st.get("label") or mk, st["win_rate"],
                                    st.get("n_trades") or 0, st.get("rule") or ""))
                else:
                    parts.append("%s 样本不足（%d 笔）"
                                 % (st.get("label") or mk, st.get("n_trades") or 0))
            note += "｜分市场：" + "；".join(parts)
            if bt.get("mixed_rule"):
                note += ("（A 股与港股**选股规则不同** —— 港股没有历史估值，"
                         "只按动量选；整体数字只作参考，以分市场数字为准）")
        return {
            "status": "ok",
            "win_rate": _num(bt.get("win_rate")),
            "n_trades": n,
            "note": note,
            "by_market": bm,
            "mixed_rule": bool(bt.get("mixed_rule")),
            "total_return_pct": _num(bt.get("total_return_pct")),
            "max_drawdown_pct": _num(bt.get("max_drawdown_pct")),
            "excess_pct": _num(bt.get("excess_pct")),
        }
    return {"status": "insufficient", "n_trades": n, "win_rate": None,
            "note": bt.get("note") or ("样本不足（%d 笔），不足以谈胜率" % n)}


# ---------------------------------------------------------------------------
# 编排层（唯一碰 deps 的地方）
# ---------------------------------------------------------------------------
#
# deps 契约（app.py 提供；离线测试可用假实现）：
#   deps["watchlist"]()          -> [{"code","name","note"}]
#   deps["quotes"](codes)        -> {code: quote}
#   deps["fundamentals"](codes)  -> {code: fund_row}
#   deps["ma"](codes)            -> {code: {"ma5".."ma60"}}
#   deps["boards"](codes)        -> {code: {"boards":[...], "industry": str}}
#   deps["sector_health"]()      -> {"as_of","stale_days","healthy","error","consec_fail"}
#   deps["sector_scores"]()      -> {board_code: {"name","score",...}}
#   deps["factor"]()             -> {"as_of", "codes": {code: {...}}}
#   deps["market_temp"]()        -> {"temp","band":{"key","label"},"as_of"}
#   deps["news"](codes, days)    -> {code: [news_row]}
#   deps["candidates"](limit)    -> [{"code","name","score","evidence":[...]}]
#   deps["trade_wins"]()         -> {code: {"n": 卖出笔数, "wins": 盈利笔数}}
#   deps["holdings"]()           -> [{"code","name","pnl_pct","market_value_cny",...}]
#   deps["risk_conf"]()          -> risk_rules 配置（闸门用）
#   deps["backtest"]()           -> dict | None（回测结果，可空）

def collect(deps: dict, conf: dict | None = None) -> dict:
    """采集 → 组装 ctx。

    **任何一个数据源失败都不许让整轮失败**：该分项标 missing，
    其余分项照常出分（照 sector.py 的 degraded 纪律）。
    """
    conf = conf_of(conf)
    get = deps.get
    health: dict = {}
    codes: dict = {}

    def _safe(key, *args, default=None):
        """取依赖的返回值。**任何源抛错都不许让整轮崩** ——

        出错就记进 health.errors 并按「无数据」处理（照 sector.py 的降级纪律）。
        静默当「有数据但为空」是最坑的一种失败：用户会把旧数据/空数据当成今天的结论。
        """
        fn = deps.get(key)
        if not fn:
            return default
        try:
            return fn(*args)
        except Exception as exc:            # noqa: BLE001
            health.setdefault("errors", {})[key] = "%s: %s" % (type(exc).__name__,
                                                          str(exc)[:120])
            return default

    watch = _safe("watchlist", default=[]) or []
    universe = [str(w.get("code") or "") for w in watch if w.get("code")]

    quotes = _safe("quotes", universe, default={}) or {}
    funds = _safe("fundamentals", universe, default={}) or {}
    mas = _safe("ma", universe, default={}) or {}
    boards_raw = _safe("boards", universe, default={}) or {}
    sector_scores = _safe("sector_scores", default={}) or {}
    sec_health = _safe("sector_health", default={}) or {}
    factor = _safe("factor", default={}) or {}
    news_map = _safe("news", universe, int(conf.get("news_window_days") or 14),
                     default={}) or {}
    trade_wins = _safe("trade_wins", default={}) or {}
    holdings = _safe("holdings", default=[]) or []
    risk_conf = _safe("risk_conf", default=None)
    backtest = _safe("backtest", default=None)

    health["sector"] = sec_health
    health["factor"] = {"as_of": (factor or {}).get("as_of") or "",
                         "ok": bool((factor or {}).get("codes"))}
    health["news"] = {"n_codes": len(news_map or {})}

    # 候选池（政策/前景的原文证据来源）——只补已知的自选票，不引入新代码
    cand_map: dict = {}
    if get("candidates"):
        try:
            for it in (get("candidates")(200) or []):
                c = str(it.get("code") or "")
                if c and c in set(universe):
                    cand_map[c] = it
        except Exception as exc:                # noqa: BLE001
            health["candidates"] = {"ok": False, "error": type(exc).__name__}

    for w in watch:
        code = str(w.get("code") or "")
        if not code:
            continue
        pol = {"news": (news_map or {}).get(code) or [], "evidence": [], "hits": [],
               "rating": ""}
        cand = cand_map.get(code)
        if cand:
            pol["evidence"] = cand.get("evidence") or []
        codes[code] = {
            "name": w.get("name") or "",
            "quote": (quotes or {}).get(code) or {},
            "fund": (funds or {}).get(code) or {},
            "ma": (mas or {}).get(code) or {},
            "boards": ((boards_raw or {}).get(code) or {}).get("boards") or [],
            "factor": ((factor or {}).get("codes") or {}).get(code) or {},
            "policy": pol,
            "trade_win": (trade_wins or {}).get(code) or {},
        }

    # 政策分要的 hits（关键词命中/正面负面）在打分时算；这里补 evidence 的标题
    for code, c in codes.items():
        pol = c["policy"]
        hits = []
        kws = [str(k) for k in (conf.get("policy_keywords") or [])]
        for n in pol["news"]:
            title = str(n.get("title") or "")
            if any(k in title for k in kws):
                hits.append({"title": title, "source": n.get("source") or "",
                             "publish_time": n.get("publish_time") or "",
                             "url": n.get("url") or "", "kind": "policy_keyword"})
        for e in pol["evidence"]:
            title = str(e.get("title") or e.get("snippet") or "")
            hits.append({"title": title, "source": e.get("source") or e.get("media") or "",
                         "publish_time": e.get("publish_time") or e.get("first_seen") or "",
                         "url": e.get("url") or "", "kind": "evidence"})
        pol["hits"] = hits[:10]

    # 持仓 → 占比 / 主题敞口（闸门要用）
    hold_map = {}
    total_mv = 0.0
    for h in holdings or []:
        mv = _num(h.get("market_value_cny"), 0.0) or 0.0
        if mv > 0:
            total_mv += mv
    themes = {}
    try:
        import risk_rules as RR
        rc = risk_conf
        pa = RR.position_audit(holdings or [], total_mv or None, rc)
        th_ex = RR.theme_exposure(holdings or [], total_mv or None, rc)
        for x in pa.get("rows") or []:
            hold_map[x["code"]] = {
                "name": x.get("name") or "", "pnl_pct": x.get("pnl_pct"),
                "weight_pct": x.get("weight_pct"), "theme": x.get("theme") or "",
                "market_value_cny": x.get("mv_cny")}
        limit = float((rc or {}).get("max_theme_pct") or 30.0)
        for name, a in (th_ex or {}).items():
            themes[name] = {"pct": a.get("pct"), "codes": a.get("codes"),
                            "over": bool(a.get("over")), "limit": limit}
    except Exception as exc:                    # noqa: BLE001
        health["holdings"] = {"ok": False, "error": type(exc).__name__}

    market = get("market_temp")() if get("market_temp") else {}
    as_of = (market or {}).get("as_of") or (sec_health or {}).get("as_of") or _today()

    ctx = {
        "as_of": as_of,
        "codes": codes,
        "universe": universe,
        "universe_meta": {"n_candidates": len(cand_map)},
        "market": market,
        "sector": sec_health,
        "sector_scores": sector_scores,
        "holdings": hold_map,
        "themes": themes,
        "risk_conf": risk_conf,
        "health": health,
        "win_rate": win_rate_note(backtest),
        "backtest": backtest,
    }
    return ctx


def scan(deps: dict, conf: dict | None = None) -> dict:
    """完整一轮：采集 → 打分 → 结论。"""
    conf = conf_of(conf)
    if not conf.get("enabled", True):
        return {"ok": False, "disabled": True,
                "note": "stock_picker.enabled=false，选股机制已关闭",
                "disclaimer": DISCLAIMER}
    ctx = collect(deps, conf)
    out = build_result(ctx, conf)
    out["ok"] = True
    return out
