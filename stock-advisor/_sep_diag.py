# -*- coding: utf-8 -*-
"""诊断：归因加总与 daily_pnl 月度差异来源。只读。"""
import sys, os, json
BASE = r"D:\correct_your_life\stock-advisor"
os.chdir(BASE); sys.path.insert(0, BASE)
os.environ["NO_PROXY"] = "*"; os.environ["no_proxy"] = "*"
sys.sa_bootstrap_done = True
import app, psycopg2

conn = psycopg2.connect(**{k: v for k, v in app.DB_CONF.items() if k != "password"},
                        password=app.DB_CONF["password"])
cur = conn.cursor()
cur.execute("SELECT date::text, holdings_mv_cny::float8, cash_cny::float8, total_cny::float8,"
            " day_pnl_cny::float8, net_ext_flow_cny::float8 FROM sa_daily_pnl"
            " WHERE month IN ('2026-08','2026-09') ORDER BY date")
rows = cur.fetchall()
cur.execute("SELECT month, trading_days::float8, fx::float8 FROM sa_daily_pnl_month ORDER BY month")
print("month meta:", cur.fetchall(), flush=True)
print("date        mv          cash        total       day_pnl     ext_flow", flush=True)
for r in rows:
    print(f"{r[0]} {r[1]:10.1f} {r[2]:10.1f} {r[3]:10.1f} "
          f"{(r[4] if r[4] is not None else float('nan')):10.1f} {r[5]:10.1f}", flush=True)
sep = [r for r in rows if r[0].startswith("2026-09")]
aug = [r for r in rows if r[0].startswith("2026-08")]
print("\nSep rows =", len(sep), " sum day_pnl =", round(sum(r[4] or 0 for r in sep), 2),
      " sum ext_flow =", round(sum(r[5] or 0 for r in sep), 2), flush=True)
print("Aug last =", aug[-1] if aug else None, flush=True)
if sep and aug:
    print("total(9/30)-total(8/last) =", round(sep[-1][3] - aug[-1][3], 2), flush=True)
    print("mv(9/30)-mv(8/last)       =", round(sep[-1][1] - aug[-1][1], 2), flush=True)
    print("cash(9/30)-cash(8/last)   =", round(sep[-1][2] - aug[-1][2], 2), flush=True)
conn.close()
os._exit(0)
