# -*- coding: utf-8 -*-

"""超跌判定（2026-12-27 用户当面改口径：「超跌不能只按我清仓价格，

还得看他的同行，以及他自身的估值」）。



## 为什么必须加这两个维度



原口径只有两个数：现价比清仓价低多少（vs_clear）、20 日回撤（dd20）。

这两个数**全是「跟自己的过去比」**，回答不了「现在到底便不便宜」：



- 同行一起跌 30%、它也跌 30% ⇒ dd20 看着很惨，但那是**板块 beta**，

  不是这只票被错杀；

- 它跌了 40%，但同行跌 50%、而它的估值仍是同行里最贵的 ⇒ 「跌得多」

  不等于「跌到位」。



用户原话：「**超跌不能只按我清仓价格，还得看他的同行，以及他自身的估值**」

⇒ 三个维度：



| 维度 | 口径 | 数据源 |

|---|---|---|

| D1 自身跌幅 | 现价 vs 清仓价、20/60 日回撤 | 清仓事件 + 日K |

| D2 同行相对 | 与同行比：相对超额跌幅 + 横截面分位 | 板块归属 + 日K |

| D3 自身估值 | PE/PB/PS 的**自身历史分位** + **同行横截面分位** | 估值表 |



## 三条纪律（这轮踩出来的）



1. 🔴 **缺数据 ≠ 中性分**。每个维度都带 `data_ok`；数据不足/过期时该维度

   判「不成立」并在 `why` 里写明**缺什么**，既不假装成立也不假装中性。

2. 🔴 **「跌得多」和「跌到位」是两件事**。D1 是必要条件，D2/D3 至少要

   成立一个才算「超跌」—— 同行一起跌的那种不算个股错杀。

3. 🔴 **时点口径必须一致**。历史序列一律按「截止 as_of 的最后一个交易日」

   算；序列停在三个月前 ⇒ 该维度标「数据过期」，不当成今天的结论。



本模块**不 import app**（app 一 import 就连库建表 + 起守护线程）；

DB 访问由调用方传入连接，纯逻辑可离线单测。

"""



from __future__ import annotations



from datetime import date



# ---------------- 默认参数（可在 config.yaml 的 reentry_watch 段覆盖） ----------------



DEFAULTS = {

    # 同行比较窗口（交易日）

    "window_days": 20,

    "long_window_days": 60,

    # 板块/行业最少成员数 —— 少于此不算有效同行集（样本太小没有统计意义）

    "min_peers": 5,

    # 比同行中位数多跌 5 个点 ⇒ 「比同行惨」

    "rel_ret_threshold": -5.0,

    # 在同行里跌幅排前 25% ⇒ 「比同行惨」

    "rank_threshold": 25.0,

    # 20 日回撤 ≤ -30% ⇒ 自身跌幅到位

    "dd_threshold": -30.0,

    # 现价比清仓价低 ≥15% ⇒ 自身跌幅到位

    "vs_clear_threshold": -15.0,

    # 估值分位 ≤30% ⇒ 便宜

    "val_pct_threshold": 30.0,

    # 自身估值历史至少这么多天才算分位（样本太少的分位是噪音）

    "min_val_history": 30,

    # 数据过期阈值（天）：价格序列停在这个天数之前 ⇒ 该维度标过期

    "max_stale_days": 7,

    # 周期顶部否决阈值（%）：TTM 净利处于自身历史这个分位以上 ⇒ 判定为周期顶部。

    # 周期股在景气顶部时 PE 最低（分母是刚涨上去的利润）⇒ 那不是错杀。

    "cycle_peak_profit_pct": 85.0,



}



# 维度权重（只用于给文案/排序一个可读的分数，成立与否看布尔规则）

WEIGHTS = {"self_drop": 40, "peer_relative": 35, "valuation": 25}



METRIC_LABEL = {"pe": "市盈率(TTM)", "pb": "市净率", "ps": "市销率"}





# ---------------- 小工具 ----------------



def _f(v, default=None):

    """转 float，失败返回 default（不猜、不吞错）。"""

    try:

        if v is None or v == "":

            return default

        return float(v)

    except (TypeError, ValueError):

        return default





def _median(values):

    vals = sorted(x for x in (_f(v) for v in (values or [])) if x is not None)

    if not vals:

        return None

    n = len(vals)

    mid = n // 2

    if n % 2:

        return vals[mid]

    return (vals[mid - 1] + vals[mid]) / 2.0





def conf_of(conf=None) -> dict:

    """合并默认参数与外部配置。"""

    c = dict(DEFAULTS)

    for k, v in (conf or {}).items():

        if k in DEFAULTS and v is not None:

            c[k] = v

    return c





# ---------------- 序列工具（纯计算，可离线单测） ----------------



