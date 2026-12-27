# -*- coding: utf-8 -*-
"""选股建议留痕 + 事后评估 + 分项有效性报告（2026-12-28，用户「按照自闭环补充一下」）。

## 为什么要有这个模块

`stock_picker` 的 buy/watch/avoid 是**每次现场算、算完就没了**（`/api/stock-picker/scan`
是 GET、只读、不落库）⇒ 系统永远回答不了「**这套建议到底准不准**」：

* 页面上那个回测胜率验证的是「60 日动量 + 截面低 PE」规则，**不是**实际打分的
  五分项规则（evidence/policy/sector/fundamental/technical）—— 数字与建议之间
  没有因果链；
* 没有建议快照 ⇒ 事后既算不出「建议胜率」，也算不出「哪个分项真的有用」。

本模块补的就是这条链的**前半段**（留痕 + 事后评估 + 报告）。
🔴 **不做自动调权**：权重仍由用户手动改。理由写在报告里 —— 样本外没验证过就自动
改权重，等于拿历史噪声调参，而这条链会直接影响实盘建议。

## 三条纪律

1. **评估只用建议日之后的数据**，且**只用收盘价**（与回测同口径）。
   建议日收盘价取库里的日 K，不用留痕时的实时报价 —— 实时价会漂，重算就对不上。
2. **缺数据不猜**：基准取不到 ⇒ alpha 留 NULL（不是 0）；未来交易日不够 ⇒
   该 horizon 标 `pending`，**不写一行结果**（写了就等于用「还没发生的未来」充数）。
3. **只写自己的两张表**：`sa_picker_advice` / `sa_picker_outcome`。
   绝不碰 `sa_trades`、持仓、现金 —— 建议 ≠ 下单。

## 成本口径（用户 2026-12-28 裁决：按市场规则自动估算，不改 sa_trades）

实盘统计全线不含佣金/印花税，评估出来的胜率会系统性偏乐观。这里按市场分别扣
**双边**成本（买一次 + 卖一次），默认值写在 `DEFAULT_COST_BPS`：

| 市场 | 买入 | 卖出 | 依据 |
|---|---|---|---|
| A 股 | 3 bps | 8 bps | 佣金（万 2.5 量级）+ 过户费；卖出另加印花税 |
| 港股 | 13 bps | 13 bps | 印花税买卖双边 + 交易费/征费/结算费/佣金 |

🔴 **这是估算默认值，不是你券商的真实费率** —— 最低佣金（5 元 / 50 港元）没有建模，
小额仓位会被低估成本。要改就在 `config.yaml` 的 `picker_advice.cost_bps` 里覆盖。

## 本模块不 import app

app 一 import 就连库建表 + 起守护线程（实测 46~80 秒）。DB 连接与基准序列由调用方
传入（`bench_series(market) -> {date: close}`），所以本模块**不联网**，可离线单测。
"""

from __future__ import annotations

import json
import math

# ---------------------------------------------------------------------------
# 表结构（幂等；由 app.init_db 拼接执行，每条语句前有 lock_timeout 保护）
# ---------------------------------------------------------------------------

