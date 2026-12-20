# -*- coding: utf-8 -*-
"""历史相似形态回测（筹码口径）—— 纯计算、零 IO、可离线测。

需求背景（项目需求池 id=11）
--------------------------
用户想绕开筹码模型的读数解释，直接用**历史形态统计**回答一句朴素的话：
「跌成这个形态之后，回本/反弹的几率大不大」。
所以本模块不预测，只做一件事：

    把历史上出现过同一形态的每一个交易日挑出来，
    统计它们之后 N 个交易日（N=20/60/120）的收益率分布、最大回撤、
    以及「涨回目标价（如 +35%）」的概率。

形态定义（三个条件同时成立，缺一不可）
--------------------------------------
    1. 破均线：close < MA5 且 close < MA20
    2. 套牢：当日**获利盘** < 10%（筹码全在现价上方）
    3. 深跌：从近 60 日最高价回撤 > 15%

为什么「获利盘」要按**当时**算（这是本模块的技术核心）
--------------------------------------------------
如果对每一根历史 bar 重算一次整段窗口的筹码分布，那是 O(n^2) 次网格运算，
1000 根 bar 根本跑不完。
正确做法是**一次向前递推**：筹码向量逐日衰减
    chips = chips * (1 - tr) + tr * 当日三角密度
并同步维护累积分位 cum = cumsum(chips)，
则该 bar 的获利盘 = interp(close, levels, cum) * 100，
与 chip_distribution.compute_chip_distribution 的口径**完全一致**
（最后一根 bar 的读数可与它逐位对齐，见 chip_pattern_backtest_test.py）。

口径边界（写清楚，别让人误用）
------------------------------
· **样本不足就不给结论**：命中形态少于 min_samples 时，
  分位数与概率一律给 None 并写明「样本不足，未给结论」——
  宁可少给，也不能给一个看着精确、实际不可信的数。
· **前复权价**：日 K 是前复权序列，分红送权会让历史成本与形态整体平移。
· **网格由整段历史的价格范围决定**（与 chip_distribution 同口径）：
  筹码**质量**只用当日及之前的数据，但网格的步长/上下沿由整段区间决定，
  截断输入会轻微改变获利盘读数（见 caveats）。
· **三角分布是模型假设**：不是交易所逐笔成交的真实分布。
· **不做未来函数**：MA、获利盘、回撤峰值都只用当日及之前的数据；
  形态命中后只看「之后」，绝不反向使用。

纯计算层：不依赖 web 应用层、不联网、不碰数据库（便于离线断言钉死口径）。
"""
from __future__ import annotations

import numpy as np

import chip_distribution as cd


# ---------------------------------------------------------------------------
# 默认参数
# ---------------------------------------------------------------------------

PATTERN_DEFAULTS = {
    "ma_short": 5,             # 短均线
    "ma_long": 20,             # 长均线
    "max_profit_ratio": 10.0,  # 获利盘 < 10%（单位：百分比）
    "drop_pct": 15.0,          # 从近 lookback_high 日高点回撤 > 15%
    "lookback_high": 60,
    "horizons": (20, 60, 120),
    "min_samples": 8,          # 少于这个样本数就不给结论
    "cost_target_pct": 35.0,   # 「触及成本价（如 +35%）」的目标涨幅
    "chip_window": 120,        # 递推筹码所需的最小前置 bar 数（不足则该 bar 不判形态）
}

MIN_BARS = 30          # 少于这么多根日 K 直接拒绝（与 chip_distribution 一致）
MISSING_TURNOVER_LIMIT = 0.2   # 缺换手率占比超过 20% 时出警告（但不拒绝，见下）


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------