def clean_series(series) -> list:

    """把 [(date, close)] 或 [close] 洗成 [float]（正数、去 None，按原序）。"""

    out = []

    for item in (series or []):

        v = item

        if isinstance(item, (list, tuple)):

            v = item[-1]

        f = _f(v)

        if f is not None and f > 0:

            out.append(f)

    return out





def series_pct_change(series, window) -> float | None:

    """窗口涨跌幅 %（序列按旧→新）。窗口不够长返回 None（不猜）。"""

    vals = clean_series(series)

    if len(vals) < 2:

        return None

    w = int(window or 0)

    if w <= 0:

        w = len(vals) - 1

    if len(vals) <= w:

        return None

    old, new = vals[-1 - w], vals[-1]

    if old <= 0:

        return None

    return round((new / old - 1.0) * 100.0, 2)





def series_drawdown(series, window) -> float | None:

    """**当前价相对窗口内最高价**的跌幅 %（负数）。



    🔴 2026-12-27 实测踩到的坑：这里原来算的是「窗口内出现过的最大回撤」，

    那描述的是**已经发生过的旧事** —— 00100 在 11-26 收 93.95（回撤 -47.6%），

    12-03 反弹到 133.2 之后，旧算法在窗口里仍然找得到 93.95 那个坑，

    于是「超跌」从 11-26 一直报到 12-10 —— **涨了 50% 还报超跌**。

    超跌要回答的是「**现在**离高点有多远」⇒ 取「现价 vs 窗口最高价」。

    """

    vals = clean_series(series)

    w = int(window or 0)

    if w > 0:

        vals = vals[-w:]

    if len(vals) < 2:

        return None

    peak = max(vals)

    if peak <= 0:

        return None

    return round((vals[-1] / peak - 1.0) * 100.0, 2)





def percentile_rank(value, values) -> float | None:

    """value 在 values 里的分位（0~100）。**0 = 最小/最便宜**。并列取中值。"""

    v = _f(value)

    pool = [x for x in (_f(x) for x in (values or [])) if x is not None]

    if v is None or len(pool) < 2:

        return None

    below = sum(1 for x in pool if x < v)

    equal = sum(1 for x in pool if x == v)

    return round((below + (equal - 1) / 2.0) / (len(pool) - 1) * 100.0, 1)





def pick_valuation_metric(multiples: dict) -> tuple:

    """挑「主估值指标」。



    亏损股的 PE 是负数 —— 拿它当估值毫无意义（**不是 0 分，是不适用**）。

    ⇒ 亏损股主指标走 PS（次选 PB），盈利股主指标走 PE（次选 PB）。



    返回 (metric_name, reason)。

    """

    m = {k: _f(v) for k, v in (multiples or {}).items()}

    pe = m.get("pe")

    ps = m.get("ps")

    pb = m.get("pb")

    if pe is not None and pe > 0:

        return "pe", "盈利股，主指标市盈率(TTM)"

    if pe is not None and pe <= 0:

        if ps is not None and ps > 0:

            return "ps", "亏损股（PE 为负不适用），主指标市销率"

        if pb is not None and pb > 0:

            return "pb", "亏损股（PE 为负不适用），主指标市净率"

        return "", "亏损股且市销率/市净率都取不到"

    if ps is not None and ps > 0:

        return "ps", "市盈率缺失，主指标市销率"

    if pb is not None and pb > 0:

        return "pb", "市盈率缺失，主指标市净率"

    return "", "没有可用估值指标"





# ---------------- D1 自身跌幅 ----------------



def evaluate_self_drop(price, clear_price, closes, conf=None) -> dict:

    """自身跌幅：现价 vs 清仓价 + 20/60 日回撤。



    这是超跌的**必要条件**：连自己的过去都没跌到，就谈不上超跌。

    """

    c = conf_of(conf)

    p = _f(price)

    cp = _f(clear_price)

    out = {"ok": False, "data_ok": False, "why": "", "detail": {}}

    d = out["detail"]

    if p is None or p <= 0:

        out["why"] = "现价取不到"

        return out

    d["price"] = p

    hits = []

    if cp is not None and cp > 0:

        d["clear_price"] = cp

        d["vs_clear_pct"] = round((p / cp - 1.0) * 100.0, 2)

        if d["vs_clear_pct"] <= float(c["vs_clear_threshold"]):

            hits.append("现价比你清仓价低 %.1f%%（门槛 %.0f%%）"

                        % (abs(d["vs_clear_pct"]), float(c["vs_clear_threshold"])))

    else:

        d["vs_clear_pct"] = None

    dd20 = series_drawdown(closes, int(c["window_days"]))

    dd60 = series_drawdown(closes, int(c["long_window_days"]))

    d["dd20"] = dd20

    d["dd60"] = dd60

    d["ret20"] = series_pct_change(closes, int(c["window_days"]))

    if dd20 is not None and dd20 <= float(c["dd_threshold"]):

        hits.append("%d 日回撤 %.1f%%（门槛 %.0f%%）"

                    % (int(c["window_days"]), dd20, float(c["dd_threshold"])))

    if not hits and dd20 is None and cp is None:

        out["why"] = "没有清仓价也没有价格序列，这一维度判不了"

        return out

    out["data_ok"] = True

    if hits:

        out["ok"] = True

        out["why"] = "；".join(hits)

    else:

        bits = []

        if d.get("vs_clear_pct") is not None:

            bits.append("现价比清仓价 %+.1f%%" % d["vs_clear_pct"])

        if dd20 is not None:

            bits.append("%d 日回撤 %.1f%%" % (int(c["window_days"]), dd20))

        out["why"] = "自身跌幅没到位（%s）" % ("；".join(bits) if bits else "数据不足")

    return out





