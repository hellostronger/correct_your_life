"""只读：查日K表 11 月覆盖率 + 当前持仓代码，判断能否本地批量取价。"""
from __future__ import annotations
import pathlib
import psycopg2

BASE = pathlib.Path(__file__).resolve().parent
m = {"DB_HOST": "host", "DB_PORT": "port", "DB_USERNAME": "user",
     "DB_PASSWORD": "password", "DB_DATABASE": "dbname"}
conf = {"host": "127.0.0.1", "port": 5432, "user": "postgres", "password": "", "dbname": "postgres"}
for line in (BASE.parent / ".env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if "=" in line and not line.startswith("#"):
        k, _, v = line.partition("=")
        if k.strip() in m:
            key = m[k.strip()]
            conf[key] = int(v.strip()) if key == "port" else v.strip()
conn = psycopg2.connect(connect_timeout=20, **conf)
cur = conn.cursor()

for tbl in ("sa_market_kline", "sa_hk_kline"):
    cur.execute(f"""SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date)
                    FROM {tbl}""")
    print(tbl, "全表:", cur.fetchone())
    cur.execute(f"""SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date)
                    FROM {tbl} WHERE trade_date BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'""")
    print(tbl, "11月:", cur.fetchone())
    cur.execute(f"""SELECT code, COUNT(*), MIN(trade_date), MAX(trade_date) FROM {tbl}
                    WHERE trade_date BETWEEN DATE '2026-11-01' AND DATE '2026-11-30'
                    GROUP BY code ORDER BY code LIMIT 60""")
    rows = cur.fetchall()
    print(tbl, "11月有数据的代码数:", len(rows))
    for r in rows[:50]:
        print("   ", r)

cur.execute("""SELECT code, SUM(CASE WHEN side='buy' THEN shares ELSE -shares END) AS net
               FROM sa_trades WHERE trade_date::date >= DATE '2026-11-01'
               GROUP BY code HAVING SUM(CASE WHEN side='buy' THEN shares ELSE -shares END) <> 0
               ORDER BY code""")
print("\n11月内有异动的代码:", cur.fetchall())
cur.execute("""SELECT code, SUM(CASE WHEN side='buy' THEN shares ELSE -shares END) AS net
               FROM sa_trades GROUP BY code
               HAVING SUM(CASE WHEN side='buy' THEN shares ELSE -shares END) > 0 ORDER BY code""")
allpos = cur.fetchall()
print("\n当前持仓代码数:", len(allpos))
print([r[0] for r in allpos])
conn.close()
