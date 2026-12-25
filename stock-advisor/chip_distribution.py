# -*- coding: utf-8 -*-
"""筹码分布（成本分布）计算层 —— 纯计算、零 IO、可离线测。

别人是怎么做「筹码价格分布区间」的
--------------------------------
筹码分布不是交易所给的官方数据，是**用成交量 + 换手率把「谁在什么价位买过」
反推出来**的一种统计模型。业界（通达信/东财/同花顺）口径基本一致，核心是三步：

1. **摊薄**：把每个交易日的成交量，按一个价格密度函数摊到当日
   [最低价, 最高价] 这条价带上。业界主流用**三角分布**（峰值在
   (最高+最低+收盘)/3，也有人用均价），比「均匀摊」更贴近日内成交的真实形状。
2. **衰减**：当日换手率 tr 意味着这一天有 tr 比例的流通盘换了手，于是
   **旧筹码整体乘 (1-tr) 衰减**，衰减掉的那部分由当日新成交的筹码接替
   （按第 1 步的三角密度放到对应价位）。
   公式：chips = chips * (1 - tr) + tr * 当日三角密度
3. **归一 + 读数**：把筹码归一到 1，然后读出
   · 获利比例  = 现价下方的筹码占比
   · 平均成本  = 筹码的加权平均价
   · 90%/70% 成本区间 = 筹码分位区间（通达信同款口径）
   · 集中度    = (区间上沿 - 区间下沿) / (区间上沿 + 区间下沿)，越小越集中
   · 筹码峰    = 密度局部极大值所在价位

本模块实现的就是这套口径，**自算而不是抄东财官方接口**：
官方口径不可解释、不可离线复现、且依赖外部接口可用性；自算口径透明、
能用离线断言钉死、还能和官方数交叉验证。

输入契约（重要，勿改）
----------------------
bars: [{date, high, low, close, turnover}, ...]，按日期升序
  · turnover = 当日换手率，**分数**（0.02 表示 2%），不是百分数。
    东财/腾讯的 f61 给的是百分数，由采集层负责 /100 —— 本层只认分数，
    避免「到底是不是百分数」这种静默口径错误。
  · turnover 缺失（None）= 换手率未知 → 该日按「无换手」处理（筹码不更新）
    并在 warnings 里点名；缺失超过 MISSING_TURNOVER_LIMIT 比例直接拒绝计算，
    **绝不拿 0 或中位数悄悄填**（没有证据 ≠ 没有证据，见 AGENTS.md 口径纪律）。

口径边界（写清楚，别让人误用）
------------------------------
· **前复权价**：日 K 来自腾讯/东财前复权序列，历史成本会被分红送权整体平移。
  这与「不复权」口径不同（同一只票两个口径能差几个百分点），页面/接口要写明。
· **三角分布是假设**：不是交易所逐笔成交的真实分布，密集区间是「概率密度」
  不是「真实持仓成本」，只能当参考区间用。
· **样本窗口内起始状态**：窗口第一天的筹码假设 100% 落在当天的价带上。
  因为按换手率衰减，约 100 个交易日后这一初始假设的残留 <1%，影响可忽略。
"""
from __future__ import annotations

import numpy as np

# 价格网格步长候选（从细到粗）。A 股最小变动 0.01 元，所以最细一档是 0.01。
STEP_TIERS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0)

DEFAULT_DAYS = 250          # 默认窗口：约一年交易日
MAX_LEVELS = 8000           # 价格网格上限（层数），防高价股把内存/耗时打爆
MIN_BARS = 30               # 少于这么多根 bar 不给结论（样本不足）
MISSING_TURNOVER_LIMIT = 0.2   # 缺换手率的 bar 占比超过 20% 就拒绝计算
CURVE_POINTS = 120          # 输出给前端画曲线的压缩点数
BAND_FLOOR = 0.3            # 筹码峰带宽：密度掉到峰值 30% 以下即出带

