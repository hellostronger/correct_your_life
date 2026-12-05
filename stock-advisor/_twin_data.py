# -*- coding: utf-8 -*-
"""只读脚本：拿近一个月做T相关真实数据（trades + 行情 + 建议日志），输出 JSON。"""
import json, sys, os
from datetime import datetime, timedelta, timezone
import psycopg2
import psycopg2.extras

sys.path.insert(0, r"D:\correct_your_life\stock-advisor")
os.chdir(r"D:\correct_your_life\stock-advisor")

CONF = dict(host="101.43.25.101", port=5432, user="jqeval",
            password="jqeval123", dbname="dify")
CST = timezone(timedelta(hours=8))
OUT = r"D:\correct_your_life\stock-advisor\_twin_data.json"

conn = psycopg2.connect(connect_timeout=15, **CONF)
conn.autocommit = True
cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
cur.execute("SET statement_timeout='60s'")

# 表清单
cur.execute("""SELECT table_name FROM information_schema.tables
               WHERE table_schema='public' AND (table_name LIKE '%%trade%%'
                   OR table_name LIKE '%%paper%%' OR table_name LIKE '%%t_%%')
               ORDER BY table_name""")
tables = [r["table_name"] for r in cur.fetchall()]
print("tables:", tables, flush=True)

# 全量流水
cur.execute("""SELECT t.id, t.code, t.trade_date, t.side, t.shares, t.price, t.note,
                      t.created_at, t.strategy_id,
                      s.name AS strategy_name, s.kind AS strategy_kind
               FROM sa_trades t LEFT JOIN sa_strategies s ON s.id = t.strategy_id
               ORDER BY t.trade_date, t.id""")
trades = []
for r in cur.fetchall():
    d = dict(r)
    d["trade_date"] = d["trade_date"].isoformat(sep=" ")
    d["price"] = float(d["price"])
    d["shares"] = int(d["shares"])
    trades.append(d)

# 股票名称
names = {}
for tbl, col in (("sa_stocks", "name"),):
    try:
        cur.execute("SELECT code, %s FROM %s" % (col, tbl))
        for r in cur.fetchall():
            names[str(r["code"])] = r[col]
    except Exception as exc:
        print("names fail", tbl, exc, flush=True)

cur.close(); conn.close()

# 行情（经 101）
quotes = {}
fx = None
try:
    import market_data
    codes = sorted({t["code"] for t in trades})
    syms = []
    def tx(c):
        if len(c) == 5 and c.isdigit():
            return "hk" + c
        if c.startswith(("6", "9", "5")):
            return "sh" + c
        return "sz" + c
    syms = [tx(c) for c in codes]
    payload = market_data.service_get("/quote", {"symbols": ",".join(syms)}, timeout=30)
    q = payload.get("quotes") or {}
    inv = {tx(c): c for c in codes}
    for s, item in q.items():
        if item and not item.get("error") and inv.get(s):
            quotes[inv[s]] = {"price": item.get("price"), "name": item.get("name"),
                              "pct": item.get("pct"), "time": item.get("time")}
    fxq = market_data.service_get("/quote", {"symbols": "whHKDCNY"}, timeout=15)
    fq = (fxq.get("quotes") or {}).get("whHKDCNY") or {}
    fx = float(fq.get("price")) if fq.get("price") else None
except Exception as exc:
    print("quote fail:", type(exc).__name__, exc, flush=True)

print("quotes:", len(quotes), "fx:", fx, flush=True)

data = {"now_utc": datetime.now(timezone.utc).isoformat(),
        "trades": trades, "names": names, "quotes": quotes, "fx": fx,
        "tables": tables}
with open(OUT, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=1, default=str)
print("saved", OUT, flush=True)
