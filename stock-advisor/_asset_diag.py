"""排查：11 月逐日现金流明细 + 账户锚点现值 + holdings 总市值。"""
from __future__ import annotations
import json
import pathlib
import urllib.request
import psycopg2
import account_anchors
import broker_cash
import daily_assets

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

FX = 0.8509
conn = psycopg2.connect(connect_timeout=20, **conf)
cur = conn.cursor()
cur.execute("""SELECT trade_date::date, code, side, shares, price FROM sa_trades
               WHERE trade_date::date BETWEEN DATE '2026-11-01' AND DATE '2026-11-20'
               ORDER BY trade_date, id""")
rows = cur.fetchall()
conn.close()
tf = daily_assets._trade_flow_cny(
    [{"date": r[0].isoformat(), "code": r[1], "side": r[2], "shares": r[3], "price": float(r[4])} for r in rows], FX)
ef = daily_assets._ext_flow_cny(broker_cash.list_flows(), FX)
print("== 11 月逐日（买负卖正，折 CNY） ==")
for d in sorted(set(tf) | {k for k in ef if k.startswith("2026-11")}):
    print(f"  {d} 交易净流 {tf.get(d,0):>+12,.2f}  出入金 {ef.get(d,0):>+12,.2f}  合计 {tf.get(d,0)+ef.get(d,0):>+12,.2f}")
print("\n== 11-10 明细 ==")
for r in rows:
    if r[0].isoformat() == "2026-11-10":
        amt = r[3]*float(r[4])*(FX if daily_assets.is_hk_code(r[1]) else 1)
        print(f"  {r[1]} {r[2]:>4} {r[3]:>6}@{r[4]} -> {amt:>+12,.2f}")

print("\n== 11 月银证转账 ==")
for f in sorted(broker_cash.list_flows(), key=lambda x: x["date"]):
    if f["date"][:10].startswith("2026-11"):
        print("  ", f["date"], f["side"], f["amount"], f["currency"], (f.get("note") or "")[:50])

with urllib.request.urlopen("http://127.0.0.1:8686/api/account-anchors", timeout=120) as r:
    av = json.load(r)
print("\n== /api/account-anchors computed ==")
print(json.dumps(av.get("computed"), ensure_ascii=False, indent=2))
with urllib.request.urlopen("http://127.0.0.1:8686/api/holdings", timeout=120) as r:
    hs = json.load(r)
print("\n== /api/holdings 总市值 ==", round(sum(i.get("market_value_cny") or 0 for i in hs), 2),
      "持仓只数", len([i for i in hs if i.get("net_shares", 0) > 0]))