GRID_MAX_POINTS = 1500       # 输出给前端的完整价格网格点上限（画图 + 区间查询共用）
PRESSURE_STEPS = (1, 3, 5, 10, 20)   # 现价上方的抛压阶梯（百分比）
CORE_COVER = 0.6          # 有效成本中枢覆盖多少比例的筹码
MIN_FLOAT_SAMPLES = 30       # 反推流通股本所需的最少有效样本


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def pick_step(lo: float, hi: float, max_levels: int = MAX_LEVELS) -> float:
    """给价格区间挑一个「整档」的步长：细到够用，又不超层数上限。

    步长只从 STEP_TIERS 里取（0.01/0.05/0.1/...），不取 0.03 这种碎步长 ——
    输出里的价格要能被人直接当成「价位」看，碎步长会让人怀疑口径。
    """
    span = max(float(hi) - float(lo), 0.0)
    for s in STEP_TIERS:
        if span / s <= max_levels:
            return s
    return STEP_TIERS[-1]


def build_levels(lo: float, hi: float, step: float) -> np.ndarray:
    """价格网格（升序、格心）。覆盖 [lo, hi]，两端各取整到 step 的整数倍。"""
    lo = float(lo)
    hi = float(hi)
    step = float(step)
    start = np.floor(lo / step + 1e-9) * step
    end = np.ceil(hi / step - 1e-9) * step
    n = int(round((end - start) / step)) + 1
    if n < 1:
        n = 1
    return np.round(start + step * np.arange(n), 6)


def _tri_cdf(x: np.ndarray, l: float, m: float, h: float) -> np.ndarray:
    """三角分布 CDF（向量化）。节点 (l,0) / (m,峰值) / (h,0)，总面积为 1。

    退化保护：m 贴到 l 或 h 时（收盘价=最低价/最高价）改用单边三角形，
    否则分母为 0 → nan → 整天的筹码全丢。
    """
    x = np.asarray(x, dtype=float)
    out = np.zeros_like(x)
    if h <= l:
        return (x >= h).astype(float)
    span = h - l
    if m <= l + 1e-12:                 # 峰值在左端（收盘=最低价）
        out = np.where(x <= l, 0.0, np.where(x >= h, 1.0,
                                             1.0 - (h - x) ** 2 / (span ** 2)))
        return np.clip(out, 0.0, 1.0)
    if m >= h - 1e-12:                 # 峰值在右端（收盘=最高价）
        out = np.where(x <= l, 0.0, np.where(x >= h, 1.0,
                                             (x - l) ** 2 / (span ** 2)))
        return np.clip(out, 0.0, 1.0)
    out = np.where(x <= l, 0.0, np.where(x >= h, 1.0, np.where(
        x <= m,
        (x - l) ** 2 / ((m - l) * span),
        1.0 - (h - x) ** 2 / ((h - m) * span))))
    return np.clip(out, 0.0, 1.0)


def day_weights(low: float, high: float, close: float,
                levels: np.ndarray, step: float) -> np.ndarray:
    """当日成交量按三角密度摊到价格网格上，归一化成「概率分布」（和为 1）。

    每格取的是**该格在三角形下的精确面积**（CDF 差分），不是「格心密度值」——
    后者会让峰值格多拿一份质量（粗步长时误差明显）。
    """
    l = float(low)
    h = float(high)
    c = float(close)
    if h <= l:                         # 一字板 / 无波动：全堆在低价
        w = np.zeros_like(levels)
        w[int(np.argmin(np.abs(levels - l)))] = 1.0
        return w
    m = min(max((h + l + c) / 3.0, l), h)
    step = float(step)
    cdf_hi = _tri_cdf(levels + step / 2.0, l, m, h)
    cdf_lo = _tri_cdf(levels - step / 2.0, l, m, h)
    w = cdf_hi - cdf_lo
    w[w < 0] = 0.0
    total = float(w.sum())
    if total <= 0:                     # 极端情况兜底：全部堆在收盘价
        w = np.zeros_like(levels)
        w[int(np.argmin(np.abs(levels - c)))] = 1.0
        return w
    return w / total


# ---------------------------------------------------------------------------
# 主计算
# ---------------------------------------------------------------------------