# ---------------- D2 同行相对 ----------------



def evaluate_peer_relative(own_return, peer_returns, conf=None) -> dict:

    """同行相对超跌：自己的窗口涨跌幅 vs 同行。



    三个口径一起看：

      · `rel`  = 自己 - 同行中位数（**比同行多跌几个点**）

      · `rank` = 自己在同行里的分位（0 = 跌得最狠）

      · `board_down` = 同行整体是不是也在跌（板块 beta vs 个股错杀）

    """

    c = conf_of(conf)

    out = {"ok": False, "data_ok": False, "why": "", "detail": {}}

    d = out["detail"]

    vals = [x for x in (_f(v) for v in (peer_returns or [])) if x is not None]

    own = _f(own_return)

    need = int(c["min_peers"])

    d["own_return"] = own

    d["peer_count"] = len(vals)

    if own is None:

        out["why"] = "自身窗口涨跌幅取不到"

        return out

    if len(vals) < need:

        out["why"] = "同行样本只有 %d 只（门槛 %d），判不了" % (len(vals), need)

        return out

    med = _median(vals)

    d["peer_median_return"] = round(med, 2) if med is not None else None

    rel = round(own - med, 2) if med is not None else None

    d["rel_return"] = rel

    rank = percentile_rank(own, vals)

    d["rank_pct"] = rank

    d["board_down"] = (med is not None and med < 0)

    d["peer_returns"] = sorted(vals)

    out["data_ok"] = True

    hits = []

    if rel is not None and rel <= float(c["rel_ret_threshold"]):

        hits.append("比同行中位数多跌 %.1f 个点（门槛 %.0f）"

                    % (abs(rel), abs(float(c["rel_ret_threshold"]))))

    if rank is not None and rank <= float(c["rank_threshold"]):

        hits.append("在 %d 只同行里跌幅排前 %.0f%%（门槛 %.0f%%）"

                    % (len(vals), rank, float(c["rank_threshold"])))

    if hits:

        out["ok"] = True

        out["why"] = "；".join(hits)

        if d["board_down"]:

            out["why"] += "（同行整体也在跌 %.1f%%，更像板块一起杀，不是单只错杀）" % med

    else:

        out["why"] = ("不比同行惨（自身 %.1f%% vs 同行中位 %.1f%%，分位 %.0f%%）"

                      % (own, med if med is not None else 0.0,

                         rank if rank is not None else 0.0))

    return out





# ---------------- D3 自身估值 ----------------