def _resolve_params(params):
    """合并用户参数 + 校验，返回 (生效参数, 警告列表)。

    校验原则：非法值**退回默认**并在 warnings 里点名，
    绝不默默用一个坏值算出一堆看似正常的数。
    """
    cfg = dict(PATTERN_DEFAULTS)
    warnings = []
    for k, v in (params or {}).items():
        if k not in cfg:
            warnings.append("忽略未知参数 %r（可用参数：%s）"
                            % (k, ", ".join(sorted(cfg.keys()))))
            continue
        cfg[k] = v

    for k in ("ma_short", "ma_long", "lookback_high", "min_samples", "chip_window"):
        old = cfg[k]
        try:
            new = int(old)
        except (TypeError, ValueError):
            new = PATTERN_DEFAULTS[k]
            warnings.append("参数 %s=%r 不是整数，退回默认 %s" % (k, old, PATTERN_DEFAULTS[k]))
        else:
            if new < 1:
                new = PATTERN_DEFAULTS[k]
                warnings.append("参数 %s=%r 非法（需 >=1），退回默认 %s"
                                % (k, old, PATTERN_DEFAULTS[k]))
        cfg[k] = new
    if cfg["ma_long"] < cfg["ma_short"]:
        warnings.append("ma_long(%d) < ma_short(%d)，长均线反而更短，形态条件会很宽松"
                        % (cfg["ma_long"], cfg["ma_short"]))

    for k in ("max_profit_ratio", "drop_pct", "cost_target_pct"):
        old = cfg[k]
        try:
            new = float(old)
        except (TypeError, ValueError):
            new = PATTERN_DEFAULTS[k]
            warnings.append("参数 %s=%r 不是数字，退回默认 %s" % (k, old, PATTERN_DEFAULTS[k]))
        else:
            if k == "max_profit_ratio" and not (0.0 <= new <= 100.0):
                new = PATTERN_DEFAULTS[k]
                warnings.append("参数 %s=%r 非法（需在 0~100 之间），退回默认 %s"
                                % (k, old, PATTERN_DEFAULTS[k]))
            if k == "drop_pct" and new <= 0:
                new = PATTERN_DEFAULTS[k]
                warnings.append("参数 %s=%r 非法（需 >0），退回默认 %s"
                                % (k, old, PATTERN_DEFAULTS[k]))
        cfg[k] = new

    raw_h = cfg["horizons"]
    hs = []
    try:
        for h in raw_h:
            hi = int(h)
            if hi > 0:
                hs.append(hi)
    except (TypeError, ValueError):
        hs = []
    if not hs:
        warnings.append("参数 horizons=%r 非法（非正整数列表），退回默认 %s"
                        % (raw_h, PATTERN_DEFAULTS["horizons"]))
        hs = list(PATTERN_DEFAULTS["horizons"])
    cfg["horizons"] = tuple(sorted(set(hs)))

    return cfg, warnings


# ---------------------------------------------------------------------------
# 数据清洗
# ---------------------------------------------------------------------------

def _clean_bars(bars):
    """按 chip_distribution 的口径清洗日 K：脏行跳过、按日期升序。

    清洗规则与 chip_distribution.compute_chip_distribution 一致：
      · high/low/close 缺失或非正数 → 整行丢弃（不猜、不填）
      · high/low 与 close 不自洽 → 用 close 夹逼（high=max, low=min）
      · turnover 无法转成数字 → 当作未知（None），后续按 0 换手处理
    返回 (clean, skipped)：clean 里每根 bar 的 turnover 仍是 None 或数字。
    """
    clean = []
    skipped = 0
    for b in (bars or []):
        if not isinstance(b, dict):
            skipped += 1
            continue
        try:
            hi = float(b.get("high"))
            lo = float(b.get("low"))
            cl = float(b.get("close"))
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not (hi > 0 and lo > 0 and cl > 0):
            skipped += 1
            continue
        hi = max(hi, cl)
        lo = min(lo, cl)
        if hi < lo:
            lo, hi = hi, lo
        tr = b.get("turnover")
        try:
            tr = float(tr) if tr is not None else None
        except (TypeError, ValueError):
            tr = None
        clean.append({"date": str(b.get("date") or b.get("trade_date") or ""),
                      "high": hi, "low": lo, "close": cl, "turnover": tr})
    clean.sort(key=lambda x: x["date"])
    return clean, skipped