def _quantile(cum: np.ndarray, levels: np.ndarray, q: float) -> float:
    """按累计筹码占比取分位价（线性插值）。"""
    target = float(q)
    if cum.size == 0:
        return float("nan")
    idx = int(np.searchsorted(cum, target, side="left"))
    if idx <= 0:
        return float(levels[0])
    if idx >= cum.size:
        return float(levels[-1])
    lo_c, hi_c = float(cum[idx - 1]), float(cum[idx])
    if hi_c <= lo_c:
        return float(levels[idx])
    w = (target - lo_c) / (hi_c - lo_c)
    return float(levels[idx - 1] + (levels[idx] - levels[idx - 1]) * w)


def _smooth(arr: np.ndarray) -> np.ndarray:
    """±1 格移动平均（削掉单格尖刺，让「筹码峰」是片区而不是某一格）。"""
    if arr.size < 3:
        return arr.astype(float)
    pad = np.concatenate(([arr[0]], arr, [arr[-1]]))
    return (pad[:-2] + pad[1:-1] + pad[2:]) / 3.0


def _find_peaks(smooth: np.ndarray, levels: np.ndarray,
                limit: int = 3) -> list:
    """局部极大值当筹码峰；太近的相邻峰合并（相距 <=2 格视为同一片）。"""
    n = smooth.size
    cand = []
    for i in range(1, n - 1):
        if smooth[i] > 0 and smooth[i] >= smooth[i - 1] and smooth[i] >= smooth[i + 1]:
            cand.append(i)
    cand.sort(key=lambda i: -smooth[i])
    picked: list = []
    for i in cand:
        if any(abs(i - j) <= 2 for j in picked):
            continue
        picked.append(i)
        if len(picked) >= limit:
            break
    picked.sort()
    out = []
    for i in picked:
        h = float(smooth[i])
        left = i
        while left > 0 and smooth[left] >= BAND_FLOOR * h:
            left -= 1
        right = i
        while right < n - 1 and smooth[right] >= BAND_FLOOR * h:
            right += 1
        out.append({"peak": float(levels[i]), "left": left, "right": right,
                    "height": h})
    return out


def _median(xs: list) -> float:
    """中位数（偶数个取中间两个的平均）。"""
    vals = sorted(float(x) for x in xs)
    n = len(vals)
    if n == 0:
        return float("nan")
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def infer_free_float(bars: list, min_samples: int = MIN_FLOAT_SAMPLES):
    """用「成交量 / 换手率」反推流通股本（股）。

    恒等式：换手率 = 当日成交量 / 流通股本  =>  流通股本 = 成交量 / 换手率。
    逐日算一遍取**中位数**：单日异常（解禁、大宗、脏数据）不会带偏整体。
    样本不足就返回 None —— 宁可不给绝对量，也不给一个编出来的数。

    bars 里的 volume_shares 必须是**股**（调用方负责把 A 股的「手」换算成股）。
    """
    vals = []
    for b in bars or []:
        vs = b.get("volume_shares")
        tr = b.get("turnover")
        try:
            vs = float(vs)
            tr = float(tr)
        except (TypeError, ValueError):
            continue
        if vs <= 0 or tr <= 0:
            continue
        vals.append(vs / tr)
    if len(vals) < min_samples:
        return None, ("可用样本 %d 根 < %d 根，不给流通股本推算值"
                      % (len(vals), min_samples))
    return _median(vals), None


def build_grid(levels: np.ndarray, chips: np.ndarray,
               max_points: int = GRID_MAX_POINTS) -> list:
    """完整价格网格（升序）：每点给该价位筹码占比 pct 与累计占比 cum。

    前端画横条图直接用它，区间查询也用它（cum 线性插值）。
    点数超上限时按**价格均匀**抽样（按序号均匀会把高价区抽稀），
    而且必须保持升序 —— cum 依赖顺序。
    """
    n = int(levels.size)
    if n == 0:
        return []
    if n <= max_points:
        idx = np.arange(n)
    else:
        idx = np.unique(np.linspace(0, n - 1, max_points).astype(int))
    cum = np.cumsum(chips)
    out = []
    for i in idx:
        out.append({"price": round(float(levels[i]), 4),
                    "pct": round(float(chips[i]) * 100.0, 6),
                    "cum": round(float(cum[i]) * 100.0, 6)})
    return out