def evaluate_valuation(multiples: dict, own_history: dict, peer_values: dict,

                        conf=None) -> dict:

    """自身估值：主指标倍数的**自身历史分位** + **同行横截面分位**。



    `own_history` = {metric: [历史倍数...]}（按时间升序）

    `peer_values` = {peer_code: {metric: 倍数}}

    """

    c = conf_of(conf)

    out = {"ok": False, "data_ok": False, "why": "", "detail": {}}

    d = out["detail"]

    metric, why_metric = pick_valuation_metric(multiples)

    d["metric"] = metric

    d["metric_reason"] = why_metric

    d["multiples"] = {k: _f(v) for k, v in (multiples or {}).items()}

    if not metric:

        out["why"] = "估值指标取不到（%s）" % why_metric

        return out

    cur = _f((multiples or {}).get(metric))

    d["current"] = cur

    if cur is None or cur <= 0:

        out["why"] = "%s 当前值取不到" % METRIC_LABEL.get(metric, metric)

        return out

    thr = float(c["val_pct_threshold"])

    hist = [_f(x) for x in ((own_history or {}).get(metric) or [])]

    hist = [x for x in hist if x is not None and x > 0]

    need = int(c["min_val_history"])

    own_pct = None

    if len(hist) >= need:

        own_pct = percentile_rank(cur, hist)

        d["own_pct"] = own_pct

        d["own_hist_n"] = len(hist)

        d["own_hist_median"] = (round(_median(hist), 4)

                                 if _median(hist) is not None else None)

    else:

        d["own_pct"] = None

        d["own_hist_n"] = len(hist)

        d["own_hist_note"] = ("自身估值历史只有 %d 条（门槛 %d），算不出分位"

                             % (len(hist), need))

    peers = []

    for _pcode, pv in (peer_values or {}).items():

        v = _f((pv or {}).get(metric))

        if v is not None and v > 0:

            peers.append(v)

    peer_pct = None

    if len(peers) >= need:

        peer_pct = percentile_rank(cur, peers)

        d["peer_pct"] = peer_pct

        d["peer_n"] = len(peers)

        d["peer_median"] = (round(_median(peers), 4)

                            if _median(peers) is not None else None)

    else:

        d["peer_pct"] = None

        d["peer_n"] = len(peers)

        d["peer_note"] = ("同行估值样本 %d 只（门槛 %d），算不出横截面分位"

                          % (len(peers), need))

    out["data_ok"] = own_pct is not None or peer_pct is not None

    hits = []

    if own_pct is not None and own_pct <= thr:

        hits.append("%s 在自身历史里 %.0f%% 分位（门槛 %.0f%%）"

                    % (METRIC_LABEL.get(metric, metric), own_pct, thr))

    if peer_pct is not None and peer_pct <= thr:

        hits.append("%s 比 %d 只同行便宜（横截面 %.0f%% 分位，门槛 %.0f%%）"

                    % (METRIC_LABEL.get(metric, metric), len(peers), peer_pct, thr))

    if hits:

        out["ok"] = True

        out["why"] = "；".join(hits)

    elif out["data_ok"]:

        out["why"] = ("%s 不便宜（自身分位 %s，同行分位 %s）"

                      % (METRIC_LABEL.get(metric, metric),

                         d.get("own_pct"), d.get("peer_pct")))

    else:

        out["why"] = ("估值维度判不了：%s；%s"

                      % (d.get("own_hist_note") or "自身历史不足",

                         d.get("peer_note") or "同行样本不足"))

    return out







def load_profit_series(conn, market: str, code: str, end_date: str = "") -> list:

    """TTM 净利日序列（升序，[(日期, 净利)]）。

    🔴 判据全部来自现有表，**不新增数据源、不另造尺子**：

      A 股  = total_market_cap / pe_ttm（反推 TTM 净利）

      港股 = eps_ttm * shares

    为什么要它：周期股在景气**顶部**时 PE 最低（分母是刚涨上去的利润），

    这时「估值便宜」根本不是错杀证据 ⇒ 必须先看利润在自身历史的位置。

    """

    is_hk = str(market).strip().lower() == "hk"

    code = str(code or "").strip()

    if not code:

        return []

    if is_hk:

        sql = ("SELECT trade_date, eps_ttm, shares FROM sa_hk_valuation"

               " WHERE code = %s AND eps_ttm > 0 AND shares > 0")

    else:

        sql = ("SELECT trade_date, total_market_cap, pe_ttm"

               " FROM sa_stock_valuation"

               " WHERE code = %s AND pe_ttm > 0 AND total_market_cap > 0")

    args = [code]

    if end_date:

        sql += " AND trade_date <= %s"

        args.append(str(end_date)[:10])

    sql += " ORDER BY trade_date"

    out = []

    with conn.cursor() as cur:

        cur.execute(sql, tuple(args))

        for r in _rows(cur):

            d = str(r[0])[:10]

            if is_hk:

                eps, sh = _f(r[1]), _f(r[2])

                profit = (eps * sh) if (eps and sh) else None

            else:

                cap, pe = _f(r[1]), _f(r[2])

                profit = (cap / pe) if (cap and pe) else None

            if d and profit is not None and profit > 0:

                out.append((d, profit))

    return out

def evaluate_cycle_peak(profit_series, conf=None) -> dict:

    """周期顶部否决：TTM 净利处于自身历史高分位 ⇒ 低估值是分母撑的。

    🔴 2026-12-28 用户拍板阈值 85%：盈利分位 ≥ 85% ⇒ 判定为周期顶部，

       此时 D2（比同行惨）与 D3（估值便宜）**都不再算错杀证据**。

    样本不够 ⇒ 判「判不了」且**不否决**（缺数据 ≠ 中性分）。

    """

    c = conf_of(conf)

    out = {"ok": False, "data_ok": False, "why": "", "detail": {}}

    d = out["detail"]

    vals = []

    for _dt, v in (profit_series or []):

        f = _f(v)

        if f is not None and f > 0:

            vals.append(f)

    need = int(c["min_val_history"])

    thr = float(c["cycle_peak_profit_pct"])

    d["n"] = len(vals)

    d["threshold"] = thr

    if len(vals) < need:

        out["why"] = "盈利样本只有 %d 条（门槛 %d），判不了" % (len(vals), need)

        return out

    cur = vals[-1]

    pct = percentile_rank(cur, vals)

    d["profit_pct"] = pct

    d["current"] = cur

    out["data_ok"] = True

    if pct is not None and pct >= thr:

        out["ok"] = True

        out["why"] = ("TTM 净利在自身历史 %.1f%% 分位（门槛 %.0f%%）⇒ 周期顶部，"

                      "低估值是分母撑的，不算错杀证据" % (pct, thr))

    else:

        out["why"] = ("TTM 净利分位 %s（门槛 %.0f%%），不构成周期顶部"

                      % ("%.1f%%" % pct if pct is not None else "取不到", thr))

    return out

