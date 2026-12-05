"""临时只读脚本：直接从云库读 sa_t_advisory_log（MCP 通道超时的备用路径）。"""
import json
import os
import pathlib
import sys
from datetime import datetime, timedelta

import psycopg2

ROOT = pathlib.Path(r"D:\correct_your_life\stock-advisor")
conf = {
    "host": os.environ.get("DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("DB_PORT", "5432")),
    "user": os.environ.get("DB_USERNAME", "postgres"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "dbname": os.environ.get("DB_DATABASE", "postgres"),
}
env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" not in line or line.startswith("#"):
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if k == "DB_HOST":
            conf["host"] = v
        elif k == "DB_PORT":
            conf["port"] = int(v)
        elif k == "DB_USERNAME":
            conf["user"] = v
        elif k == "DB_PASSWORD":
            conf["password"] = v
        elif k == "DB_DATABASE":
            conf["dbname"] = v

days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
print("DB host:", conf["host"], "db:", conf["dbname"], "since:", since, flush=True)

conn = psycopg2.connect(connect_timeout=20, **conf)
conn.autocommit = True
cur = conn.cursor()
cur.execute(
    "SELECT run_id, run_type, code, name, trade_date, action, bias, price, cost, "
    "pnl_pct, edge_pct, threshold_pct, net, layer, movable, base_shares, pending, "
    "stabilizing, why, created_at, detail "
    "FROM sa_t_advisory_log WHERE created_at >= %s "
    "ORDER BY created_at DESC, id DESC",
    (since,),
)
rows = cur.fetchall()
print("ROWS:", len(rows), flush=True)
cols = [d[0] for d in cur.description]
out = []
for r in rows:
    d = dict(zip(cols, r))
    det = d.pop("detail", None)
    d["_detail_keys"] = list(det.keys()) if isinstance(det, dict) else None
    out.append(d)
print(json.dumps(out, ensure_ascii=False, default=str, indent=1))
cur.close()
conn.close()