DDL = """
-- 选股建议留痕（2026-12-28）：每天把 stock_picker 的判定原样落盘。
-- 没有这张表，「建议胜率」在数学上就不存在 —— 建议算完就没了。
CREATE TABLE IF NOT EXISTS sa_picker_advice (
    id          BIGSERIAL PRIMARY KEY,
    as_of       DATE NOT NULL,                 -- 建议日（扫描日）
    code        VARCHAR(8) NOT NULL,
    name        VARCHAR(64) NOT NULL DEFAULT '',
    market      VARCHAR(4) NOT NULL DEFAULT 'a',   -- a | hk
    action      VARCHAR(16) NOT NULL,          -- buy | watch | avoid
    score       NUMERIC(8,2),                  -- 总分（combine 的 total）
    confidence  NUMERIC(6,3),                  -- 置信度（有真实数据的权重占比）
    price       NUMERIC(12,4),                 -- 留痕时的实时价（仅供参考，评估不用）
    held        BOOLEAN NOT NULL DEFAULT FALSE,
    comps       JSONB NOT NULL DEFAULT '{}'::jsonb,  -- 各分项 {key:{score,weight,status,detail}}
    gates       JSONB NOT NULL DEFAULT '[]'::jsonb,
    reasons     JSONB NOT NULL DEFAULT '[]'::jsonb,
    why         TEXT NOT NULL DEFAULT '',      -- action_text + reasons，人话
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_picker_advice_day_code
    ON sa_picker_advice (as_of, code);
CREATE INDEX IF NOT EXISTS idx_picker_advice_action
    ON sa_picker_advice (action, market, as_of);

-- 建议的事后结果（2026-12-28）：一条建议 × 一个 horizon 一行。
-- 🔴 只在「未来交易日够数」时才写；不够就留空，下次再算（幂等，可重算）。
CREATE TABLE IF NOT EXISTS sa_picker_outcome (
    advice_id   BIGINT NOT NULL REFERENCES sa_picker_advice(id) ON DELETE CASCADE,
    horizon     INT NOT NULL,                  -- T+N 个交易日
    code        VARCHAR(8) NOT NULL,
    as_of       DATE NOT NULL,
    entry_date  DATE NOT NULL,                 -- 实际入场日（建议日当天或其后第一个交易日）
    exit_date   DATE NOT NULL,                 -- 第 N 个交易日的日期
    px_in       NUMERIC(12,4) NOT NULL,
    px_out      NUMERIC(12,4) NOT NULL,
    bench_in    NUMERIC(12,4),
    bench_out   NUMERIC(12,4),
    gross_pct   NUMERIC(10,4) NOT NULL,        -- 毛收益 %
    cost_pct    NUMERIC(10,4) NOT NULL,        -- 双边成本 %
    net_pct     NUMERIC(10,4) NOT NULL,        -- 扣成本后的净收益 %
    bench_pct   NUMERIC(10,4),                 -- 基准同期涨跌 %（取不到 = NULL）
    alpha_pct   NUMERIC(10,4),                 -- net - bench（取不到 = NULL）
    win         BOOLEAN NOT NULL,              -- net_pct > 0
    evaluated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (advice_id, horizon)
);
CREATE INDEX IF NOT EXISTS idx_picker_outcome_horizon
    ON sa_picker_outcome (horizon, as_of);
"""

# ---------------------------------------------------------------------------
# 默认参数（真值在 config.yaml 的 picker_advice 段）
# ---------------------------------------------------------------------------

DEFAULTS = {
    "enabled": True,
    # 评估的持有期（交易日）。T+5/10/20 覆盖「短线到一个月」的判断周期。
    "horizons": [5, 10, 20],
    # 双边成本（bps）。见模块 docstring 的口径说明 —— **估算值，可在配置里覆盖**。
    "cost_bps": {
        "a": {"buy": 3.0, "sell": 8.0},
        "hk": {"buy": 13.0, "sell": 13.0},
    },
    # 报告里「样本不足」的门槛。不足时仍给 Wilson 区间，但明确标注。
    "min_samples": 30,
    # 单次评估最多处理多少条（防一次跑太久）
    "max_eval": 2000,
}

KLINE_TABLE = {"a": "sa_market_kline", "hk": "sa_hk_kline"}


def conf_of(raw: dict | None = None) -> dict:
    """配置合并：顶层浅覆盖；cost_bps 做一层深合并（缺一边不塌成 0）。"""
    c = json.loads(json.dumps(DEFAULTS))
    raw = raw or {}
    for k, v in raw.items():
        if k == "cost_bps" and isinstance(v, dict):
            for mk, sides in v.items():
                if not isinstance(sides, dict):
                    continue
                cur = c["cost_bps"].setdefault(str(mk), {"buy": 0.0, "sell": 0.0})
                for sk in ("buy", "sell"):
                    if sides.get(sk) is not None:
                        cur[sk] = float(sides[sk])
        elif k == "horizons":
            # 配置页写的是逗号串（config_schema 里类型是 str），也接受列表
            if isinstance(v, str):
                v = [x.strip() for x in v.replace("，", ",").split(",")]
            c[k] = [int(x) for x in v if str(x).isdigit() and int(x) > 0] or list(DEFAULTS["horizons"])
        else:
            c[k] = v
    return c


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def market_of(code: str) -> str:
    """市场归属：5 位 = 港股，其余 = A 股（与 app._market_of / stock_picker._market_of 同口径）。"""
    return "hk" if len(str(code or "")) == 5 else "a"


