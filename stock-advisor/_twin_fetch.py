# -*- coding: utf-8 -*-
"""临时只读脚本：拉近一个月做T相关数据（advisory log + trades），只读不写。"""
import json
from datetime import datetime, timedelta, timezone
import psycopg2
import psycopg2.extras

CONF = dict(host="101.43.25.101", port=5432, user="jqeval",
            password="jqeval123", dbname="dify")
CST = timezone(timedelta(hours=8))

conn = psycopg2.connect(connect_timeout=15, **CONF)
conn.autocommit = True
cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
cur.execute("SET statement_timeout='90s'")

now_utc = datetime.now(timezone.utc)
since_utc = now_utc - timedelta(days=30)
print("now_utc", now_utc.isoformat(), "since", since_utc.isoformat(), flush=True)

# 1) advisory log: 近 30 天按 action 汇总
cur.execute("""
SELECT action, count(*) AS n,
       count(pnl_pct) AS n_pnl,
       sum(CASE WHEN pnl_pct > 0 THEN 1 ELSE 0 END) AS n_win_pnl,
       round(avg(pnl_pct)::numeric, 4) AS avg_pnl,
       min(created_at) AS mn, max(created_at) AS mx
FROM sa_t_advisory_log
WHERE created_at >= %s
GROUP BY action ORDER BY n DESC
""", (since_utc,))
print("--- action summary 30d ---", flush=True)
for r in cur.fetchall():
    d = dict(r)
    for k in ("mn", "mx"):
        if d[k]:
            d[k] = d[k].astimezone(CST).strftime("%m-%d %H:%M")
    print(d, flush=True)

# 2) T 动作逐条（action in t_sell/t_buy），看 pnl_pct/edge/why 语义
cur.execute("""
SELECT created_at, run_id, run_type, code, name, action, bias, price, cost,
       pnl_pct, edge_pct, threshold_pct, movable, net, why
FROM sa_t_advisory_log
WHERE created_at >= %s AND action IN ('t_sell','t_buy')
ORDER BY created_at DESC LIMIT 40
""", (since_utc,))
rows = cur.fetchall()
print("--- t_sell/t_buy rows (latest 40) ---", flush=True)
for r in rows:
    d = dict(r)
    d["created_at"] = d["created_at"].astimezone(CST).strftime("%m-%d %H:%M")
    print(json.dumps(d, ensure_ascii=False, default=str), flush=True)

# 3) 近 45 天实盘流水（含 note）
cur.execute("""
SELECT t.id, t.code, t.trade_date, t.side, t.shares, t.price, t.note, t.created_at,
       s.name AS strategy_name, s.kind AS strategy_kind
FROM sa_trades t LEFT JOIN sa_strategies s ON s.id = t.strategy_id
WHERE t.trade_date >= %s ORDER BY t.trade_date, t.id
""", (now_utc - timedelta(days=45),))
trades = cur.fetchall()
print("--- trades last 45d ---", flush=True)
for r in trades:
    d = dict(r)
    d["trade_date"] = str(d["trade_date"])
    print(json.dumps(d, ensure_ascii=False, default=str), flush=True)

cur.close()
conn.close()
print("done", flush=True)