# ---------------- 汇总 ----------------



def evaluate(price, clear_price, closes, peer_returns, multiples,

             own_history, peer_values, conf=None, cycle_peak=None) -> dict:

    """三维度汇总 → 超跌判定。



    **成立规则**：D1（自身跌幅）成立，且 D2（同行相对）或 D3（估值）至少

    成立一个 ⇒ 超跌成立。



    为什么不能「D1 成立就算超跌」：同行一起腰斩的时候，dd20 一样惨，

    但那不是错杀，接回去就是接刀。

    """

    c = conf_of(conf)

    d1 = evaluate_self_drop(price, clear_price, closes, c)

    d2 = evaluate_peer_relative(series_pct_change(closes, int(c["window_days"])),

                                peer_returns, c)

    d3 = evaluate_valuation(multiples, own_history, peer_values, c)

    dims = {"self_drop": d1, "peer_relative": d2, "valuation": d3}

    cycle = dict(cycle_peak or {})

    if cycle.get("ok"):

        # 🔴 周期顶部否决：低估值是分母撑的 ⇒ D2/D3 都不再算「错杀证据」

        for _k in ("peer_relative", "valuation"):

            _v = dims.get(_k) or {}

            _v["ok"] = False

            _v["vetoed"] = True

            _v["why"] = ("周期顶部否决（%s）；%s"

                         % (cycle.get("why") or "", _v.get("why") or "")).strip("；")



    score = 0

    for k, v in dims.items():

        if v.get("ok"):

            score += WEIGHTS[k]

    other_ok = bool(d2.get("ok") or d3.get("ok"))

    ok = bool(d1.get("ok") and other_ok)

    missing = [k for k, v in dims.items() if not v.get("data_ok")]

    parts = []

    for k in ("self_drop", "peer_relative", "valuation"):

        v = dims[k]

        mark = "成立" if v.get("ok") else ("不成立" if v.get("data_ok") else "判不了")

        parts.append("%s：%s（%s）" % (k, mark, v.get("why") or ""))

    return {

        "ok": ok,

        "score": score,

        "dims": dims,

        "why": "；".join(parts),

        "data_missing": missing,

        "cycle_peak": cycle,



    }





def format_brief(result: dict) -> str:

    """一行摘要（落库/文案用）。"""

    r = result or {}

    if r.get("ok"):

        head = "超跌成立（%d 分）" % int(r.get("score") or 0)

    else:

        head = "超跌不成立（%d 分）" % int(r.get("score") or 0)

    dims = r.get("dims") or {}

    bits = []

    for k in ("self_drop", "peer_relative", "valuation"):

        v = dims.get(k) or {}

        if not v.get("data_ok"):

            bits.append("%s 判不了" % k)

    if bits:

        head += "（" + "；".join(bits) + "）"

    return head







_DIM_LABEL = {"self_drop": "自身跌幅", "peer_relative": "同行相对",
              "valuation": "自身估值"}


def format_oversold(res: dict) -> str:
    """超跌判定 → 微信短文本（短行 + 「·」列表；微信不渲染 Markdown）。

    🔴 缺数据要**说判不了**，不能显示成「不成立（0 分）」——
       缺数据 ≠ 中性分（与 oversold 的整体口径一致）。
    """
    r = res or {}
    if not r:
        return "（超跌判定不可用）"
    code = r.get("code") or "?"
    dims = r.get("dims") or {}
    if not dims:
        # 一个维度都没判出来（库里没这只票 / 代码不存在）⇒ 判不了，不给分数结论
        return "%s —— 判不了\n· %s" % (code, str(r.get("why") or "没有可用数据"))
    head = "%s —— 超跌%s（%d 分）" % (
        code, "成立" if r.get("ok") else "不成立", int(r.get("score") or 0))
    lines = [head]
    for k in ("self_drop", "peer_relative", "valuation"):
        d = dims.get(k) or {}
        mark = "成立" if d.get("ok") else ("不成立" if d.get("data_ok") else "判不了")
        why = str(d.get("why") or "")
        lines.append("· %s：%s%s" % (_DIM_LABEL.get(k, k), mark,
                                     ("（%s）" % why) if why else ""))
    cyc = r.get("cycle_peak") or {}
    if cyc:
        mark = "否决" if cyc.get("ok") else ("不成立" if cyc.get("data_ok") else "判不了")
        lines.append("· 周期顶部：%s（%s）" % (mark, cyc.get("why") or ""))
    tail = []
    if r.get("data_date"):
        tail.append("数据截至 %s" % r["data_date"])
    if r.get("peer_count") is not None:
        tail.append("同行 %s 只" % r.get("peer_count"))
    if tail:
        lines.append("（%s）" % "，".join(tail))
    return "\n".join(lines)


