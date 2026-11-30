"""一次性只读排查：11-10 买入的 00100 MINIMAX 与 02513 智谱的真实流水。"""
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
cur.execute("""SELECT column_name, data_type FROM information_schema.columns
               WHERE table_name='sa_trades' ORDER BY ordinal_position""")
print("== sa_trades columns ==")
for r in cur.fetchall():
    print("  ", r[0], r[1])

for code in ("00100", "02513"):
    cur.execute("""SELECT id, trade_date, side, shares, price, note
                   FROM sa_trades WHERE code=%s ORDER BY trade_date, id""", (code,))
    print(f"\n== {code} 全部流水 ==")
    for r in cur.fetchall():
        print("  ", r[0], str(r[1])[:19], r[2], r[3], r[4], (r[5] or "")[:40])

cur.execute("""SELECT code, COUNT(*) FROM sa_trades
               WHERE trade_date::date BETWEEN DATE '2026-11-10' AND DATE '2026-11-20'
               GROUP BY code ORDER BY code""")
print("\n== 11-10~11-20 有成交的代码 ==")
for r in cur.fetchall():
    print("  ", r[0], r[1])
conn.close()
