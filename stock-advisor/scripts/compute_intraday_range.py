# -*- coding: utf-8 -*-
"""逐日「盘中最高/最低」—— 本机计算并落库（2026-12-17）。

为什么在本机算
--------------
生产 app 跑在 101，**101 出口东财被封锁** → 历史港股分钟K取不到
（/api/intraday-assets 会把 9 只港股剔除 = 全仓 76%）。本机东财可达，
所以「分钟K」和「极值」都在本机算好落库：
  sa_kline_minute   —— 分钟K（101 侧 kline_candle 走「库命中即回」就能用）
  sa_intraday_range —— 逐日盘中最高/最低（101 侧 /api/intraday-range 直接读）

口径与 101 侧完全一致：daily_assets.build_series（现金/持仓/昨收总资产）
+ intraday_range.build_day（复用 intraday_assets.build_intraday 的同一套重演）。

用法
----
    python scripts/compute_intraday_range.py --month 2026-12
    python scripts/compute_intraday_range.py --month 2026-12 --refresh
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
import urllib.parse
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

import account_anchors                      # noqa: E402
import broker_cash                          # noqa: E402
import daily_assets                         # noqa: E402
import intraday_range                       # noqa: E402
from backfill_minute_kline import (         # noqa: E402
    fetch_minute, load_db_conf, save_bars, secid_of)

SVC = "http://101.43.25.101:8080"
KLT = 5


def svc(path: str, params: dict, timeout: int = 40):
    url = SVC + path + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def tx_symbol(code: str) -> str:
    code = str(code or "").strip()
    if len(code) == 5 and code.isdigit():
        return "hk" + code
    return ("sh" if code[0] in "695" else "sz") + code


def em_secid(sym: str) -> str:
    if sym.startswith("hk"):
        return "116." + sym[2:]
    return ("1." if sym.startswith("sh") else "0.") + sym[2:]


def kline(code: str) -> list[str]:
    """日K（经 101 data_service；口径与 app._da_kline 一致：f51 日期 + f53 收盘）。"""
    res = svc("/kline", {"secid": em_secid(tx_symbol(code)), "days": 160,
                         "fields": "f51,f53", "source": "auto"})
    return res.get("klines") or []


def fx_now() -> float:
    q = svc("/quote", {"symbols": "whHKDCNY"})
    return float(q["quotes"]["whHKDCNY"]["price"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default="", help="YYYY-MM（默认今天所在月）")
    ap.add_argument("--refresh", action="store_true", help="分钟K也重抓（覆盖库里已有）")
    ap.add_argument("--delay", type=float, default=1.0, help="每次请求间隔秒（反爬）")
    args = ap.parse_args()

    import psycopg2
    import requests
    conn = psycopg2.connect(connect_timeout=20, **load_db_conf())
    session = requests.Session()
    session.trust_env = False

    today = time.strftime("%Y-%m-%d")
    month = args.month or today[:7]
    fx = fx_now()
    print("月份 %s  汇率 %.4f  今天 %s" % (month, fx, today))

    def query_trades(end):
        with conn.cursor() as cur:
            cur.execute("""SELECT id, code, trade_date, side, shares, price, note
                           FROM sa_trades WHERE trade_date::date <= %s::date
                           ORDER BY trade_date, id""", (end,))
            return [{"id": r[0], "code": r[1], "trade_date": r[2], "side": r[3],
                     "shares": int(r[4]), "price": float(r[5]), "note": r[6]}
                    for r in cur.fetchall()]

    full_trades = query_trades("2100-01-01")
    series = daily_assets.build_series({
        "today": lambda: today,
        "fx": lambda: fx,
        "load_anchors": account_anchors.load_store,
        "query_trades": lambda end: full_trades,
        "list_flows": broker_cash.list_flows,
        "kline": kline,
    }, month=month, today=today)
    if not series.get("ready"):
        print("日级曲线不可用：%s" % series.get("error"))
        return 1
    rows = series.get("rows") or []
    print("交易日 %d 天" % len(rows))

    conn.execute(intraday_range.DDL)
    conn.commit()

    summary = []
    for i, r in enumerate(rows):
        d = str(r["date"])[:10]
        prev_row = rows[i - 1] if i > 0 else None
        close_pos = daily_assets._daily_positions(full_trades, [d]).get(d, {})
        trades_on_day = [{
            "code": t.get("code"), "side": t.get("side"), "price": t.get("price"),
            "shares": t.get("shares"), "hhmm": str(t.get("trade_date") or "")[11:16],
            "is_hk": intraday_range.intraday_assets.is_hk_code(t.get("code")),
        } for t in full_trades if str(t.get("trade_date") or "")[:10] == d]
        codes = sorted(set(close_pos) | {t["code"] for t in trades_on_day if t.get("code")})
        prices, missing_bars = {}, []
        for code in codes:
            bars = None
            with conn.cursor() as cur:
                cur.execute("""SELECT bar_time::text, close::float8 FROM sa_kline_minute
                               WHERE code = %s AND klt = %s AND bar_time::date = %s::date
                               ORDER BY bar_time""", (code, KLT, d))
                rows_b = cur.fetchall()
            if rows_b:
                bars = [{"t": str(x[0])[11:16], "c": float(x[1])} for x in rows_b]
            else:
                try:
                    raw = fetch_minute(secid_of(code), d, KLT, session)
                except Exception as exc:                    # noqa: BLE001
                    print("  [FAIL] %s %s 取分钟K失败: %s" % (code, d, str(exc)[:60]))
                    raw = []
                if raw:
                    save_bars(conn, code, KLT, d, raw)
                    conn.commit()
                    bars = [{"t": b["t"], "c": b["c"]} for b in raw]
                    time.sleep(args.delay)
                else:
                    missing_bars.append(code)
            if bars:
                prices[code] = [(b["t"], b["c"]) for b in bars]
        deps = {
            "trades_on_day": lambda: trades_on_day,
            "close_positions": lambda: close_pos,
            "close_cash_cny": lambda: float(r.get("cash_cny") or 0.0),
            "prev_close_total_cny": lambda: (float(prev_row["total_cny"]) if prev_row else None),
            "minute_prices": lambda code: prices.get(code) or [],
            "fx": lambda: fx,
            "now_hhmm": None,
            "codes_total": len(codes),
        }
        row = intraday_range.build_day(deps, d)
        ok = row.get("ready") and row.get("price_complete")
        if ok:
            intraday_range.save_row(conn, row)
            conn.commit()
        summary.append((d, row, ok))
        print("  %s  %s  峰值 %s @%s   最低 %s @%s   收盘 %s   覆盖 %s/%s%s"
              % (d, "OK " if ok else "缺价",
                 row.get("peak_total_cny"), row.get("peak_t"),
                 row.get("low_total_cny"), row.get("low_t"),
                 row.get("close_total_cny"),
                 row.get("codes_used"), row.get("codes_total"),
                 ("  缺: " + ",".join(row.get("missing_codes") or [])) if not ok else ""),
              flush=True)
    conn.close()
    bad = [s for s in summary if not s[2]]
    print("\n完成：%d 天算出，%d 天覆盖不全" % (len(summary) - len(bad), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
