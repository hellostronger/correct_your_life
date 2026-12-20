# -*- coding: utf-8 -*-
"""每日总资产的「盘中最高/最低」（逐日极值）—— 2026-12-17。

要解决的坑
----------
用户 2026-12-17：「每日总资产（折人民币）加上一个盘中最高最低」。

1) 日级曲线每天只有一个「收盘点」，看不出当天盘中曾到过多高、砸到多低 ——
   12-15 就是典型：收盘 -14,393（官方口径），但盘中一度是红的，回撤全在盘中发生。
2) 日内曲线（/api/intraday-assets）只给某一天，且**历史日期在 101 上拿不到港股分钟K**
   （东财出口被封 → 9 只港股被剔除 = 全仓 76%），那个「较昨收」是垃圾数字，
   绝不能拿它当「盘中最高/最低」直接铺到月表上。

口径（与 /api/intraday-assets、/api/daily-assets 逐字一致）
--------------------------------------------------------
    total(t) = Σ 持仓(t) × 分钟价(t) × (港股 ? fx : 1) + 真实现金(t)
    持仓/现金按当日成交时刻分段；价格用当日分钟K（历史 5 分钟；今天分时 1 分钟）。

本模块**不另起一套重演**：直接复用 intraday_assets.build_intraday 拿当日曲线，
只把极值/覆盖率抽出来落库 —— 两套重演逻辑各自漂移是历史事故的常见来源。

本模块不 import app / psycopg2：DB 访问走外部传入的 conn（app 侧注入）。
"""
from __future__ import annotations

import intraday_assets

DDL = """
-- 每日总资产的盘中极值（2026-12-17）：每日的盘中最高/最低总资产（折人民币）。
-- 口径与 /api/intraday-assets 同一套重演（见 intraday_range.py 头注）。
-- price_complete=false 表示当日有票没取到分钟K（缺价票被剔除），
-- 此时 peak/low 不可信，调用方**必须**按「不完整」处理，不要当数字用。
CREATE TABLE IF NOT EXISTS sa_intraday_range (
  date DATE PRIMARY KEY,
  month CHAR(7) NOT NULL,
  peak_total_cny NUMERIC(14,2),
  peak_t VARCHAR(5),
  low_total_cny NUMERIC(14,2),
  low_t VARCHAR(5),
  open_total_cny NUMERIC(14,2),
  close_total_cny NUMERIC(14,2),
  change_vs_prev_close_cny NUMERIC(14,2),
  last_t VARCHAR(5),
  points_count INTEGER,
  codes_total INTEGER,
  codes_used INTEGER,
  missing_codes TEXT,
  price_complete BOOLEAN NOT NULL DEFAULT TRUE,
  basis VARCHAR(16),
  error TEXT,
  notes TEXT,
  computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sa_intraday_range_month ON sa_intraday_range (month);
"""

_COLS = ("date", "month", "peak_total_cny", "peak_t", "low_total_cny", "low_t",
         "open_total_cny", "close_total_cny", "change_vs_prev_close_cny",
         "last_t", "points_count", "codes_total", "codes_used", "missing_codes",
         "price_complete", "basis", "error", "notes")


def basis_of(last_t: str | None) -> str | None:
    """曲线末点的价格基准：A 股 15:00 收盘 / 港股 16:00 收盘。

    日内曲线的最后一点取决于「谁的最后一根分钟K更晚」：有港股分钟K → 16:00
    （港股收盘价，与日级卡片同基准）；没有 → 15:00（只有 A 股收盘价，港股还是
    盘中价，与日级卡片差一块）。这个差别必须显式记下来，否则两张表对不上。
    """
    if not last_t:
        return None
    if last_t >= "16:00":
        return "HK16:00"
    return "A15:00" if last_t == "15:00" else "A" + last_t


def is_final_basis(basis: str | None) -> bool:
    """这一行的价格基准是不是「当天已经收完」的基准。

    为什么需要（2026-12-17）：/api/intraday-assets 在盘中会顺手把当天的极值
    落库，那一行是**盘中快照**（basis 是 "A10:30" 这类）。而 /api/intraday-range
    是「缓存优先、永不重算」—— 收盘后再看月表，拿到的还是上午那一版极值，
    看着像收盘数据、其实是半成品。

    判定口径：只有收完的基准才算最终值 ——
      HK16:00 = 港股也收盘（全仓口径，最准）
      A15:00  = 只有 A 股收盘（当日没港股或港股没数据）
    其余（A10:30 / A14:55 / 空）都是盘中半成品，必须重算。
    """
    b = str(basis or "")
    return b in ("HK16:00", "A15:00")