def pressure_between(grid: list, low: float, high: float) -> dict:
    """区间 [low, high] 内压着多少筹码。

    占比 = cum(high) - cum(low)，cum 在网格上线性插值。
    区间均价用区间内各点的筹码占比加权（点密度不均时按占比加权更接近真实）。
    """
    pts = [g for g in (grid or []) if g.get("price") is not None]
    if not pts:
        return {"pct": 0.0, "avg_price": None,
                "cum_low": 0.0, "cum_high": 0.0}
    prices = np.array([float(g["price"]) for g in pts], dtype=float)
    cums = np.array([float(g.get("cum") or 0.0) for g in pts], dtype=float)
    lo = float(min(low, high))
    hi = float(max(low, high))
    cum_lo = float(np.interp(lo, prices, cums))
    cum_hi = float(np.interp(hi, prices, cums))
    pct = max(cum_hi - cum_lo, 0.0)
    mask = (prices >= lo) & (prices <= hi)
    if bool(mask.any()):
        p = prices[mask]
        w = np.array([float(pts[i].get("pct") or 0.0)
                      for i in np.where(mask)[0]], dtype=float)
        tot = float(w.sum())
        avg = float((p * w).sum() / tot) if tot > 0 else float((p[0] + p[-1]) / 2.0)
    else:
        avg = (lo + hi) / 2.0
    return {"pct": round(pct, 4),
            "avg_price": round(avg, 4),
            "cum_low": round(cum_lo, 4), "cum_high": round(cum_hi)}


def _narrowest_core(levels: np.ndarray, chips: np.ndarray,
                    cover: float = CORE_COVER) -> dict | None:
    """最窄的**连续**价格带，覆盖 ≥ cover 比例的筹码（"有效成本中枢"）。

    为什么不能拿 90% 分位区间当成本区间（用户 2026-12-26 当面指出：
    「90% 成本区间 5.75~9.19 这个不是说了等于白说」）：
    分位区间是**从两端按分位切**的，长区间票上会被稀疏的"灰烬筹码"
    （低换手日残留、摊得很薄的那部分）把两端拉出去，报出来又宽又没信息量。
    真正有指导意义的是「筹码实际堆在哪一段」—— 密集区 + 支撑压力位。
    这里给的是**连续**区间：覆盖 cover 比例筹码的最窄价格段。
    """
    n = int(levels.size)
    if n == 0:
        return None
    cum = np.cumsum(chips)
    best = None
    j = 0
    for i in range(n):
        if j < i:
            j = i
        base = float(cum[i - 1]) if i > 0 else 0.0
        while j < n and (float(cum[j]) - base) < cover:
            j += 1
        if j >= n:
            break
        width = float(levels[j]) - float(levels[i])
        if best is None or width < best[0]:
            best = (width, float(levels[i]), float(levels[j]),
                    float(cum[j]) - base)
    if best is None:
        return None
    width, lo, hi, mass = best
    return {"low": round(lo, 4), "high": round(hi, 4),
            "width": round(width, 4),
            "width_pct": round(width / lo * 100.0, 2) if lo > 0 else None,
            "cover_pct": round(mass * 100.0, 2)}


