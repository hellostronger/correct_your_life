"""盈亏日历：每日 / 每月投资盈亏（落库 + 交易写入触发重算）。

口径（2026-11-22 用户裁决，勿改）：
    day_pnl(d) = total(d) - total(上一交易日) - 净出入金( (上一交易日, d] )
    total 来自 daily_assets.build_series（账户锚点口径：持仓市值收盘价 + 真实现金）。
    出入金（银证转账）不算盈亏 —— 否则入金日会被算成「赚了 10 万」。
    区间是 (上一交易日, d] 而不是当日：周末/节假日的入金要到下一个交易日才体现
    在总资产里，按日扣会漏扣。周末成交无此问题（买卖对总资产净影响为零，
    现金与市值跨日自洽）。含浮动盈亏 + 已实现盈亏；未计佣金/印花税（沿上游口径）。
    月亏损 = 当月各交易日 day_pnl 之和；期初基线月的首日 day_pnl = NULL（无从比较）。

落库（用户裁决「数据落库 + 调整交易记录时触发重算」）：
    sa_daily_pnl       日行（date 主键，含市值/现金/总资产/盈亏/出入金）
    sa_daily_pnl_month 月 meta（notes / negative_cash_days / missing_codes / fx）
    历史月（< 当前月）落过库就 fast path 直接回；当前月每次实时算（含今日实时
    市值覆盖），date < today 的闭盘行落库。交易/流水/锚点的 9 个写入端点在写库
    成功后调 invalidate() 全量清，下次访问按月懒重算并向后回补到无数据月为止。
    全量清而不是逐日判定：交易可补录任意历史日期、锚点/流水改动平移整条现金
    曲线，逐日判定容易漏；表只有几百行，全清最便宜。
    落库行冻结计算时的 fx（系统没有历史日汇率表），汇率漂移用「重算本月」刷新。

本模块不 import app / psycopg2：IO 通过 deps 注入，SQL 助手只吃调用方给的 conn。
deps 与 daily_assets 完全同款：
  "today" / "fx" / "load_anchors" / "query_trades" / "list_flows" / "kline" /
  "today_mv_cny"（含义见 daily_assets.py 头注释）
"""
from __future__ import annotations

import json
import re
from bisect import bisect_right

import daily_assets
from daily_assets import _ext_flow_cny

_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
# 回补保险上限：从请求月往回最多走 N 个月还没碰到落库锚/无数据月就放弃
#（真实历史从 2026-01 期初起，11 个月内；防脏数据导致无限回走）。
MAX_BACKFILL_MONTHS = 24