def build_day(deps: dict, date: str) -> dict:
    """某交易日的盘中极值行（纯计算，deps 口径同 intraday_assets.build_intraday）。

    deps 额外可选项：
      "codes_total": 当日有仓位的票数（用于覆盖率标注；不传则记 None）
    """
    out = intraday_assets.build_intraday(deps, date)
    return row_from_intraday(out, date, deps.get("codes_total"))


def row_from_intraday(out: dict, date: str, codes_total=None) -> dict:
    """把 build_intraday 的输出折成一行极值（调用方已有曲线时用这个，省一次重演）。"""
    pts = out.get("points") or []
    peak = out.get("peak") or {}
    low = out.get("lowest") or {}
    missing = list(out.get("missing_codes") or [])
    row = {
        "date": str(date)[:10],
        "month": str(date)[:7],
        "ready": bool(out.get("ready")),
        "error": out.get("error"),
        "peak_total_cny": peak.get("total_cny"),
        "peak_t": peak.get("t"),
        "low_total_cny": low.get("total_cny"),
        "low_t": low.get("t"),
        "open_total_cny": out.get("open_total_cny"),
        "close_total_cny": out.get("close_total_cny"),
        "change_vs_prev_close_cny": out.get("change_vs_prev_close_cny"),
        "last_t": pts[-1]["t"] if pts else None,
        "points_count": len(pts),
        "codes_total": codes_total,
        "codes_used": len(out.get("codes_used") or []),
        "missing_codes": missing,
        "price_complete": bool(out.get("price_complete")) and not missing,
        "notes": list(out.get("notes") or []),
    }
    row["basis"] = basis_of(row["last_t"])
    return row


def save_row(conn, row: dict) -> None:
    """upsert 一行（conn 由调用方给，本模块不碰 psycopg2）。"""
    if conn is None or not row:
        return
    vals = [row.get(c) for c in _COLS]
    vals[13] = ",".join(row.get("missing_codes") or [])
    vals[16] = "\n".join(row.get("notes") or [])
    sql = ("INSERT INTO sa_intraday_range (%s) VALUES (%s) ON CONFLICT (date) DO UPDATE SET "
           % (",".join(_COLS), ",".join(["%s"] * len(_COLS))))
    sets = ", ".join("%s = EXCLUDED.%s" % (c, c) for c in _COLS if c != "date")
    # computed_at 不在 _COLS 里（靠 DDL 的 DEFAULT now() 插入时给），
    # 冲突更新时不会自动刷新 —— 必须显式写，否则这行永远是「首次插入」的时间，
    # 分不清新旧（2026-12-17 实测）。
    sets += ", computed_at = now()"
    with conn.cursor() as cur:
        cur.execute(sql + sets, vals)


def load_month(conn, month: str) -> dict:
    """读某月已落库的极值行 -> {date: row}。没连库/没数据返回 {}。"""
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT date::text, peak_total_cny::float8, peak_t, low_total_cny::float8,"
                " low_t, open_total_cny::float8, close_total_cny::float8,"
                " change_vs_prev_close_cny::float8, last_t, points_count, codes_total,"
                " codes_used, missing_codes, price_complete, basis, error, notes"
                " FROM sa_intraday_range WHERE month = %s ORDER BY date", (month,))
            rows = cur.fetchall()
    except Exception:                       # noqa: BLE001  表还没建 / 库不可达
        return {}
    out = {}
    for r in rows:
        out[str(r[0])[:10]] = {
            "date": str(r[0])[:10], "month": month,
            "peak_total_cny": r[1], "peak_t": r[2], "low_total_cny": r[3], "low_t": r[4],
            "open_total_cny": r[5], "close_total_cny": r[6],
            "change_vs_prev_close_cny": r[7], "last_t": r[8], "points_count": r[9],
            "codes_total": r[10], "codes_used": r[11],
            "missing_codes": [x for x in (r[12] or "").split(",") if x],
            "price_complete": bool(r[13]), "basis": r[14], "error": r[15],
            "notes": [x for x in (r[16] or "").split("\n") if x], "ready": True,
        }
    return out


def json_row(row: dict) -> dict:
    """对外 JSON 形态（字段少而明确，前端只用这几个）。"""
    if not row:
        return {}
    return {
        "date": row.get("date"),
        "peak_total_cny": row.get("peak_total_cny"),
        "peak_t": row.get("peak_t"),
        "low_total_cny": row.get("low_total_cny"),
        "low_t": row.get("low_t"),
        "close_total_cny": row.get("close_total_cny"),
        "change_vs_prev_close_cny": row.get("change_vs_prev_close_cny"),
        "last_t": row.get("last_t"),
        "codes_total": row.get("codes_total"),
        "codes_used": row.get("codes_used"),
        "missing_codes": row.get("missing_codes") or [],
        "price_complete": bool(row.get("price_complete")),
        "basis": row.get("basis"),
    }