def _num(v, default=None):
    try:
        if v is None or isinstance(v, bool):
            return default
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _d10(v) -> str:
    return str(v or "")[:10]


def cost_pct(market: str, conf: dict | None = None) -> float:
    """该市场「买一次 + 卖一次」的总成本（百分比）。"""
    c = conf_of(conf)
    sides = (c.get("cost_bps") or {}).get(market) or {}
    return (float(sides.get("buy") or 0.0) + float(sides.get("sell") or 0.0)) / 100.0


def wilson(wins: int, n: int, z: float = 1.96):
    """Wilson 置信区间（百分比）。n=0 -> (None, None)。

    为什么需要它：30 笔样本的胜率 95% 区间宽度约 ±17 个点。只给一个点估计会让人
    以为「52% 就是 52%」。区间是给人判断「这个数字能不能信」用的。
    """
    if n <= 0:
        return (None, None)
    p = wins / float(n)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n) / denom
    return (round(max(0.0, center - half) * 100, 2), round(min(1.0, center + half) * 100, 2))


def _ranks(vals: list) -> list:
    """平均秩（并列取均值）—— Spearman 要用。"""
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    out = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            out[order[k]] = avg
        i = j + 1
    return out


def spearman(xs: list, ys: list):
    """秩相关。样本 <3 或某一侧无变异 -> None（不编数字）。"""
    n = len(xs)
    if n < 3 or len(ys) != n:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx <= 0 or syy <= 0:
        return None
    return round(sxy / math.sqrt(sxx * syy), 4)


# ---------------------------------------------------------------------------
# ① 建议留痕
# ---------------------------------------------------------------------------

def advice_rows(items: list, conf: dict | None = None) -> list:
    """把 stock_picker 的候选条目压成落库行（纯函数，好离线测）。

    🔴 刻意保留**全部分项**（含 missing 的）：事后要回答「哪个分项真的有用」，
    缺分项的那批样本恰恰是对照组，丢了就没法比。
    """
    out = []
    for it in items or []:
        code = str(it.get("code") or "").strip()
        if not code:
            continue
        action = str(it.get("action") or "").strip().lower()
        if action not in ("buy", "watch", "avoid"):
            continue
        comps = {}
        for key, c in (it.get("components") or {}).items():
            if not isinstance(c, dict):
                continue
            comps[str(key)] = {
                "score": _num(c.get("score")),
                "weight": _num(c.get("weight"), 0.0),
                "status": str(c.get("status") or ""),
                "detail": str(c.get("detail") or "")[:400],
            }
        reasons = [str(x) for x in (it.get("reasons") or [])]
        why = "；".join([str(it.get("action_text") or "")] + reasons).strip("；")
        out.append({
            "code": code,
            "name": str(it.get("name") or "")[:64],
            "market": market_of(code),
            "action": action,
            "score": _num(it.get("total")),
            "confidence": _num(it.get("confidence")),
            "price": _num(it.get("price")),
            "held": bool(it.get("held")),
            "comps": comps,
            "gates": it.get("gates") or [],
            "reasons": reasons,
            "why": why[:2000],
        })
    return out


def record_advice(conn, as_of: str, items: list, conf: dict | None = None) -> dict:
    """把一批建议落库（幂等：同一天同一只票重跑会覆盖，不会长出重复行）。

    返回 {"as_of","n_written","n_buy","n_watch","n_avoid"}。
    """
    as_of = _d10(as_of)
    if not as_of:
        return {"ok": False, "error": "as_of 为空"}
    rows = advice_rows(items, conf)
    n = 0
    with conn.cursor() as cur:
        for r in rows:
            cur.execute(
                "INSERT INTO sa_picker_advice "
                "  (as_of, code, name, market, action, score, confidence, price, held,"
                "   comps, gates, reasons, why, updated_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s, now()) "
                "ON CONFLICT (as_of, code) DO UPDATE SET "
                "  name=EXCLUDED.name, market=EXCLUDED.market, action=EXCLUDED.action,"
                "  score=EXCLUDED.score, confidence=EXCLUDED.confidence, price=EXCLUDED.price,"
                "  held=EXCLUDED.held, comps=EXCLUDED.comps, gates=EXCLUDED.gates,"
                "  reasons=EXCLUDED.reasons, why=EXCLUDED.why, updated_at=now()",
                (as_of, r["code"], r["name"], r["market"], r["action"], r["score"],
                 r["confidence"], r["price"], r["held"],
                 json.dumps(r["comps"], ensure_ascii=False),
                 json.dumps(r["gates"], ensure_ascii=False, default=str),
                 json.dumps(r["reasons"], ensure_ascii=False),
                 r["why"]))
            n += 1
    conn.commit()
    return {
        "ok": True, "as_of": as_of, "n_written": n,
        "n_buy": sum(1 for r in rows if r["action"] == "buy"),
        "n_watch": sum(1 for r in rows if r["action"] == "watch"),
        "n_avoid": sum(1 for r in rows if r["action"] == "avoid"),
    }