DDL = """
-- 盈亏日历（2026-11-22）：每日投资盈亏落库；交易/流水/锚点写入后全量失效懒重算。
CREATE TABLE IF NOT EXISTS sa_daily_pnl (
  date DATE PRIMARY KEY,
  month CHAR(7) NOT NULL,
  holdings_mv_cny NUMERIC,
  cash_cny NUMERIC,
  total_cny NUMERIC,
  day_pnl_cny NUMERIC,
  net_ext_flow_cny NUMERIC,
  positions_count INTEGER,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sa_daily_pnl_month ON sa_daily_pnl (month);
CREATE TABLE IF NOT EXISTS sa_daily_pnl_month (
  month CHAR(7) PRIMARY KEY,
  trading_days INTEGER,
  fx NUMERIC,
  meta JSONB,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_ROW_COLS = ("date", "holdings_mv_cny", "cash_cny", "total_cny",
             "day_pnl_cny", "net_ext_flow_cny", "positions_count")
_ROWS_SQL = (
    "SELECT date::text, holdings_mv_cny::float8, cash_cny::float8, total_cny::float8,"
    " day_pnl_cny::float8, net_ext_flow_cny::float8, positions_count"
    " FROM sa_daily_pnl WHERE month = %s ORDER BY date")


def prev_month(month: str) -> str:
    """'2026-03' -> '2026-02'；'2026-01' -> '2025-12'。"""
    y, m = int(month[:4]), int(month[5:7])
    return f"{y - 1:04d}-12" if m == 1 else f"{y:04d}-{m - 1:02d}"


def _flow_range_sum(flow_by_day: dict, start_excl: str, end_incl: str) -> float:
    """(start_excl, end_incl] 区间内的净出入金合计（出入金 dict 由 _ext_flow_cny 产出）。

    start_excl 为空 = 不设下界。这就是「跨周末入金归下一个交易日」的实现：
    上周五是上一交易日时，周六的入金落在 (周五, 周一] 里，随周一扣。
    """
    if not flow_by_day:
        return 0.0
    days = sorted(flow_by_day)
    lo = bisect_right(days, start_excl) if start_excl else 0
    hi = bisect_right(days, end_incl)
    return float(sum(flow_by_day[d] for d in days[lo:hi]))


def _rows_with_pnl(deps: dict, series: dict, anchor: dict | None) -> list[dict]:
    """给 build_series 的 rows 补投资盈亏口径（day_pnl_cny / net_ext_flow_cny）。

    anchor = 上月最后一行 {'date', 'total_cny'}（来自落库或回补链），没有则首行
    day_pnl 为 NULL（期初基线未知）。月内逐行滚动；出入金区间 = (上一交易日, 当日]。
    """
    rows = list(series.get("rows") or [])
    if not rows:
        return rows
    fx = float(series.get("fx") or 0)
    try:
        ext = _ext_flow_cny(deps["list_flows"](), fx)
    except Exception:
        ext = {}
    out = []
    prev_date = str(anchor.get("date") or "") if anchor else ""
    prev_total = anchor.get("total_cny") if anchor else None
    for r in rows:
        d = str(r["date"])
        ext_v = _flow_range_sum(ext, prev_date, d) if prev_date else 0.0
        pnl = (round(float(r["total_cny"]) - float(prev_total) - ext_v, 2)
               if prev_total is not None else None)
        out.append({**r, "day_pnl_cny": pnl, "net_ext_flow_cny": round(ext_v, 2)})
        prev_date, prev_total = d, r["total_cny"]
    return out


def monthly_aggregates(rows) -> list[dict]:
    """日行 -> 按月聚合（月份升序）。day_pnl NULL（期初）不进合计与天数。

    best/worst 是该月最大单日盈利/亏损（带日期）。纯函数，月览条与月汇总共用。
    """
    by: dict[str, dict] = {}
    for r in rows or []:
        d = str(r.get("date") or "")
        m = d[:7]
        if len(m) != 7:
            continue
        b = by.setdefault(m, {"month": m, "pnl_cny": 0.0, "days": 0,
                              "up_days": 0, "down_days": 0, "best": None, "worst": None})
        p = r.get("day_pnl_cny")
        if isinstance(p, bool) or not isinstance(p, (int, float)):
            continue
        p = float(p)
        b["pnl_cny"] = round(b["pnl_cny"] + p, 2)
        b["days"] += 1
        if p > 0:
            b["up_days"] += 1
        elif p < 0:
            b["down_days"] += 1
        if b["best"] is None or p > b["best"]["pnl_cny"]:
            b["best"] = {"date": d, "pnl_cny": round(p, 2)}
        if b["worst"] is None or p < b["worst"]["pnl_cny"]:
            b["worst"] = {"date": d, "pnl_cny": round(p, 2)}
    return [by[k] for k in sorted(by)]


# ---------------- SQL 助手（conn 由调用方给，模块不碰 psycopg2） ----------------

def load_month(conn, month: str) -> dict | None:
    """已落库月 -> {'rows': [...], 'meta': {...}}；没落过 -> None。"""
    with conn.cursor() as cur:
        cur.execute("SELECT meta, fx::float8 FROM sa_daily_pnl_month WHERE month = %s",
                    (month,))
        mrow = cur.fetchone()
        if not mrow:
            return None
        cur.execute(_ROWS_SQL, (month,))
        rows = [dict(zip(_ROW_COLS, r)) for r in cur.fetchall()]
    meta = mrow[0] if isinstance(mrow[0], dict) else {}
    if mrow[1] is not None:
        meta.setdefault("fx", mrow[1])
    return {"rows": rows, "meta": meta}


def save_month(conn, month: str, rows: list[dict], meta: dict) -> None:
    """某月闭盘行全量替换（DELETE + INSERT，ON CONFLICT 兜并发）+ meta upsert。

    rows 必须已滤掉 date >= today（今天的行情还在动，不固化）。
    """
    with conn.cursor() as cur:
        cur.execute("DELETE FROM sa_daily_pnl WHERE month = %s", (month,))
        for r in rows:
            cur.execute(
                "INSERT INTO sa_daily_pnl (date, month, holdings_mv_cny, cash_cny,"
                " total_cny, day_pnl_cny, net_ext_flow_cny, positions_count)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (date) DO UPDATE SET month = EXCLUDED.month,"
                " holdings_mv_cny = EXCLUDED.holdings_mv_cny,"
                " cash_cny = EXCLUDED.cash_cny, total_cny = EXCLUDED.total_cny,"
                " day_pnl_cny = EXCLUDED.day_pnl_cny,"
                " net_ext_flow_cny = EXCLUDED.net_ext_flow_cny,"
                " positions_count = EXCLUDED.positions_count, updated_at = now()",
                (r["date"], month, r["holdings_mv_cny"], r["cash_cny"], r["total_cny"],
                 r["day_pnl_cny"], r["net_ext_flow_cny"], r["positions_count"]))
        cur.execute(
            "INSERT INTO sa_daily_pnl_month (month, trading_days, fx, meta)"
            " VALUES (%s, %s, %s, %s::jsonb)"
            " ON CONFLICT (month) DO UPDATE SET trading_days = EXCLUDED.trading_days,"
            " fx = EXCLUDED.fx, meta = EXCLUDED.meta, updated_at = now()",
            (month, meta.get("trading_days", len(rows)), meta.get("fx"),
             json.dumps(meta, ensure_ascii=False, default=str)))


def delete_month(conn, month: str) -> None:
    """删某月的日行与 meta（重算本月用）。"""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM sa_daily_pnl WHERE month = %s", (month,))
        cur.execute("DELETE FROM sa_daily_pnl_month WHERE month = %s", (month,))


def load_all_rows(conn) -> list[dict]:
    """全部落库日行（月览条聚合用；表只有几百行，一把拉完最省事）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT date::text, month, holdings_mv_cny::float8, cash_cny::float8,"
            " total_cny::float8, day_pnl_cny::float8, net_ext_flow_cny::float8,"
            " positions_count FROM sa_daily_pnl ORDER BY date")
        cols = ("date", "month") + _ROW_COLS[1:]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