def _normalize_turnover(clean):
    """None → 0（该日不换手，筹码不更新）；负数 → 0；>100% → 封顶 1.0。

    与 chip_distribution 的差别（**故意不同**，写在这里免得被人当 bug）：
    chip_distribution 在缺失换手率超过 20% 时**拒绝计算**；
    本模块只出警告、不拒绝 —— 形态回测是统计工具，
    宁可带着「换手率缺失」的警告把样本给出来，也比直接拒绝更有用。
    """
    missing = 0
    capped = 0
    for b in clean:
        tr = b["turnover"]
        if tr is None:
            missing += 1
            b["turnover"] = 0.0
            continue
        if tr < 0:
            b["turnover"] = 0.0
        elif tr > 1.0:
            b["turnover"] = 1.0
            capped += 1
    return missing, capped


# ---------------------------------------------------------------------------
# 筹码递推（核心：一次向前，不做 O(n^2) 重算）
# ---------------------------------------------------------------------------

def _build_grid(clean):
    """价格网格：口径与 chip_distribution 一致（整段区间 + 固定步长档位）。"""
    lo = min(b["low"] for b in clean)
    hi = max(b["high"] for b in clean)
    step = cd.pick_step(lo, hi, cd.MAX_LEVELS)
    levels = cd.build_levels(lo, hi, step)
    if levels.size < 2:
        # 全程同价（合成数据/长期停牌）→ 网格只剩一层，插值与分位都失去意义。
        levels = cd.build_levels(lo - step, hi + step, step)
    return levels, step, lo, hi


def chip_profit_ratio_series(bars):
    """一次向前递推出**每根 bar 当时**的获利盘（%）。

    返回 (clean_bars, np.ndarray)。clean_bars 是清洗后的日 K，
    数组第 i 项 = 第 i 根 bar **收盘那一刻**的获利盘百分比。

    递推与 chip_distribution 完全同口径：
        chips = day_weights(第一根)                 # 起始状态：100% 落在首日价带
        chips = chips * (1 - tr) + tr * day_weights(当日)
        cum   = cumsum(chips)
        获利盘 = interp(close, levels, cum) * 100
    所以最后一根 bar 的读数与 chip_distribution.compute_chip_distribution
    的 profit_ratio **逐位一致**（测试里有断言钉住）。
    """
    clean, _ = _clean_bars(bars)
    if not clean:
        return clean, np.zeros(0)
    _normalize_turnover(clean)
    levels, step, _lo, _hi = _build_grid(clean)
    if levels.size < 2:
        return clean, np.zeros(len(clean))
    n = len(clean)
    pr = np.empty(n, dtype=float)
    b0 = clean[0]
    chips = cd.day_weights(b0["low"], b0["high"], b0["close"], levels, step)
    pr[0] = float(np.interp(b0["close"], levels, np.cumsum(chips))) * 100.0
    for i in range(1, n):
        b = clean[i]
        tr = b["turnover"]
        w = cd.day_weights(b["low"], b["high"], b["close"], levels, step)
        chips = chips * (1.0 - tr) + tr * w
        total = float(chips.sum())
        if total > 0:
            chips = chips / total
        pr[i] = float(np.interp(b["close"], levels, np.cumsum(chips))) * 100.0
    return clean, pr


def _rolling_mean(x, w):
    """滚动均值（含当日）。前 w-1 项为 NaN（数据不足，不判定）。"""
    out = np.full(x.size, np.nan)
    if w <= 0 or x.size < w:
        return out
    cs = np.concatenate(([0.0], np.cumsum(x)))
    out[w - 1:] = (cs[w:] - cs[:-w]) / float(w)
    return out


def _rolling_max(x, w):
    """滚动最大值（**含当日**）。前 w-1 项用前缀最大值兜底。"""
    out = np.empty(x.size, dtype=float)
    if w <= 0 or x.size == 0:
        return out
    if x.size < w:
        out[:] = np.maximum.accumulate(x)
        return out
    sw = np.lib.stride_tricks.sliding_window_view(x, w)
    out[w - 1:] = sw.max(axis=-1)
    out[:w - 1] = np.maximum.accumulate(x[:w - 1])
    return out