# ---------------------------------------------------------------------------
# ② 事后评估
# ---------------------------------------------------------------------------

def _series_for(conn, code: str, market: str, since: str) -> list:
    """该票 since 之后的 (日期, 收盘价) 升序列表。表不存在/出错 -> []。"""
    table = KLINE_TABLE.get(market) or KLINE_TABLE["a"]
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT trade_date, close FROM %s "
                        "WHERE code = %%s AND trade_date >= %%s AND close IS NOT NULL "
                        "ORDER BY trade_date" % table, (code, since))
            return [(_d10(d), float(c)) for d, c in (cur.fetchall() or []) if c is not None]
    except Exception:                                  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:                              # noqa: BLE001
            pass
        return []


def _bench_at(series: dict, day: str):
    """基准在 day 的收盘价；取不到就退到 day 之前最近的一天（停牌/假期）。"""
    if not series:
        return None
    if day in series:
        return series[day]
    earlier = [d for d in series if d <= day]
    return series[max(earlier)] if earlier else None


def evaluate(conn, bench_series=None, conf: dict | None = None, limit: int | None = None) -> dict:
    """对已到期的建议算 T+N 结果并落库。

    bench_series: callable(market) -> {date: close}；取不到就传 None ⇒ alpha 留 NULL。

    🔴 只有「未来交易日够数」才写结果；不够就跳过（下次再来），绝不写半截。
    """
    c = conf_of(conf)
    horizons = [int(h) for h in (c.get("horizons") or []) if int(h) > 0]
    max_eval = int(limit or c.get("max_eval") or 2000)
    bench_cache: dict = {}

    def bench(market: str):
        if market not in bench_cache:
            try:
                bench_cache[market] = dict(bench_series(market) or {}) if bench_series else {}
            except Exception:                          # noqa: BLE001
                bench_cache[market] = {}
        return bench_cache[market]

    done = pending = skipped = 0
    # 带出每条建议**已有**的 horizon，Python 侧判断还缺哪些。
    # 🔴 不能只按「最大 horizon 是否存在」筛：那样「长周期算过、短周期当时缺数据」
    #    的建议永远补不上（2026-12-28 自查发现）。
    with conn.cursor() as cur:
        cur.execute(
            "SELECT a.id, a.as_of, a.code, a.market, "
            "       COALESCE((SELECT array_agg(o.horizon) FROM sa_picker_outcome o "
            "                 WHERE o.advice_id = a.id), '{}') "
            "FROM sa_picker_advice a ORDER BY a.as_of DESC LIMIT %s", (max_eval,))
        rows = cur.fetchall() or []

    complete = 0
    for row in rows:
        aid, as_of, code, market = row[0], row[1], row[2], row[3]
        have = set()
        try:
            have = {int(x) for x in (row[4] or [])}
        except Exception:                              # noqa: BLE001
            have = set()
        need = [h for h in horizons if h not in have]
        if not need:
            complete += 1
            continue
        as_of = _d10(as_of)
        code = str(code)
        market = str(market or market_of(code))
        ser = _series_for(conn, code, market, as_of)
        if not ser:
            skipped += 1          # 库里压根没有这只票的日K（真缺数据）
            continue
        # 只有 1 根（= 建议日当天）⇒ 还没到 T+N，不是「缺价」。
        # 🔴 这两件事必须分开报：混在一起的话，日志里天天 n_skipped_no_price=121，
        #    看的人会以为数据源坏了，其实只是「未来交易日还没到」。
        entry_date, px_in = ser[0]
        bs = bench(market)
        b_in = _bench_at(bs, entry_date)
        for h in need:
            if len(ser) <= h:                          # 未来交易日不够 -> 留待下次
                pending += 1
                continue
            exit_date, px_out = ser[h]
            gross = (px_out / px_in - 1.0) * 100.0
            cost = cost_pct(market, c)
            net = gross - cost
            b_out = _bench_at(bs, exit_date)
            bench_pct = ((b_out / b_in - 1.0) * 100.0) if (b_in and b_out and b_in > 0) else None
            alpha = (net - bench_pct) if bench_pct is not None else None
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sa_picker_outcome "
                    "  (advice_id, horizon, code, as_of, entry_date, exit_date, px_in, px_out,"
                    "   bench_in, bench_out, gross_pct, cost_pct, net_pct, bench_pct, alpha_pct,"
                    "   win, evaluated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now()) "
                    "ON CONFLICT (advice_id, horizon) DO UPDATE SET "
                    "  entry_date=EXCLUDED.entry_date, exit_date=EXCLUDED.exit_date,"
                    "  px_in=EXCLUDED.px_in, px_out=EXCLUDED.px_out,"
                    "  bench_in=EXCLUDED.bench_in, bench_out=EXCLUDED.bench_out,"
                    "  gross_pct=EXCLUDED.gross_pct, cost_pct=EXCLUDED.cost_pct,"
                    "  net_pct=EXCLUDED.net_pct, bench_pct=EXCLUDED.bench_pct,"
                    "  alpha_pct=EXCLUDED.alpha_pct, win=EXCLUDED.win, evaluated_at=now()",
                    (aid, h, code, as_of, entry_date, exit_date, px_in, px_out,
                     b_in, b_out, round(gross, 4), round(cost, 4), round(net, 4),
                     round(bench_pct, 4) if bench_pct is not None else None,
                     round(alpha, 4) if alpha is not None else None,
                     bool(net > 0)))
            done += 1
    conn.commit()
    return {"ok": True, "n_scanned": len(rows), "n_written": done,
            "n_pending": pending, "n_skipped_no_price": skipped,
            "n_already_complete": complete, "horizons": horizons}