# 2026-12-05：replica 只读实例不失效落库（否则它会把主力实例刚算好的
# daily_pnl 落库删掉，两边反复互踩）。app 启动时按 instance.role=replica 置 True。
INHIBIT = False


def invalidate(get_conn) -> None:
    """落库全量失效 —— 交易/流水/锚点任一写入成功后调用（9 个端点）。

    失败只打日志：重算缓存挂了不能把主写入也拖炸；下次访问发现表空会自动重算。
    """
    if INHIBIT:
        return
    try:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sa_daily_pnl")
                cur.execute("DELETE FROM sa_daily_pnl_month")
            conn.commit()
        finally:
            conn.close()
        print("[daily-pnl] 落库已失效，下次访问懒重算", flush=True)
    except Exception as exc:
        print(f"[daily-pnl] invalidate 失败（忽略）: {type(exc).__name__}: {exc}",
              flush=True)


# ---------------- 主流程 ----------------

def _meta_of(series: dict) -> dict:
    """从 build_series 结果抽取要落库/回显的 meta（诚实边界：不静默丢警示）。"""
    keys = ("notes", "negative_cash_days", "missing_codes", "price_complete",
            "asof_date", "anchor_cash_cny", "fx", "today_mv_overridden",
            "latest_override_date", "trading_days")
    return {k: series.get(k) for k in keys if series.get(k) is not None}


