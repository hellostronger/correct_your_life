# -*- coding: utf-8 -*-
"""港股板块评分（2026-12-15）。

为什么要有这个模块
------------------
A 股板块分来自 data_service（涨幅40+资金30+涨停20+动量10）。港股没有对应物：

* data_service 的 /boards 只有 A 股板块（962 个，kind=industry/concept/theme/region），
  **一个港股板块都没有**；
* 东财的港股板块**只有归属、没有板块指数行情** —— 101 上实测 push2 的 secid 变体
  （124/116/100/90/47.HK21）全部 data=null，clist 的 fs=b:HK21 直接取不到；
  唯一能通的是 slist（个股 -> 所属板块），它顺带给板块**当日**涨跌幅；
* 港股**没有涨跌停**，A 股口径里的「涨停家数」这一项对港股根本不成立。

所以港股板块分是**自己算**的：用我们自己的 sa_hk_kline（109 只港股日线）
按板块成分等权合成板块指数，再算涨幅 / 量能 / 动量。

口径纪律（与 stock_picker 完全一致）
------------------------------------
* **缺数据 ≠ 中性分**：港股缺的是「涨停家数」，不拿 50 分充数 —— 按**可用权重**
  （涨幅40 + 量能30 + 动量10 = 80）归一，输出里写明缺了哪一项、用了多少权重；
* **分数只在同一口径内部可比**：A 股板块分与港股板块分不是同一把尺子，
  接口/页面分开标注，不混着排名；
* **数据过期显式降级**：港股日线停更超过 stale_days 就标 stale 并写明过期天数；
* 板块成分不足 min_members 的板块**不给分**（样本太少，等权指数没有意义），
  而不是给个低分假装有数据。

口径与 A 股的差别（页面必须写明，别让人拿两把尺子比）
--------------------------------------------------
    A 股（data_service）        港股（本模块自算）
    涨幅 40                    涨幅 40   （近 20 日等权收益，横截面分位）
    资金 30                    量能 30   （成交额 / 20 日均额，**不是主力资金**）
    涨停 20                    —— 港股无涨跌停，该项不计
    动量 10                    动量 10   （板块指数 MA20/MA60 排列）
    合计 100                   可用权重 80 -> 归一到 0~100
"""

from __future__ import annotations

import datetime as dt
import time

DEFAULT_CONF: dict = {
    "enabled": True,
    "min_members": 3,        # 一个板块至少要有几只成分股，才算得出等权指数
    "ret_short_days": 5,     # 短周期涨幅
    "ret_long_days": 20,     # 中周期涨幅（主线判断主要看这个）
    "ma_short": 20,
    "ma_long": 60,
    "amount_window": 20,     # 量能对比窗口
    "stale_days": 3,         # 港股日线停更超过这个天数 -> stale
    "refresh_hours": 24,     # 板块归属多久刷一次
    "max_codes": 120,        # 一轮最多刷多少只港股的板块归属
    "weights": {"ret": 40, "amount": 30, "limit_up": 20, "trend": 10},
}

PART_LABELS = {"ret": "涨幅", "amount": "量能", "trend": "动量"}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def conf_of(conf=None) -> dict:
    """合并配置：模块默认值 + 外部传入（weights 逐键合并）。"""
    out = dict(DEFAULT_CONF)
    for k, v in (conf or {}).items():
        if k == "weights" and isinstance(v, dict):
            w = dict(DEFAULT_CONF["weights"])
            w.update({kk: vv for kk, vv in v.items() if vv is not None})
            out["weights"] = w
        elif v is not None:
            out[k] = v
    return out