# ---------------- DB 层（连接由调用方传入；本模块不 import app） ----------------



DDL = """

-- 港股估值日序列（2026-12-27）。

-- 为什么要有这张表：超跌判定的第三维「自身估值」要回答

-- 「现在是不是便宜」，光有当天倍数没用 —— 要跟**自己的历史**比，

-- 就必须每天落一条快照（否则分位永远算不出来）。

-- 倍数全部由 EM F10 的 EPS_TTM / BPS / 营收 + 本地日K收盘价算出，

-- 与 sa_stock_valuation（A 股，同一套口径）对称。

CREATE TABLE IF NOT EXISTS sa_hk_valuation (

    code        VARCHAR(8) NOT NULL,

    trade_date  DATE NOT NULL,

    close       NUMERIC(12,4),

    pe_ttm      NUMERIC(12,4),

    pb          NUMERIC(12,4),

    ps_ttm      NUMERIC(12,4),

    eps_ttm     NUMERIC(14,6),

    bps         NUMERIC(14,6),

    revenue_ttm NUMERIC(20,2),

    shares      NUMERIC(20,2),

    source      VARCHAR(24) NOT NULL DEFAULT 'em_f10',

    fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (code, trade_date)

);

CREATE INDEX IF NOT EXISTS idx_sa_hk_valuation_code_date

    ON sa_hk_valuation (code, trade_date DESC);

-- 2026-12-27 补列：股本基数（PS = 收盘价 x 股本 / 营收TTM）

ALTER TABLE sa_hk_valuation ADD COLUMN IF NOT EXISTS shares NUMERIC(20,2);

"""





# 港股板块归属表里的 kind：index（港股通这种）不是「同行」，要排除

PEER_KINDS = ("industry", "concept")





def _rows(cur):

    try:

        return cur.fetchall()

    except Exception:  # noqa: BLE001

        return []





def load_hk_peer_boards(conn, code: str) -> dict:

    """港股：这只票属于哪些板块，板块里还有谁。



    返回 {board_code: {"name":…, "kind":…, "codes": [...]}}。

    🔴 `kind='index'` 的板块（港股通(沪)/(深)）**不是同行** —— 那是

    资金通道口径，100 只票的杂货篮子，拿它当「同行」会把行业 beta

    和个股 alpha 搅在一起。

    """

    code = str(code or "").strip()

    out: dict = {}

    if not code:

        return out

    with conn.cursor() as cur:

        cur.execute("""SELECT code, board_code, board_name, kind

                         FROM sa_hk_stock_boards WHERE code = %s""", (code,))

        mine = _rows(cur)

        if not mine:

            return out

        boards = [(str(r[1]), str(r[2] or ""), str(r[3] or "")) for r in mine]

        wanted = [b[0] for b in boards if b[2] in PEER_KINDS]

        if not wanted:

            return out

        cur.execute("""SELECT board_code, code FROM sa_hk_stock_boards

                        WHERE board_code = ANY(%s)""", (wanted,))

        members = _rows(cur)

    by_board: dict = {}

    for r in members:

        by_board.setdefault(str(r[0]), []).append(str(r[1]))

    for bcode, bname, bkind in boards:

        if bkind not in PEER_KINDS:

            continue

        peers = [c for c in by_board.get(bcode, []) if c != code]

        out[bcode] = {"name": bname, "kind": bkind, "codes": sorted(set(peers))}

    return out





def load_ashare_peers(conn, code: str, limit: int = 80) -> list:

    """A 股：同行（同行业）清单。



    数据源 `sa_stock_roster.industry`（证监会行业口径的行业名）。

    ⚠️ 行业桶可能很大（计算机、通信和其他电子设备制造业 475 只）

    ⇒ 按 limit 截断（按代码排序取前 N，保证**可复现**，不随机抽）。

    行业为空 → 退回 `sa_index_cons` 的指数成分（沪深300/中证500/中证1000）。

    """

    code = str(code or "").strip()

    if not code:

        return []

    with conn.cursor() as cur:

        cur.execute("SELECT industry FROM sa_stock_roster WHERE code = %s", (code,))

        row = cur.fetchone()

        industry = str(row[0]) if row and row[0] else ""

        if industry:

            cur.execute("""SELECT code FROM sa_stock_roster

                            WHERE industry = %s AND code <> %s

                            ORDER BY code LIMIT %s""", (industry, code, int(limit)))

            peers = [str(r[0]) for r in _rows(cur)]

            if peers:

                return peers

        cur.execute("""SELECT code FROM sa_index_cons

                        WHERE index_code = ANY(%s) AND code <> %s

                        ORDER BY code LIMIT %s""",

                     (["000300", "000905", "000852"], code, int(limit)))

        return [str(r[0]) for r in _rows(cur)]