# ---------------------------------------------------------------------------
# 形态命中
# ---------------------------------------------------------------------------

def _detect(clean, cfg):
    """找出所有命中形态的 bar。

    返回 (hits, ctx)：
      hits = 命中下标数组（升序）
      ctx  = 逐 bar 的中间读数（MA / 回撤 / 峰值 / 获利盘），供样本列表复现。
    """
    n = len(clean)
    closes = np.array([b["close"] for b in clean], dtype=float)
    highs = np.array([b["high"] for b in clean], dtype=float)
    lows = np.array([b["low"] for b in clean], dtype=float)

    ma_s = _rolling_mean(closes, cfg["ma_short"])
    ma_l = _rolling_mean(closes, cfg["ma_long"])
    peak = _rolling_max(highs, cfg["lookback_high"])
    drawdown = (peak - closes) / np.where(peak > 0, peak, np.nan) * 100.0

    _clean2, profit = chip_profit_ratio_series(clean)
    if profit.size != n:
        profit = np.zeros(n)

    # 预热：筹码递推需要足够前置 bar（chip_window），长均线也需要 ma_long 根。
    # 前 warmup 根 **不判形态** —— 那时的筹码还带着「起始状态假设」的残留。
    warmup = max(int(cfg["chip_window"]), int(cfg["ma_long"]))
    idx = np.arange(n)
    mask = np.zeros(n, dtype=bool)
    usable = idx >= warmup
    cond = ((closes < ma_s)
            & (closes < ma_l)
            & (profit < cfg["max_profit_ratio"])
            & (drawdown > cfg["drop_pct"]))
    mask[usable] = cond[usable]
    hits = np.flatnonzero(mask)
    ctx = {"close": closes, "high": highs, "low": lows,
           "ma_short": ma_s, "ma_long": ma_l,
           "peak": peak, "drawdown": drawdown, "profit": profit,
           "warmup": warmup}
    return hits, ctx


def find_patterns(bars: list, *, code: str = "", params: dict = None) -> list:
    """找出历史形态命中点。

    返回 list（每个元素一个命中 bar，按日期升序）：
        {"index", "date", "close", "profit_ratio", "ma_short", "ma_long",
         "peak_price", "drawdown_pct", "code"}

    参数说明见 PATTERN_DEFAULTS；非法参数会退回默认（并在 run_backtest 的
    warnings 里点名，这里只返回命中点本身）。
    """
    cfg, _warns = _resolve_params(params)
    clean, _skipped = _clean_bars(bars)
    if len(clean) < MIN_BARS:
        return []
    _normalize_turnover(clean)
    hits, ctx = _detect(clean, cfg)
    out = []
    for t in hits:
        out.append({
            "index": int(t),
            "date": clean[int(t)]["date"],
            "close": round(float(ctx["close"][t]), 4),
            "profit_ratio": round(float(ctx["profit"][t]), 2),
            "ma_short": round(float(ctx["ma_short"][t]), 4),
            "ma_long": round(float(ctx["ma_long"][t]), 4),
            "peak_price": round(float(ctx["peak"][t]), 4),
            "drawdown_pct": round(float(ctx["drawdown"][t]), 2),
            "code": code,
        })
    return out


# ---------------------------------------------------------------------------
# 前向统计
# ---------------------------------------------------------------------------