# ---------------------------------------------------------------------------
# ③ 统计与报告（只读）
# ---------------------------------------------------------------------------

def _group_stats(rows: list, conf: dict | None = None) -> dict:
    """把一组 (action, net_pct, alpha_pct) 压成统计。

    胜负口径按建议方向定：
      · buy  —— 净收益 > 0 算赢；
      · avoid —— 净收益 < 0 算「躲对了」（方向正确）；
      · watch —— 不判胜负，只报平均收益（观望本来就没有方向）。
    """
    c = conf_of(conf)
    min_n = int(c.get("min_samples") or 30)
    by: dict = {}
    for action, net, alpha in rows:
        by.setdefault(action, []).append((net, alpha))
    out = {}
    for action, vals in sorted(by.items()):
        nets = [v[0] for v in vals if v[0] is not None]
        alphas = [v[1] for v in vals if v[1] is not None]
        n = len(nets)
        if action == "buy":
            wins = sum(1 for x in nets if x > 0)
            verdict = "净收益>0 算赢"
        elif action == "avoid":
            wins = sum(1 for x in nets if x < 0)
            verdict = "净收益<0 算「躲对了」"
        else:
            wins = None
            verdict = "观望不判胜负，只看平均收益"
        lo, hi = wilson(wins, n) if wins is not None else (None, None)
        out[action] = {
            "n": n,
            "n_alpha": len(alphas),
            "avg_net_pct": round(sum(nets) / n, 3) if n else None,
            "avg_alpha_pct": round(sum(alphas) / len(alphas), 3) if alphas else None,
            "wins": wins,
            "win_rate": round(wins / float(n) * 100, 2) if (wins is not None and n) else None,
            "ci95": [lo, hi] if lo is not None else None,
            "verdict": verdict,
            "sufficient": bool(n >= min_n),
            "note": ("样本不足 %d 笔，区间很宽，别当结论" % min_n) if n < min_n else "",
        }
    return out