def load_closes(conn, market: str, codes: list, end_date: str = "",
                 days: int = 0) -> dict:
    """取日K收盘序列：{code: [(trade_date, close), ...]}（按日期升序）。

    `market` = "hk" → sa_hk_kline；其它 → sa_market_kline。

    🔴 A 股要**两个来源合起来看**（2026-12-27 实测）：本地
    `sa_market_kline` 停在 2026-09-30（app.py 已记：A 股价格走 101 /kline），
    而 `sa_stock_valuation.last_price` 就是**日收盘价**且每天刷新
    ⇒ 超跌判定直接拿它当收盘序列。
    **不去动 sa_market_kline** —— 往里写只有 close 的半截行，
    会坑到回测/筹码那些要 open/high/low/volume 的地方。
    """
    is_hk = str(market).lower() == "hk"
    table = "sa_hk_kline" if is_hk else "sa_market_kline"
    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
    if not codes:
        return {}
    where = ["code = ANY(%s)"]
    args: list = [codes]
    if end_date:
        where.append("trade_date <= %s")
        args.append(str(end_date)[:10])
    sql = ("SELECT code, trade_date, close FROM %s WHERE %s"
           " ORDER BY code, trade_date" % (table, " AND ".join(where)))
    merged: dict = {}
    with conn.cursor() as cur:
        cur.execute(sql, tuple(args))
        for r in _rows(cur):
            d = str(r[1])[:10]
            v = _f(r[2])
            if d and v is not None and v > 0:
                merged.setdefault(str(r[0]), {})[d] = v
    if not is_hk:
        sql2 = ("SELECT code, trade_date, last_price FROM sa_stock_valuation"
                " WHERE code = ANY(%s)"
                + (" AND trade_date <= %s" if end_date else "")
                + " ORDER BY code, trade_date")
        args2 = [codes] + ([str(end_date)[:10]] if end_date else [])
        with conn.cursor() as cur2:
            cur2.execute(sql2, tuple(args2))
            for r in _rows(cur2):
                d = str(r[1])[:10]
                v = _f(r[2])
                if d and v is not None and v > 0:
                    merged.setdefault(str(r[0]), {})[d] = v
    return {code: sorted(days_map.items()) for code, days_map in merged.items()}


def last_series_date(closes: dict) -> str:

    """价格序列里最后一个有数据的日期（时点口径的唯一依据）。"""

    best = ""

    for series in (closes or {}).values():

        for d, _c in (series or []):

            if d and d > best:

                best = d

    return best





def load_valuation_series(conn, market: str, code: str,

                           end_date: str = "") -> list:

    """取估值日序列：[{trade_date, pe, pb, ps}, ...]（按日期升序）。"""

    table = ("sa_hk_valuation" if str(market).lower() == "hk"

             else "sa_stock_valuation")

    code = str(code or "").strip()

    if not code:

        return []

    sql = ("SELECT trade_date, pe_ttm, pb, ps_ttm FROM %s WHERE code = %%s"

           % table)

    args: list = [code]

    if end_date:

        sql += " AND trade_date <= %s"

        args.append(str(end_date)[:10])

    sql += " ORDER BY trade_date"

    out: list = []

    with conn.cursor() as cur:

        cur.execute(sql, tuple(args))

        for r in _rows(cur):

            out.append({"trade_date": str(r[0]), "pe": _f(r[1]),

                        "pb": _f(r[2]), "ps": _f(r[3])})

    return out





def load_peer_valuation(conn, market: str, codes: list,

                        end_date: str = "") -> dict:

    """同行的估值：{code: {"pe":…, "pb":…, "ps":…}}（取每个代码最后一条）。"""

    table = ("sa_hk_valuation" if str(market).lower() == "hk"

             else "sa_stock_valuation")

    codes = [str(c).strip() for c in (codes or []) if str(c).strip()]

    if not codes:

        return {}

    sql = ("SELECT DISTINCT ON (code) code, trade_date, pe_ttm, pb, ps_ttm"

           " FROM %s WHERE code = ANY(%%s)" % table)

    args: list = [codes]

    if end_date:

        sql += " AND trade_date <= %s"

        args.append(str(end_date)[:10])

    sql += " ORDER BY code, trade_date DESC"

    out: dict = {}

    with conn.cursor() as cur:

        cur.execute(sql, tuple(args))

        for r in _rows(cur):

            out[str(r[0])] = {"trade_date": str(r[1]), "pe": _f(r[2]),

                              "pb": _f(r[3]), "ps": _f(r[4])}

    return out





def valuation_history(series: list) -> dict:

    """估值序列 → {metric: [倍数…]}（只留正数）。"""

    out: dict = {"pe": [], "pb": [], "ps": []}

    for row in (series or []):

        for m in ("pe", "pb", "ps"):

            v = _f((row or {}).get(m))

            if v is not None and v > 0:

                out[m].append(v)

    return out