def _forward_stats(clean, hits, ctx, cfg):
    """按 horizon 统计前向收益/回撤/触及目标概率。

    口径：
      · entry = 形态当日收盘价
      · 未来 N 个交易日 = t+1 .. t+N（不足 N 根的样本不计入该 horizon，
        但仍计入 overall sample_count）
      · ret = close[t+N] / entry - 1
      · 最大回撤 = 从 entry 起算、用**当日最低价**的最大不利偏移，取正值报出
      · 触及目标 = 未来 N 日内最高价是否 >= entry * (1 + target/100)
    """
    n = len(clean)
    closes = ctx["close"]
    lows = ctx["low"]
    highs = ctx["high"]
    target = float(cfg["cost_target_pct"])
    per_h = {}
    for h in cfg["horizons"]:
        valid = hits[hits + h <= n - 1]
        m = valid.size
        ret = np.zeros(m)
        maxdd = np.zeros(m)
        touch = np.zeros(m, dtype=bool)
        if m:
            entry = closes[valid]
            fut = valid[:, None] + np.arange(1, h + 1)[None, :]
            ret = (closes[valid + h] / entry - 1.0) * 100.0
            mae = ((lows[fut] / entry[:, None]) - 1.0).min(axis=1) * 100.0
            # 取正值口径：12.3 = 最多曾亏 12.3%；一路涨上去（从未低于成本）则记 0，
            # 不能给负数 —— 负的最大回撤会让人误读成「赚了 12%」。
            maxdd = np.maximum(-mae, 0.0)
            touch = highs[fut].max(axis=1) >= entry * (1.0 + target / 100.0)
        per_h[h] = {"valid": valid, "ret": ret, "maxdd": maxdd, "touch": touch}
    return per_h


def _horizon_block(arr, n_total, min_samples, target):
    """把一个 horizon 的原始数组整理成对外字典。

    样本不足（n < min_samples）时：只给 n，其余统计量一律 None，
    并把 sufficient 置 False —— 宁可少给，也不能给不可信的数。
    """
    out = {
        "n": int(n_total),
        "sufficient": bool(n_total >= min_samples),
        "target_pct": round(float(target), 4),
        "n_positive": 0,
        "n_touch_target": 0,
        "ret_p10": None, "ret_p25": None, "ret_p50": None,
        "ret_p75": None, "ret_p90": None,
        "ret_avg": None, "ret_median": None,
        "prob_positive": None, "prob_touch_target": None,
        "maxdd_p50": None, "maxdd_p90": None, "maxdd_avg": None,
    }
    if n_total <= 0:
        return out
    out["n_positive"] = int((arr["ret"] > 0).sum())
    out["n_touch_target"] = int(arr["touch"].sum())
    if not out["sufficient"]:
        return out
    q = np.percentile(arr["ret"], [10, 25, 50, 75, 90])
    out["ret_p10"] = round(float(q[0]), 4)
    out["ret_p25"] = round(float(q[1]), 4)
    out["ret_p50"] = round(float(q[2]), 4)
    out["ret_p75"] = round(float(q[3]), 4)
    out["ret_p90"] = round(float(q[4]), 4)
    out["ret_avg"] = round(float(arr["ret"].mean()), 4)
    out["ret_median"] = out["ret_p50"]
    out["prob_positive"] = round(float(out["n_positive"]) / n_total * 100.0, 4)
    out["prob_touch_target"] = round(float(out["n_touch_target"]) / n_total * 100.0, 4)
    dq = np.percentile(arr["maxdd"], [50, 90])
    out["maxdd_p50"] = round(float(dq[0]), 4)
    out["maxdd_p90"] = round(float(dq[1]), 4)
    out["maxdd_avg"] = round(float(arr["maxdd"].mean()), 4)
    return out


def _episode_count(hits):
    """连续命中段数（相邻命中算同一段）。用来提示样本之间的重叠程度。"""
    if hits.size == 0:
        return 0
    return int(1 + np.sum(np.diff(hits) > 1))


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def _pattern_echo(cfg):
    """回显实际生效的参数（接线方要能看见「这次到底按什么口径算的」）。"""
    return {
        "ma_short": int(cfg["ma_short"]),
        "ma_long": int(cfg["ma_long"]),
        "max_profit_ratio": float(cfg["max_profit_ratio"]),
        "drop_pct": float(cfg["drop_pct"]),
        "lookback_high": int(cfg["lookback_high"]),
        "horizons": tuple(cfg["horizons"]),
        "min_samples": int(cfg["min_samples"]),
        "cost_target_pct": float(cfg["cost_target_pct"]),
        "chip_window": int(cfg["chip_window"]),
    }


