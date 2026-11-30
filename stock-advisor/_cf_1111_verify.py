"""交叉验证：t0 分界点累计 + 之后变化 == /api/holdings 的整票累计总盈亏。"""
from __future__ import annotations
import pathlib, json, urllib.request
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

T0, P_T0, P_NOW = "2026-11-10 10:30:06", 174.6, 102.4
conn = psycopg2.connect(connect_timeout=20, **conf)
cur = conn.cursor()
cur.execute("""SELECT trade_date, side, shares, price FROM sa_trades
               WHERE code='00100' ORDER BY trade_date, id""")
rows = [(str(r[0])[:19], r[1], int(r[2]), float(r[3])) for r in cur.fetchall()]
conn.close()

net, avg, realized = 0, 0.0, 0.0
for d, s, n, p in rows:
    if d > T0:
        break
    if s == "buy":
        avg = (avg * net + p * n) / (net + n)
        net += n
    else:
        realized += (p - avg) * n
        net -= n
t0_total = realized + net * (P_T0 - avg)
# 标准恒等式：整票累计总盈亏 = 全历史现金流之和 + 期末持股×现价
all_cf = sum((-n * p if s == "buy" else n * p) for d, s, n, p in rows)
end_shares = sum((n if s == "buy" else -n) for d, s, n, p in rows)
after_total = all_cf + end_shares * P_NOW
after_cf = sum((-n * p if s == "buy" else n * p) for d, s, n, p in rows if d >= T0)
sh_before = sum((n if s == "buy" else -n) for d, s, n, p in rows if d < T0)
print(f"t0 之前老仓 {sh_before} 股，t0 时刻持股 {net}，"
      f"全历史净现金流 {all_cf:+,.2f}，期末持股 {end_shares}，t0 后现金流 {after_cf:+,.2f}")
# 全历史累计 = t0 累计 + 老仓跌价 + t0 后操作盈亏
print(f"t0 累计 + 老仓跌价 + t0 后操作 = {t0_total + sh_before*(P_NOW-P_T0) + after_cf:+,.2f} HKD")
print(f"整票累计总盈亏（恒等式） = {after_total:+,.2f} HKD")

with urllib.request.urlopen("http://127.0.0.1:8686/api/holdings", timeout=120) as r:
    hs = json.load(r)
for it in hs:
    if str(it.get("code")) in ("00100", "02513"):
        print(f"/api/holdings {it['code']}: 已实现 {it['realized_pnl']:+,.2f} "
              f"浮亏 {it['pnl']:+,.2f} 累计总盈亏 {it['total_pnl']:+,.2f} HKD "
              f"({it['total_pnl_cny']:+,.2f} CNY)")
        if it["code"] == "00100":
            print(f"  闭合差 = {after_total - it['total_pnl']:+,.4f} HKD（应≈0）")