def _num(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 板块归属采集（东财 slist -> 落库）
# ---------------------------------------------------------------------------

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS sa_hk_stock_boards (
  code       VARCHAR(8)  NOT NULL,
  board_code VARCHAR(16) NOT NULL,
  board_name VARCHAR(64) NOT NULL DEFAULT '',
  board_pct  NUMERIC(8,4),
  kind       VARCHAR(16) NOT NULL DEFAULT 'concept',
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (code, board_code)
)"""

INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_sa_hk_stock_boards_board
  ON sa_hk_stock_boards (board_code)"""


def ensure_tables(get_conn) -> None:
    """建表（幂等）。"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(TABLE_DDL)
            cur.execute(INDEX_DDL)
        conn.commit()
    finally:
        conn.close()


def kind_of(board_code: str, board_name: str) -> str:
    """板块类型。

    * 名字含「港股通」 -> index（那是**成分指数**，不是板块；港股通(沪)/港股通(深)
      对每只票都成立，用它打分等于没打分，所以必须排除）；
    * HK1~HK999       -> industry（东财港股行业）；
    * HK1000+         -> concept（东财港股概念；东财把行业细分也放在这一段，
      所以这里只是分类标签，不代表严格 taxonomies）。
    """
    name = str(board_name or "")
    if "港股通" in name:
        return "index"
    try:
        n = int(str(board_code or "").upper().replace("HK", "") or 0)
    except ValueError:
        return "concept"
    if 0 < n < 1000:
        return "industry"
    return "concept"


def collect_membership(get_conn, fetch_boards, conf=None) -> dict:
    """抓「港股个股 -> 所属板块」并落库。

    参数
        get_conn:    返回一个 psycopg2 连接
        fetch_boards: (code) -> [{"code","name","pct"}]，允许抛异常
    返回
        {"ok": 成功数, "fail": 失败数, "n_codes": 目标数, "n_boards": 落库板块数}

    只刷「没有记录」或「超过 refresh_hours 没更新」的代码 —— 东财 WAF 对
    同一 host 的高频请求会封（sector.py 里 576 请求/日被封的教训），
    所以这里默认一天一轮。
    """
    conf = conf_of(conf)
    ok = fail = 0
    n_boards = 0
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code, max(updated_at) FROM sa_hk_stock_boards "
                        "GROUP BY code")
            have = {r[0]: r[1] for r in cur.fetchall()}
            cur.execute("SELECT DISTINCT code FROM sa_hk_kline ORDER BY code "
                        "LIMIT %s", (int(conf.get("max_codes") or 120),))
            codes = [r[0] for r in cur.fetchall() if r[0]]
            now = dt.datetime.now(dt.timezone.utc)
            targets = []
            for c in codes:
                ts = have.get(c)
                if ts is not None:
                    age_h = (now - ts).total_seconds() / 3600.0
                    if age_h < float(conf.get("refresh_hours") or 24):
                        continue
                targets.append(c)
            for code in targets:
                try:
                    rows = fetch_boards(code) or []
                except Exception as exc:                     # noqa: BLE001
                    fail += 1
                    print("[hk_sector] %s 板块归属失败: %s"
                          % (code, type(exc).__name__), flush=True)
                    continue
                vals = []
                for b in rows:
                    bcode = str(b.get("code") or "")
                    if not bcode:
                        continue
                    vals.append((code, bcode, str(b.get("name") or bcode),
                                 _num(b.get("pct")),
                                 kind_of(bcode, b.get("name"))))
                if not vals:
                    fail += 1
                    continue
                with conn.cursor() as cur:
                    # **executemany**，不是 execute(sql, list)：psycopg2 的 execute
                    # 第二个参数是「一组参数」，传 list of tuples 会被当成参数本身
                    # 去适配（101 真机跑出来是 IndexError: list index out of range）。
                    cur.executemany(
                        """INSERT INTO sa_hk_stock_boards
                               (code, board_code, board_name, board_pct, kind, updated_at)
                           VALUES (%s,%s,%s,%s,%s, now())
                           ON CONFLICT (code, board_code) DO UPDATE
                             SET board_name = EXCLUDED.board_name,
                                 board_pct  = EXCLUDED.board_pct,
                                 kind       = EXCLUDED.kind,
                                 updated_at = now()""", vals)
                ok += 1
                n_boards += len(vals)
                time.sleep(0.2)
        conn.commit()
    finally:
        conn.close()
    return {"ok": ok, "fail": fail, "n_codes": len(targets),
            "n_boards": n_boards}


# ---------------------------------------------------------------------------
# 板块分计算（纯计算，可离线测）
# ---------------------------------------------------------------------------

def _pct_rank(values: list, v: float) -> float:
    """横截面分位（0~100）。并列取中值，避免同值扎堆。"""
    if not values:
        return 0.0
    n = len(values)
    less = sum(1 for x in values if x < v)
    eq = sum(1 for x in values if x == v)
    return round((less + 0.5 * eq) / n * 100, 2)


def _board_daily(codes: list, klines: dict, min_members: int) -> tuple:
    """合成板块的日收益序列与成交额序列。

    返回 (rets, amts, n_at)：rets[date] = 当日等权收益；amts[date] = 当日成交额合计；
    n_at[date] = 当日有报价的成分股数（**成分不足 min_members 的那天不算数**，
    否则板块指数会被一两只票带偏）。
    """
    maps: dict = {}
    for c in codes:
        ser = klines.get(c) or {}
        m: dict = {}
        for d, row in ser.items():
            cl = _num((row or {}).get("close"))
            if cl and cl > 0:
                m[str(d)] = (cl, _num((row or {}).get("amount")) or 0.0)
        if m:
            maps[c] = m
    if not maps:
        return {}, {}, {}
    alldays = sorted({d for m in maps.values() for d in m})
    last: dict = {}
    rets: dict = {}
    amts: dict = {}
    n_at: dict = {}
    for d in alldays:
        rs: list = []
        tot = 0.0
        n = 0
        for c, m in maps.items():
            if d not in m:
                continue
            cl, am = m[d]
            tot += am
            n += 1
            p = last.get(c)
            if p:
                rs.append(cl / p - 1.0)
            last[c] = cl
        n_at[d] = n
        amts[d] = tot
        if rs and n >= min_members:
            rets[d] = sum(rs) / len(rs)
    return rets, amts, n_at


def _compound(rets: dict, days: list, n: int) -> float:
    """最近 n 个交易日的复合收益。"""
    if n <= 0:
        return 0.0
    use = days[-n:] if len(days) >= n else days
    acc = 1.0
    for d in use:
        acc *= (1.0 + rets[d])
    return acc - 1.0


def _trend_score(index_vals: list) -> float:
    """动量分：板块指数的均线排列。

    多头排列（index > MA短 > MA长）= 100；站上短期均线 = 75；
    短均线在长均线上但价格跌破 = 50；空头排列 = 25。
    """
    if len(index_vals) < 2:
        return 50.0
    idx = index_vals[-1]
    n = len(index_vals)
    ma_s = sum(index_vals[-min(n, 20):]) / min(n, 20)
    ma_l = sum(index_vals[-min(n, 60):]) / min(n, 60)
    if idx > ma_s > ma_l:
        return 100.0
    if idx > ma_s:
        return 75.0
    if ma_s > ma_l:
        return 50.0
    return 25.0


def compute_board_scores(klines: dict, memberships: dict, conf=None) -> dict:
    """算港股板块分（纯计算，不碰 IO，可离线测）。

    参数
        klines:      {code: {"YYYY-MM-DD": {"close": x, "amount": y}}}
        memberships: {board_code: {"name": str, "kind": str, "codes": [code],
                                    "pct": 板块当日涨跌幅(可选)}}
    返回
        {"scores": {board_code: {...}}, "health": {...}}

    分数口径：涨幅40 + 量能30 + 动量10（**涨停家数不计**，港股无涨跌停），
    按可用权重 80 归一到 0~100。
    """
    conf = conf_of(conf)
    min_members = int(conf.get("min_members") or 3)
    ret_s = int(conf.get("ret_short_days") or 5)
    ret_l = int(conf.get("ret_long_days") or 20)
    ma_s = int(conf.get("ma_short") or 20)
    ma_l = int(conf.get("ma_long") or 60)
    amt_w = int(conf.get("amount_window") or 20)
    w = conf.get("weights") or {}

    # ---- 第一步：每个板块算原始指标 ----
    raw: dict = {}
    skipped: dict = {"index": 0, "thin": 0}
    for bcode, info in (memberships or {}).items():
        info = info or {}
        kind = info.get("kind") or "concept"
        if kind == "index":
            skipped["index"] += 1
            continue
        codes = [c for c in (info.get("codes") or []) if (klines.get(c) or {})]
        if len(codes) < min_members:
            skipped["thin"] += 1
            continue
        rets, amts, _n_at = _board_daily(codes, klines, min_members)
        days = sorted(rets)
        if len(days) < max(ret_l, min(ma_l, 30)):
            skipped["thin"] += 1
            continue
        # 板块指数（100 起点）
        index_vals: list = []
        idx = 100.0
        for d in days:
            idx *= (1.0 + rets[d])
            index_vals.append(idx)
        amt_days = sorted(amts)
        last_day = days[-1]
        amt_last = _num(amts.get(last_day), 0.0) or 0.0
        amt_hist = [_num(amts.get(d), 0.0) or 0.0 for d in amt_days[-amt_w:]]
        amt_avg = (sum(amt_hist) / len(amt_hist)) if amt_hist else 0.0
        amt_ratio = (amt_last / amt_avg) if amt_avg > 0 else None
        raw[bcode] = {
            "code": bcode,
            "name": info.get("name") or bcode,
            "kind": kind,
            "codes": codes,
            "n_members": len(codes),
            "as_of": last_day,
            "ret_short_pct": round(_compound(rets, days, ret_s) * 100, 3),
            "ret_long_pct": round(_compound(rets, days, ret_l) * 100, 3),
            "ret_1d_pct": round(rets[last_day] * 100, 3),
            "amt_ratio": round(amt_ratio, 3) if amt_ratio is not None else None,
            "index": round(idx, 3),
            "trend": _trend_score(index_vals),
            "pct_em": _num(info.get("pct")),
            "n_days": len(days),
        }

    if not raw:
        return {"scores": {}, "health": {"n_boards": 0, "n_skipped": skipped,
                                         "as_of": "", "stale": True,
                                         "note": "没有可用的港股板块（成分不足或没有日线）"}}

    # ---- 第二步：横截面分位 ----
    ret_s_list = [v["ret_short_pct"] for v in raw.values()]
    ret_l_list = [v["ret_long_pct"] for v in raw.values()]
    amt_list = [v["amt_ratio"] for v in raw.values() if v["amt_ratio"] is not None]
    for v in raw.values():
        s_ret = 0.5 * _pct_rank(ret_l_list, v["ret_long_pct"]) \
            + 0.5 * _pct_rank(ret_s_list, v["ret_short_pct"])
        s_amt = _pct_rank(amt_list, v["amt_ratio"]) if v["amt_ratio"] is not None else None
        s_trend = v["trend"]
        parts = {"ret": round(s_ret, 2), "amount": (round(s_amt, 2) if s_amt is not None else None),
                 "trend": round(s_trend, 2)}
        used_w = float(w.get("ret") or 0)
        if parts["amount"] is not None:
            used_w += float(w.get("amount") or 0)
        used_w += float(w.get("trend") or 0)
        num = float(w.get("ret") or 0) * parts["ret"]
        if parts["amount"] is not None:
            num += float(w.get("amount") or 0) * parts["amount"]
        num += float(w.get("trend") or 0) * parts["trend"]
        score = (num / used_w) if used_w > 0 else None
        missing = []
        if parts["amount"] is None:
            missing.append("量能（成交额数据缺失）")
        missing.insert(0, "涨停家数（港股无涨跌停，A 股口径不可用）")
        v["parts"] = parts
        v["parts_label"] = dict(PART_LABELS)
        v["missing"] = missing
        v["weight_used"] = round(used_w, 2)
        v["score"] = round(score, 1) if score is not None else None
        v["note"] = ("港股口径：涨幅%g + 量能%g + 动量%g（**涨停家数不计** —— 港股无涨跌停），"
                     "按可用权重 %g 归一；成分 %d 只"
                     % (w.get("ret") or 0, w.get("amount") or 0, w.get("trend") or 0,
                        round(used_w, 2), v["n_members"]))

    scores = {k: v for k, v in raw.items() if v.get("score") is not None}
    as_of = max([v["as_of"] for v in scores.values()]) if scores else ""
    # 与东财给的板块当日涨跌幅对一下（口径不同：等权 vs 指数加权，差一点正常）
    diffs = [abs(v["ret_1d_pct"] - v["pct_em"]) for v in scores.values()
             if v.get("pct_em") is not None]
    health = {
        "n_boards": len(scores),
        "n_skipped": skipped,
        "as_of": as_of,
        "n_members_max": max([v["n_members"] for v in scores.values()]) if scores else 0,
        "check_diff_pct": round(sum(diffs) / len(diffs), 3) if diffs else None,
        "weights": {"ret": w.get("ret"), "amount": w.get("amount"),
                    "limit_up": w.get("limit_up"), "trend": w.get("trend")},
        "used_weight": round(float(w.get("ret") or 0) + float(w.get("amount") or 0)
                             + float(w.get("trend") or 0), 2),
    }
    return {"scores": scores, "health": health}


# ---------------------------------------------------------------------------
# 读库 -> 算分（IO 层）
# ---------------------------------------------------------------------------

def load_board_scores(get_conn, conf=None) -> dict:
    """读港股日线 + 板块归属，算出板块分与健康度。

    返回 {"scores": {board_code: {...}}, "health": {...}}。
    任何一步失败都**如实标出来**，不返回半成品还装作没事。
    """
    conf = conf_of(conf)
    health: dict = {}
    klines: dict = {}
    memberships: dict = {}
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT max(trade_date) FROM sa_hk_kline")
                row = cur.fetchone()
                last = row[0] if row else None
                if last is None:
                    return {"scores": {}, "health": {"as_of": "", "stale": True,
                                                     "error": "sa_hk_kline 是空的"}}
                lookback = max(int(ma_l_days(conf)), int(conf.get("ret_long_days") or 20)) + 60
                start = (last - dt.timedelta(days=lookback))
                cur.execute("""SELECT code, trade_date, close, amount
                                 FROM sa_hk_kline WHERE trade_date >= %s
                                ORDER BY code, trade_date""", (start,))
                for code, d, close, amount in cur.fetchall():
                    klines.setdefault(code, {})[str(d)] = {
                        "close": _num(close), "amount": _num(amount, 0.0) or 0.0}
                cur.execute("""SELECT code, board_code, board_name, board_pct, kind
                                 FROM sa_hk_stock_boards""")
                rows = cur.fetchall()
                cur.execute("SELECT max(updated_at) FROM sa_hk_stock_boards")
                upd = cur.fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:                                  # noqa: BLE001
        return {"scores": {}, "health": {"as_of": "", "stale": True,
                                         "error": str(exc)[:200]}}

    for code, bcode, bname, bpct, kind in rows:
        info = memberships.setdefault(bcode, {"name": bname or bcode,
                                              "kind": kind or "concept",
                                              "codes": [], "pct": None})
        info["codes"].append(code)
        if info.get("pct") is None and bpct is not None:
            info["pct"] = float(bpct)

    out = compute_board_scores(klines, memberships, conf)
    health = dict(out.get("health") or {})
    health["n_codes"] = len(klines)
    health["membership_updated_at"] = str(upd) if upd else ""
    health["membership_rows"] = len(rows)
    if upd is not None:
        age_h = (dt.datetime.now(dt.timezone.utc) - upd).total_seconds() / 3600.0
        health["membership_age_hours"] = round(age_h, 1)
    health["stale_days"] = _stale_days(health.get("as_of"), conf)
    health["stale"] = bool(health.get("stale_days", 0) > int(conf.get("stale_days") or 3))
    if health.get("stale"):
        health["note"] = ("港股日线已 %s 天未更新（最后 %s）—— 板块分会按过期处理"
                          % (health.get("stale_days"), health.get("as_of")))
    out["health"] = health
    return out


def ma_l_days(conf) -> int:
    c = conf_of(conf)
    return int(c.get("ma_long") or 60)


def _stale_days(as_of, conf) -> int:
    if not as_of:
        return 999
    try:
        d = dt.date.fromisoformat(str(as_of)[:10])
    except ValueError:
        return 999
    return (dt.date.today() - d).days


# ---------------------------------------------------------------------------
# 采集循环（守护线程用）
# ---------------------------------------------------------------------------

def collect_loop(get_conn, fetch_boards, conf=None, interval_min: int = 60) -> None:
    """板块归属采集循环：先刷一轮，之后每 interval_min 刷一次。

    只在「到点且有港股代码」时才发请求；任何异常都打日志，不让线程死掉。
    """
    conf = conf_of(conf)
    ensure_tables(get_conn)
    while True:
        try:
            res = collect_membership(get_conn, fetch_boards, conf)
            if res.get("ok") or res.get("fail"):
                print("[hk_sector] 板块归属刷新：成功 %s 失败 %s（目标 %s 只）"
                      % (res.get("ok"), res.get("fail"), res.get("n_codes")), flush=True)
        except Exception as exc:                              # noqa: BLE001
            print("[hk_sector] 刷新失败: %s: %s" % (type(exc).__name__, str(exc)[:150]),
                  flush=True)
        time.sleep(max(5, int(interval_min)) * 60)