def run_backtest(bars: list, *, code: str = "", name: str = "", params: dict = None) -> dict:
    """历史相似形态回测主入口。返回 {"ok": True, ...} 或 {"ok": False, "error": ...}。

    **不做任何 IO、不联网、不碰数据库**（纯计算层，便于离线断言钉死口径）。
    """
    cfg, warnings = _resolve_params(params)
    clean, skipped = _clean_bars(bars)
    if len(clean) < MIN_BARS:
        return {"ok": False, "code": code, "name": name,
                "error": "样本不足：只有 %d 根日 K（至少要 %d 根），算不出可信的形态统计"
                         % (len(clean), MIN_BARS),
                "pattern": _pattern_echo(cfg)}

    missing, capped = _normalize_turnover(clean)
    if missing:
        ratio = missing / float(len(clean))
        warnings.append("有 %d 根日 K 缺换手率（按无换手处理，筹码不更新，占比 %.0f%%）"
                        % (missing, ratio * 100))
        if ratio > MISSING_TURNOVER_LIMIT:
            warnings.append("缺换手率占比超过 %d%%，获利盘读数会偏乐观，请谨慎解读"
                            % int(MISSING_TURNOVER_LIMIT * 100))
    if capped:
        warnings.append("%d 根日 K 的换手率超过 100%%，已按 100%% 封顶" % capped)
    if skipped:
        warnings.append("跳过 %d 根脏日 K（缺 high/low/close 或非正数）" % skipped)

    levels, step, plo, phi = _build_grid(clean)
    if levels.size < 2:
        return {"ok": False, "code": code, "name": name,
                "error": "价格区间异常（%.4f~%.4f），无法建网格" % (plo, phi),
                "pattern": _pattern_echo(cfg)}

    hits, ctx = _detect(clean, cfg)
    per_h = _forward_stats(clean, hits, ctx, cfg)

    n = len(clean)
    min_samples = int(cfg["min_samples"])
    sample_count = int(hits.size)
    sufficient = sample_count >= min_samples
    episodes = _episode_count(hits)

    # ---- horizons ----
    horizons_out = {}
    for h in cfg["horizons"]:
        blk = _horizon_block(per_h[h], int(per_h[h]["valid"].size),
                             min_samples, cfg["cost_target_pct"])
        horizons_out[str(h)] = blk
        if not blk["sufficient"]:
            warnings.append("%d 日窗口有效样本 %d 个 < %d，样本不足，未给结论"
                            % (h, blk["n"], min_samples))

    # ---- samples（可复现：每个样本的日期与数值都列出来）----
    pos_of = {int(t): i for i, t in enumerate(hits)}
    samples = []
    for t in hits:
        t = int(t)
        row = {
            "index": t,
            "date": clean[t]["date"],
            "close": round(float(ctx["close"][t]), 4),
            "entry": round(float(ctx["close"][t]), 4),
            "profit_ratio": round(float(ctx["profit"][t]), 2),
            "ma_short": round(float(ctx["ma_short"][t]), 4),
            "ma_long": round(float(ctx["ma_long"][t]), 4),
            "peak_price": round(float(ctx["peak"][t]), 4),
            "drawdown_pct": round(float(ctx["drawdown"][t]), 2),
        }
        for h in cfg["horizons"]:
            key = str(h)
            arr = per_h[h]
            j = int(np.searchsorted(arr["valid"], t))
            if j < arr["valid"].size and int(arr["valid"][j]) == t:
                row["ret_%s" % key] = round(float(arr["ret"][j]), 4)
                row["maxdd_%s" % key] = round(float(arr["maxdd"][j]), 4)
                row["touched_target_%s" % key] = bool(arr["touch"][j])
            else:
                # 未来不足 N 个交易日 → 该 horizon 不计入
                row["ret_%s" % key] = None
                row["maxdd_%s" % key] = None
                row["touched_target_%s" % key] = None
        samples.append(row)

    # ---- conclusion ----
    if not sufficient:
        conclusion = ("样本不足（n=%d < %d），不给结论。"
                      % (sample_count, min_samples))
        warnings.append("样本不足，未给结论：命中形态 %d 个 < %d，"
                        "分位数与概率一律不给" % (sample_count, min_samples))
    else:
        judged = max(n - int(ctx["warmup"]), 1)
        parts = ["命中形态 %d 次（占可判定 bar 的 %.1f%%）"
                 % (sample_count, sample_count / float(judged) * 100.0)]
        for h in cfg["horizons"]:
            blk = horizons_out[str(h)]
            if blk["sufficient"]:
                parts.append(
                    "%d 日：收益率中位数 %+.2f%%（正收益 %.0f%%，"
                    "触及 +%.0f%% 目标 %.0f%%，最大回撤中位数 %.2f%%）"
                    % (h, blk["ret_p50"], blk["prob_positive"],
                       cfg["cost_target_pct"], blk["prob_touch_target"],
                       blk["maxdd_p50"]))
            else:
                parts.append("%d 日：有效样本仅 %d 个，样本不足，未给分位数与概率"
                             % (h, blk["n"]))
        conclusion = ("；".join(parts) +
                      "。以上是历史同形态样本的统计描述，不代表未来，也不构成投资建议。")

    if episodes and episodes < sample_count:
        warnings.append("命中样本集中在 %d 段连续行情里（%d 个样本），"
                        "样本之间高度重叠，统计独立性打折"
                        % (episodes, sample_count))

    method = (
        "形态：close < MA%d 且 close < MA%d + 当时获利盘 < %.1f%% + "
        "近 %d 日最高价回撤 > %.1f%%；"
        "筹码口径同 chip_distribution（三角分布 + 换手率衰减），一次向前递推，"
        "预热 %d 根 bar 不参与判定；所有判定只用当日及之前的数据，无未来函数。"
        "计数口径：连续多根 bar 同时命中时**每根各算一个样本**（不做去重），"
        "因此样本可能重叠、统计独立性打折（另给 episode_count 供参考）。"
        "收益口径：entry = 形态当日收盘，未来 N 个交易日按收盘价算收益率；"
        "最大回撤口径：从 entry 起算、用当日最低价的最大不利偏移，取正值报出；"
        "触及目标：未来 N 日内最高价 >= entry × (1 + %.1f%%)；"
        "分位数用线性插值（numpy percentile），概率为 0~100 的百分比。"
        % (cfg["ma_short"], cfg["ma_long"], cfg["max_profit_ratio"],
           cfg["lookback_high"], cfg["drop_pct"], int(ctx["warmup"]),
           cfg["cost_target_pct"])
    )

    caveats = [
        "样本不足时不给任何分位数与概率（宁可少给，也不给不可信的数）",
        "命中样本可能高度重叠（同一段下跌里连续多根 bar 都命中），统计独立性打折",
        "前复权口径：分红送权会把历史成本与形态整体平移，与不复权口径不同",
        "筹码分布是三角分布 + 换手率衰减的模型假设，不是真实持仓成本",
        "价格网格（步长与上下沿）由整段历史的价格范围决定，"
        "截断输入会轻微改变获利盘读数（筹码质量本身只用当日及之前的数据）",
        "最大回撤用当日最低价口径，不含冲击成本、滑点与停牌跳空",
        "只统计历史同形态的条件分布，不构成对未来的预测或投资建议",
    ]

    return {
        "ok": True,
        "code": code,
        "name": name,
        "pattern": _pattern_echo(cfg),
        "sample_count": sample_count,
        "episode_count": episodes,
        "sufficient": bool(sufficient),
        "conclusion": conclusion,
        "horizons": horizons_out,
        "samples": samples,
        "data": {
            "from": clean[0]["date"],
            "to": clean[-1]["date"],
            "bars": len(clean),
            "skipped": skipped,
            "turnover_missing": missing,
            "turned_missing": missing,   # 别名：兼容两种叫法
            "warmup_bars": int(ctx["warmup"]),
            "judged_bars": max(n - int(ctx["warmup"]), 0),
            "grid_levels": int(levels.size),
            "grid_step": step,
            "price_low": round(plo, 4),
            "price_high": round(phi, 4),
        },
        "method": method,
        "caveats": caveats,
        "warnings": warnings,
    }