def _store_month(conn, month: str, rows: list[dict], series: dict, today: str) -> None:
    """落库某月：闭盘行（date < today）+ meta。空月 / 全月未闭盘都不落。"""
    if not rows:
        return
    closed = [r for r in rows if str(r["date"]) < today]
    if not closed:
        return
    save_month(conn, month, closed, _meta_of(series))


def _compute_and_store(deps: dict, conn, month: str, today: str) -> tuple[list, dict]:
    """计算 month 的盈亏序列并落库闭盘行；首日盈亏要上月末 total，没落库就回补。

    回补两步：① 从 month-1 往回走，收集有数据的月份链，锚点 = 已落库月的末行
    或「无数据月」（build_series 空 rows，历史自然停在期初之前）为止；
    ② 从最深处往前逐月计算 + 落库，锚点逐月前滚。第一次打开即全历史落库。
    """
    chain = [month]
    anchor = None  # {'date', 'total_cny'} 上月最后一行
    series_cache: dict[str, dict] = {}
    m = prev_month(month)
    while m and len(chain) <= MAX_BACKFILL_MONTHS:
        saved = load_month(conn, m)
        if saved is not None and saved["rows"]:
            last = saved["rows"][-1]
            anchor = {"date": last["date"], "total_cny": last["total_cny"]}
            break
        series = daily_assets.build_series(deps, month=m, today=today)
        series_cache[m] = series
        if not series.get("ready") or not series.get("rows"):
            break  # 无数据月：更早的月份更不会有数据
        chain.append(m)
        m = prev_month(m)

    rows_out: list = []
    meta_out: dict = {}
    for m in reversed(chain):
        series = series_cache.get(m) or daily_assets.build_series(deps, month=m,
                                                                  today=today)
        m_rows = _rows_with_pnl(deps, series, anchor)
        _store_month(conn, m, m_rows, series, today)
        if m_rows:
            last = m_rows[-1]
            anchor = {"date": last["date"], "total_cny": last["total_cny"]}
        if m == month:
            rows_out = m_rows
            meta_out = _meta_of(series)
            if not m_rows:
                meta_out = {"error": series.get("error") or "该月没有交易数据",
                            "notes": list(series.get("notes") or [])}
    return rows_out, meta_out


def _assemble(month: str, rows: list, meta: dict, today: str, persisted: bool) -> dict:
    agg = monthly_aggregates(rows)
    return {
        "ok": not meta.get("error"),
        "month": month,
        "today": today,
        "persisted": persisted,
        "fx": meta.get("fx"),
        "rows": rows,
        "summary": agg[0] if agg else None,
        "meta": meta,
    }


def build_month(deps: dict, conn, month: str | None = None,
                today: str | None = None) -> dict:
    """盈亏日历主入口：某月每日投资盈亏。历史月 fast path，否则计算+回补+落库。

    返回 {ok, month, today, persisted, rows, summary, meta}；rows 每行含
    day_pnl_cny / net_ext_flow_cny。写入（落库）由调用方 conn.commit()。
    """
    today = today or deps["today"]()
    month = (month or today[:7]).strip()
    bad = {"ok": False, "rows": [], "summary": None, "meta": {}}
    if not _MONTH_RE.fullmatch(month):
        return {**bad, "error": "month 格式应为 YYYY-MM"}
    cur_month = today[:7]
    if month > cur_month:
        return {**bad, "error": "未来月份还没有数据"}

    if month < cur_month:
        saved = load_month(conn, month)
        if saved is not None:
            return _assemble(month, saved["rows"], saved["meta"], today, True)

    rows, meta = _compute_and_store(deps, conn, month, today)
    return _assemble(month, rows, meta, today, False)
