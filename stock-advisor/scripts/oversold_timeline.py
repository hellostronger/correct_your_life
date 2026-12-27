# -*- coding: utf-8 -*-
"""超跌三维度的时间轴扫描（2026-12-27）—— 看这套口径在真行情里什么样。

不是一次性探针：这是「超跌判定到底在什么时候响」的体检表，
每个交易日一行，三维度各自成立/不成立 + 关键数字。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import oversold  # noqa: E402

sys.path.insert(0, str(BASE / "scripts"))
from fetch_hk_valuation import load_db_conf  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", default="00100")
    ap.add_argument("--clear-price", type=float, default=0.0)
    ap.add_argument("--from", dest="dfrom", default="")
    ap.add_argument("--to", dest="dto", default="")
    ap.add_argument("--market", default="")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(connect_timeout=20, **load_db_conf())
    table = "sa_hk_kline" if (args.market or
                              ("hk" if oversold.is_hk_code(args.code) else "a")) == "hk" \
        else "sa_market_kline"
    with conn.cursor() as cur:
        sql = "SELECT trade_date, close FROM %s WHERE code = %%s" % table
        q = [args.code]
        if args.dfrom:
            sql += " AND trade_date >= %s"
            q.append(args.dfrom)
        if args.dto:
            sql += " AND trade_date <= %s"
            q.append(args.dto)
        sql += " ORDER BY trade_date"
        cur.execute(sql, tuple(q))
        rows = cur.fetchall()
    if args.limit:
        rows = rows[-args.limit:]
    print("日期        收盘     D1自身跌幅      D2同行相对              D3自身估值           结论")
    print("-" * 108)
    for d, close in rows:
        d = str(d)[:10]
        res = oversold.evaluate_code(conn, args.code, price=float(close),
                                     clear_price=args.clear_price or None,
                                     as_of=d, market=args.market)
        dims = res.get("dims") or {}
        d1 = dims.get("self_drop") or {}
        d2 = dims.get("peer_relative") or {}
        d3 = dims.get("valuation") or {}
        t1 = d1.get("detail") or {}
        t2 = d2.get("detail") or {}
        t3 = d3.get("detail") or {}
        s1 = "OK " if d1.get("ok") else ("no " if d1.get("data_ok") else "?? ")
        s2 = "OK " if d2.get("ok") else ("no " if d2.get("data_ok") else "?? ")
        s3 = "OK " if d3.get("ok") else ("no " if d3.get("data_ok") else "?? ")
        print("%s %8.2f  %s dd20=%-7s %s rel=%-7s rk=%-5s %s %-6s pctl=%-5s  %s %d"
              % (d, float(close), s1,
                 ("%.1f" % t1["dd20"]) if t1.get("dd20") is not None else "-",
                 s2,
                 ("%.1f" % t2["rel_return"]) if t2.get("rel_return") is not None else "-",
                 ("%.0f" % t2["rank_pct"]) if t2.get("rank_pct") is not None else "-",
                 s3, (t3.get("metric") or "-"),
                 ("%.0f" % t3["own_pct"]) if t3.get("own_pct") is not None else "-",
                 "超跌成立" if res.get("ok") else "不成立",
                 int(res.get("score") or 0)))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