def stats(conn, conf: dict | None = None, days: int = 0) -> dict:
    """建议胜率：按 horizon × (全市场 / 分市场) × action 分组。"""
    c = conf_of(conf)
    where = ""
    args: list = []
    if days and int(days) > 0:
        where = " WHERE a.as_of >= (CURRENT_DATE - %s)"
        args = [int(days)]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT o.horizon, a.market, a.action, o.net_pct, o.alpha_pct "
            "FROM sa_picker_outcome o JOIN sa_picker_advice a ON a.id = o.advice_id" + where,
            tuple(args))
        rows = [(int(h), str(m), str(ac), _num(net), _num(al))
                for h, m, ac, net, al in (cur.fetchall() or [])]
    out: dict = {"horizons": {}, "cost_note": "净收益已扣双边成本（按市场估算，"
                                            "不是券商真实费率）"}
    for h in sorted({r[0] for r in rows}):
        sub = [r for r in rows if r[0] == h]
        out["horizons"][str(h)] = {
            "all": _group_stats([(r[2], r[3], r[4]) for r in sub], c),
            "by_market": {
                mk: _group_stats([(r[2], r[3], r[4]) for r in sub if r[1] == mk], c)
                for mk in sorted({r[1] for r in sub})
            },
        }
    out["n_outcomes"] = len(rows)
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM sa_picker_advice")
        out["n_advice"] = int((cur.fetchone() or [0])[0] or 0)
    return out


def component_report(conn, conf: dict | None = None, horizon: int = 10) -> dict:
    """分项有效性报告 —— 回答「哪个分项真的有用」（给用户手动改权重用）。

    对每个分项：
      · 缺失率（status != ok 的占比）—— 缺失率高的分项，权重再大也没用；
      · 分数与净收益的秩相关（Spearman）—— 正 = 分数越高越赚；
      · 高/中/低三档的平均净收益与 alpha —— 看是不是单调。
    """
    c = conf_of(conf)
    min_n = int(c.get("min_samples") or 30)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT a.comps, o.net_pct, o.alpha_pct FROM sa_picker_advice a "
            "JOIN sa_picker_outcome o ON o.advice_id = a.id WHERE o.horizon = %s",
            (int(horizon),))
        rows = []
        for comps, net, alpha in (cur.fetchall() or []):
            if isinstance(comps, str):
                try:
                    comps = json.loads(comps)
                except Exception:                      # noqa: BLE001
                    comps = {}
            rows.append((comps or {}, _num(net), _num(alpha)))

    keys: dict = {}
    for comps, _, _ in rows:
        for k in comps:
            keys[k] = keys.get(k, 0) + 1
    out: dict = {"horizon": int(horizon), "n_samples": len(rows), "components": {}}
    for key in sorted(keys):
        xs, ys, als = [], [], []
        missing = 0
        for comps, net, alpha in rows:
            comp = comps.get(key)
            if not isinstance(comp, dict):
                missing += 1
                continue
            sc = _num(comp.get("score"))
            if sc is None or str(comp.get("status") or "") != "ok":
                missing += 1
                continue
            if net is None:
                continue
            xs.append(sc)
            ys.append(net)
            if alpha is not None:
                als.append((sc, alpha))
        buckets = {}
        for label, lo, hi in (("高(>=66)", 66.0, 1e9), ("中(33~66)", 33.0, 66.0), ("低(<33)", -1e9, 33.0)):
            sel = [(s, y) for s, y in zip(xs, ys) if lo <= s < hi]
            sel_a = [a for s, a in als if lo <= s < hi]
            buckets[label] = {
                "n": len(sel),
                "avg_net_pct": round(sum(y for _, y in sel) / len(sel), 3) if sel else None,
                "avg_alpha_pct": round(sum(sel_a) / len(sel_a), 3) if sel_a else None,
            }
        n = len(xs)
        out["components"][key] = {
            "n_scored": n,
            "missing_rate_pct": round(missing / float(len(rows)) * 100, 2) if rows else None,
            "spearman_vs_net": spearman(xs, ys),
            "buckets": buckets,
            "sufficient": bool(n >= min_n),
            "note": ("样本不足 %d 笔，相关系数是噪声" % min_n) if n < min_n else "",
        }
    out["how_to_read"] = ("秩相关为正且三档单调 = 这个分项有区分度；"
                          "接近 0 或不单调 = 权重给它是在加噪声；"
                          "缺失率高 = 先修数据源，再谈权重。")
    return out