def compute_chip_distribution(bars: list, *, code: str = "", name: str = "",
                              max_levels: int = MAX_LEVELS,
                              curve_points: int = CURVE_POINTS,
                              price: float | None = None) -> dict:
    """核心计算：bars → 筹码分布读数。

    返回 {"ok": True, ...} 或 {"ok": False, "error": "..."}。
    **不做任何 IO、不联网、不碰数据库**（便于离线断言钉死口径）。
    """
    clean = []
    for b in (bars or []):
        if not isinstance(b, dict):
            continue
        try:
            hi = float(b.get("high"))
            lo = float(b.get("low"))
            cl = float(b.get("close"))
        except (TypeError, ValueError):
            continue
        if not (hi > 0 and lo > 0 and cl > 0):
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
        vs = b.get("volume_shares")
        try:
            vs = float(vs) if vs is not None else None
        except (TypeError, ValueError):
            vs = None
        clean.append({"date": str(b.get("date") or b.get("trade_date") or ""),
                      "high": hi, "low": lo, "close": cl, "turnover": tr,
                      "volume_shares": vs})
    clean.sort(key=lambda x: x["date"])
    if len(clean) < MIN_BARS:
        return {"ok": False,
                "error": "样本不足：只有 %d 根日 K（至少要 %d 根），算不出可信的筹码分布"
                         % (len(clean), MIN_BARS)}

    missing = [b for b in clean if b["turnover"] is None]
    miss_ratio = len(missing) / float(len(clean))
    warnings: list = []
    if miss_ratio > MISSING_TURNOVER_LIMIT:
        return {"ok": False,
                "error": "换手率缺失 %d/%d 根（%.0f%%，超过 %d%% 上限），"
                         "衰减模型不成立，拒绝计算"
                         % (len(missing), len(clean), miss_ratio * 100,
                            int(MISSING_TURNOVER_LIMIT * 100))}
    if missing:
        warnings.append("有 %d 根日 K 缺换手率（按无换手处理，筹码不更新）"
                        % len(missing))

    capped = 0
    for b in clean:
        if b["turnover"] is None:
            b["turnover"] = 0.0
            continue
        if b["turnover"] < 0:
            b["turnover"] = 0.0
        if b["turnover"] > 1.0:
            b["turnover"] = 1.0
            capped += 1
    if capped:
        warnings.append("%d 根日 K 的换手率超过 100%%，已按 100%% 封顶" % capped)

    lo = min(b["low"] for b in clean)
    hi = max(b["high"] for b in clean)
    step = pick_step(lo, hi, max_levels)
    levels = build_levels(lo, hi, step)
    if levels.size < 2:
        # 全程同价（合成数据/长期停牌）→ 网格只剩一层，插值与分位都失去意义。
        # 把区间撑开一格重建，而不是直接报错或让插值静默退化。
        levels = build_levels(lo - step, hi + step, step)
    if levels.size < 2:
        return {"ok": False, "error": "价格区间异常（%.4f~%.4f），无法建网格" % (lo, hi)}

    chips = day_weights(clean[0]["low"], clean[0]["high"], clean[0]["close"],
                        levels, step)
    for b in clean[1:]:
        tr = b["turnover"]
        w = day_weights(b["low"], b["high"], b["close"], levels, step)
        chips = chips * (1.0 - tr) + tr * w
    total = float(chips.sum())
    if total <= 0:
        return {"ok": False, "error": "筹码分布退化为 0（网格或换手率异常）"}
    chips = chips / total

    cum = np.cumsum(chips)
    last_close = float(clean[-1]["close"])
    # 现价可以由调用方传实时价（盘中也能答）；不给就用最后一根收盘。
    cur_price = float(price) if price else last_close
    profit_ratio = float(np.interp(cur_price, levels, cum)) * 100.0
    avg_cost = float((levels * chips).sum())
    p05 = _quantile(cum, levels, 0.05)
    p15 = _quantile(cum, levels, 0.15)
    p85 = _quantile(cum, levels, 0.85)
    p95 = _quantile(cum, levels, 0.95)
    conc90 = (p95 - p05) / (p95 + p05) if (p95 + p05) > 0 else None
    conc70 = (p85 - p15) / (p85 + p15) if (p85 + p15) > 0 else None

    smooth = _smooth(chips)
    peaks = _find_peaks(smooth, levels)
    # 密集区先按占比排序，再把**重叠**的区间并成一段。
    # 不合并会出现这种输出：茅台三个峰分别在 1296/1304/1376，带宽互相套在一起，
    # 第一条就占 90.89%，另外两条是它的子集 —— 看着像三个密集区，其实是一大片。
    raw_bands = []
    for pk in peaks:
        raw_bands.append({"left": pk["left"], "right": pk["right"],
                           "peak": pk["peak"],
                           "mass": float(chips[pk["left"]:pk["right"] + 1].sum())})
    raw_bands.sort(key=lambda b: -b["mass"])
    merged = []
    for b in raw_bands:
        hit = None
        for m in merged:
            if b["left"] <= m["right"] and m["left"] <= b["right"]:
                hit = m
                break
        if hit is None:
            merged.append({"left": b["left"], "right": b["right"], "peak": b["peak"]})
        else:
            hit["left"] = min(hit["left"], b["left"])
            hit["right"] = max(hit["right"], b["right"])
    band_rows = []
    for m in merged:
        band_rows.append({"low": float(levels[m["left"]]),
                          "high": float(levels[m["right"]]),
                          "peak": m["peak"],
                          "pct": float(chips[m["left"]:m["right"] + 1].sum()) * 100.0})
    band_rows.sort(key=lambda b: -b["pct"])

    below = [b for b in band_rows if b["high"] < cur_price]
    above = [b for b in band_rows if b["low"] > cur_price]
    support = below[0] if below else None
    resistance = above[0] if above else None

    # ---- 可执行口径（2026-12-26 用户当面指出「90% 成本区间等于白说」）----
    # 宽分位区间降级为参考；真正给结论的是：有效成本中枢 + 密集区分档 + 一句话形态。
    core = _narrowest_core(levels, chips, CORE_COVER)
    profit_zones = []      # 现价下方的密集区 = 获利盘堆积处
    trapped_zones = []     # 现价上方的密集区 = 套牢盘 / 抛压处
    cross_zones = []       # 现价正落在里面的密集区 = 成本重心
    for b in band_rows:
        row = {"low": round(b["low"], 4), "high": round(b["high"], 4),
               "peak": round(b["peak"], 4), "pct": round(b["pct"], 2)}
        if b["high"] < cur_price:
            profit_zones.append(row)
        elif b["low"] > cur_price:
            trapped_zones.append(row)
        else:
            cross_zones.append(row)
    # 最近的支撑/压力 = 离现价最近的那一片（占比最大的那片不一定最近）
    nearest_support = (max(profit_zones, key=lambda z: z["high"])
                       if profit_zones else None)
    nearest_resistance = (min(trapped_zones, key=lambda z: z["low"])
                         if trapped_zones else None)
    vs_avg = ((cur_price - avg_cost) / avg_cost * 100.0) if avg_cost else None
    if profit_ratio >= 60:
        side = "获利盘主导"
    elif profit_ratio <= 25:
        side = "套牢盘主导"
    else:
        side = "获利盘与套牢盘接近均衡"
    if conc90 is None:
        disp = "集中度未知"
    elif conc90 < 0.15:
        disp = "筹码高度集中"
    elif conc90 < 0.30:
        disp = "筹码中等集中"
    else:
        disp = "筹码偏分散"
    _bits = ["现价 %.2f，获利盘 %.0f%%（%s）"
             % (cur_price, profit_ratio, side)]
    if vs_avg is not None:
        _bits.append("平均成本 %.2f（现价偏离 %+.1f%%）"
                     % (avg_cost, vs_avg))
    if nearest_resistance:
        _bits.append("上方第一压力区 %.2f~%.2f（%.0f%% 筹码）"
                     % (nearest_resistance["low"], nearest_resistance["high"],
                        nearest_resistance["pct"]))
    if nearest_support:
        _bits.append("下方最近支撑区 %.2f~%.2f（%.0f%%）"
                     % (nearest_support["low"], nearest_support["high"],
                        nearest_support["pct"]))
    if cross_zones:
        _bits.append("现价处在 %.2f~%.2f 这片成本重心里（%.0f%%）"
                     % (cross_zones[0]["low"], cross_zones[0]["high"],
                        cross_zones[0]["pct"]))
    _bits.append(disp)
    shape = "；".join(_bits)

    # ---- 完整网格 / 套牢盘 / 抛压阶梯（用户问「某价位区间压着多少」） ----
    grid = build_grid(levels, chips)
    float_shares, float_note = infer_free_float(clean)
    if float_note:
        warnings.append(float_note)

    def _abs_amount(leg: dict) -> dict:
        """把筹码占比换算成股数/市值（没流通股本就明确给 None，不编数）。"""
        if float_shares is None:
            return {"shares": None, "amount": None}
        sh = float_shares * float(leg.get("pct") or 0.0) / 100.0
        amt = sh * float(leg["avg_price"]) if leg.get("avg_price") else None
        return {"shares": round(sh, 0), "amount": round(amt, 2) if amt else None}

    overhead_leg = pressure_between(grid, cur_price, float(levels[-1]))
    below_leg = pressure_between(grid, float(levels[0]), cur_price)
    overhead_row = {"pct": overhead_leg["pct"], "avg_price": overhead_leg["avg_price"]}
    overhead_row.update(_abs_amount(overhead_leg))
    below_row = {"pct": below_leg["pct"], "avg_price": below_leg["avg_price"]}
    below_row.update(_abs_amount(below_leg))

    pressure_steps = []
    for step in PRESSURE_STEPS:
        hi_p = cur_price * (1.0 + step / 100.0)
        leg = pressure_between(grid, cur_price, hi_p)
        row = {"up_pct": step, "low": round(cur_price, 4), "high": round(hi_p, 4),
               "pct": leg["pct"], "avg_price": leg["avg_price"]}
        row.update(_abs_amount(leg))
        pressure_steps.append(row)

    curve = []
    if curve_points and curve_points > 2:
        xs = np.linspace(float(levels[0]), float(levels[-1]), int(curve_points))
        ys = np.interp(xs, levels, chips) * 100.0
        curve = [{"price": round(float(a), 4), "pct": round(float(b), 4)}
                 for a, b in zip(xs, ys)]

    return {
        "ok": True,
        "code": code, "name": name,
        "price": round(cur_price, 4),
        "last_close": round(last_close, 4),
        "profit_ratio": round(profit_ratio, 2),
        "avg_cost": round(avg_cost, 4),
        "cost_90": [round(p05, 4), round(p95, 4)],
        "cost_70": [round(p15, 4), round(p85, 4)],
        # 有效成本中枢：覆盖 60% 筹码的**最窄连续**区间（比宽分位区间有用）
        "cost_core": core,
        "price_vs_avg_pct": (round(vs_avg, 2) if vs_avg is not None else None),
        "concentration_90": round(conc90, 4) if conc90 is not None else None,
        "concentration_70": round(conc70, 4) if conc70 is not None else None,
        "peaks": [{"price": round(b["peak"], 4), "pct": round(b["pct"], 2)}
                  for b in band_rows],
        "bands": [{"low": round(b["low"], 4), "high": round(b["high"], 4),
                   "peak": round(b["peak"], 4), "pct": round(b["pct"], 2)}
                  for b in band_rows],
        "chip_support": support,
        "chip_resistance": resistance,
        "nearest_support": nearest_support,
        "nearest_resistance": nearest_resistance,
        "profit_zones": profit_zones,
        "trapped_zones": trapped_zones,
        "cross_zones": cross_zones,
        "shape": shape,
        "grid": grid,
        "free_float": (round(float_shares, 0) if float_shares else None),
        "overhead": overhead_row,
        "below": below_row,
        "pressure_steps": pressure_steps,
        "curve": curve,
        "data": {"from": clean[0]["date"], "to": clean[-1]["date"],
                 "bars": len(clean),
                 "turnover_missing": len(missing),
                 "price_low": round(lo, 4), "price_high": round(hi, 4),
                 "grid_levels": int(levels.size), "grid_step": step},
        "method": ("三角分布 + 换手率衰减（自算）；前复权价；窗口 %d 根日 K；"
                   "峰值在 (最高+最低+收盘)/3" % len(clean)),
        "caveats": [
            "前复权口径：分红送权会把历史成本整体平移，与不复权口径不同",
            "三角分布是模型假设，密集区是概率密度不是真实持仓成本",
            "换手率来自腾讯/东财日 K f61，非交易所逐笔成交还原",
            "cost_90/cost_70 是**分位**口径，长区间票上会被稀疏尾部拉宽"
            "（参考意义有限）；有指导意义的是 cost_core 与 profit_zones/trapped_zones",
        ],
        "warnings": warnings,
    }