# ---------------- 生产路径：DB → 三维度判定 ----------------



def is_hk_code(code: str) -> bool:

    """港股代码是 5 位数字（A 股 6 位）—— 00100/02513/00700 都是港股。"""

    c = str(code or "").strip()

    return len(c) == 5 and c.isdigit()





def evaluate_code(conn, code: str, price=None, clear_price=None,

                  as_of: str = "", conf=None, market: str = "") -> dict:

    """把库里的数据接上三维度判定（**生产链路与离线回放走同一条路径**）。



    🔴 为什么必须同一条路径：回放工具和生产守护线程各写一套取数逻辑，

    就会出现「回放说会触发、生产不触发」这种没法自证的对不上。



    返回 oversold.evaluate 的结果 + 现场信息（数据日期、同行数、板块）。

    """

    c = conf_of(conf)

    code = str(code or "").strip()

    mk = str(market or "").strip().lower()

    if not mk:

        mk = "hk" if is_hk_code(code) else "a"

    as_of = str(as_of or "")[:10] or date.today().isoformat()

    out = {"ok": False, "score": 0, "dims": {}, "why": "",

           "data_missing": [], "code": code, "market": mk,

           "as_of": as_of, "data_date": "", "peer_count": 0,

           "boards": {}}

    if not code:

        out["why"] = "代码为空"

        return out

    # —— 同行集 ——

    boards = {}

    if mk == "hk":

        boards = load_hk_peer_boards(conn, code)

        peers = []

        for b in boards.values():

            peers.extend(b.get("codes") or [])

        peers = sorted(set(peers))

    else:

        peers = load_ashare_peers(conn, code)

    out["boards"] = {k: {"name": v.get("name"), "kind": v.get("kind"),

                         "n": len(v.get("codes") or [])}

                    for k, v in boards.items()}

    # —— 价格序列（截止 as_of） ——

    codes = [code] + list(peers)

    closes = load_closes(conn, mk, codes, end_date=as_of)

    own = closes.get(code) or []

    data_date = last_series_date(closes)

    out["data_date"] = data_date

    if not own and price is None:

        out["why"] = "库里没有 %s 的价格序列（截止 %s）" % (code, as_of or "今天")

        return out

    if price is None and own:

        price = own[-1][1]

    # —— 同行的窗口涨跌幅 ——

    window = int(c["window_days"])

    peer_returns = []

    for pc in peers:

        r = series_pct_change(closes.get(pc) or [], window)

        if r is not None:

            peer_returns.append(r)

    out["peer_count"] = len(peer_returns)

    # —— 估值 ——

    val_series = load_valuation_series(conn, mk, code, end_date=as_of)

    own_hist = valuation_history(val_series)

    cur = {}

    if val_series:

        last = val_series[-1]

        cur = {"pe": last.get("pe"), "pb": last.get("pb"),

               "ps": last.get("ps")}

        out["val_date"] = last.get("trade_date")

    peer_vals = load_peer_valuation(conn, mk, peers, end_date=as_of)

    # —— 判定 ——



    # —— 周期顶部否决（2026-12-28 用户拍板阈值 85%）——

    cycle = evaluate_cycle_peak(

        load_profit_series(conn, mk, code, end_date=as_of), c)

    res = evaluate(price, clear_price, own, peer_returns, cur,

                   own_hist, peer_vals, c, cycle_peak=cycle)



    res["cycle_peak"] = cycle

    res.update({k: out[k] for k in ("code", "market", "as_of",

                                  "data_date", "peer_count", "boards")})

    if out.get("val_date"):

        res["val_date"] = out["val_date"]

    # ── 数据过期闸（2026-12-27 实测补上）──

    # 纪律第三条「时点口径必须一致」：序列停在三个月前，这一轮就不能拿它

    # 下结论。实测 A 股 sa_market_kline / sa_stock_valuation 都停在

    # 2026-09-30（88 天前），不设这道闸就会拿 9 月的数说 12 月的话。

    stale_days = 0

    if data_date:

        try:

            stale_days = (date.fromisoformat(as_of)

                          - date.fromisoformat(data_date)).days

        except Exception:  # noqa: BLE001

            stale_days = 0

    res["stale_days"] = stale_days

    max_stale = int(c["max_stale_days"])

    if stale_days > max_stale:

        note = ("数据停在 %s（过期 %d 天，超过 %d 天）"

                % (data_date, stale_days, max_stale))

        for k in res.get("dims") or {}:

            d = res["dims"][k]

            d["data_ok"] = False

            d["ok"] = False

            d["why"] = (str(d.get("why") or "") + "；" + note).strip("；")

        res["ok"] = False

        res["score"] = 0

        res["data_missing"] = list(res.get("data_missing") or []) + ["stale"]

        res["why"] = "数据过期，三维度都不作结论：" + note

    return res

