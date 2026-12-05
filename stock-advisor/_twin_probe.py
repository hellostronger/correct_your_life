# -*- coding: utf-8 -*-
"""临时只读脚本：直接查 PG，算近一个月做T胜率（不写任何数据）。"""
import json, time
from datetime import datetime, timedelta, timezone
import psycopg2
import psycopg2.extras

CONF = dict(host="101.43.25.101", port=5432, user="jqeval",
            password="jqeval123", dbname="dify")

t0 = time.time()
conn = psycopg2.connect(connect_timeout=15, **CONF)
conn.autocommit = True
cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
cur.execute("SET statement_timeout='60s'")
print("connected in", round(time.time() - t0, 1), "s", flush=True)

cur.execute("SELECT now() AS db_now, current_setting('TimeZone') AS tz")
print("db:", dict(cur.fetchone()), flush=True)

cur.execute("SELECT count(*) AS n, min(trade_date) AS mn, max(trade_date) AS mx FROM sa_trades")
print("sa_trades:", dict(cur.fetchone()), flush=True)

cur.execute("SELECT count(*) AS n, min(created_at) AS mn, max(created_at) AS mx FROM sa_t_advisory_log")
print("sa_t_advisory_log:", dict(cur.fetchone()), flush=True)

cur.close()
conn.close()
print("done", round(time.time() - t0, 1), "s", flush=True)
