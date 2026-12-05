import time, json
from datetime import datetime, timedelta, timezone
import psycopg2

CONF = dict(host="101.43.25.101", port=5432, user="jqeval",
            password="jqeval123", dbname="dify")
LOCAL = timezone(timedelta(hours=8))  # 北京时间

conn = psycopg2.connect(connect_timeout=20, **CONF)
conn.autocommit = True
cur = conn.cursor()
cur.execute("SET statement_timeout='120s'")

def show(label, sql, params=None):
    t = time.time()
    try:
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        print(f"[OK] {label} {round(time.time()-t,1)}s rows={len(rows)}", flush=True)
        return rows
    except Exception as e:
        print(f"[ERR] {label} {round(time.time()-t,1)}s {type(e).__name__}: {e}", flush=True)
        return None

now_utc = datetime.now(timezone.utc)
since_7d = (now_utc - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
print("now_utc", now_utc.isoformat(), "since_7d", since_7d, flush=True)

cols = ("run_id, run_type, code, name, trade_date, action, bias, price, cost, pnl_pct, "
        "edge_pct, threshold_pct, movable, net, why, created_at")
rows = show("tlog 7d", f"SELECT {cols} FROM sa_t_advisory_log "
                       "WHERE created_at >= %s ORDER BY created_at DESC, id DESC", (since_7d,))
if rows is not None:
    json.dump([[str(x) for x in r] for r in rows],
              open(r"D:\correct_your_life\stock-advisor\_tlog_rows7.json", "w", encoding="utf-8"),
              ensure_ascii=False)
    print("saved rows")

trades = show("sa_trades recent", "SELECT id, code, trade_date, side, shares, price, note, created_at "
                                  "FROM sa_trades ORDER BY trade_date DESC, id DESC LIMIT 60")
if trades:
    for r in trades:
        print("TRADE", r, flush=True)

cur.close(); conn.close()
