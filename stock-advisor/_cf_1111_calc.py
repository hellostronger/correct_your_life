"""反事实：11-11 若把 11-10 买入的 2940 股 MINIMAX 全卖并全买智谱，到现在更差吗？

口径（严格闭合，避免"批次不可分"硬拆）：
  t0 = 2026-11-10 10:30:06（买 2940@174.6 落地），此前 00100 剩 20 股。
  t1 = 2026-11-20 收盘。现实里 t1 也正好剩 20 股 => 期初/期末持股相同，
      故 t0 之后 00100 全部买卖的净现金流 = 这波操作相对"不动"的真实盈亏。
  反事实：t0 买入不变；11-11 一次性卖 2940@180.1，回款按当日价全买智谱
      （整手 100 股，向下取整，余下留现金），之后持有到 t1，不再交易。
  两边都含老仓 20 股，其跌价相同，比较时抵消，不列入差额。
只读 DB 流水 + 已取行情，不写库。
"""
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

P_NOW_MM = 102.4        # 11-20 收盘 MINIMAX-W
P_NOW_ZP = 334.0        # 11-20 收盘 智谱
FX = 0.8509
T0 = "2026-11-10 10:30:06"
BUY_PX, BUY_SH = 174.6, 2940
PRINCIPAL = BUY_PX * BUY_SH
SELL_PX_1111 = 180.1    # 11-11 你自己真实卖 800 股的成交价，也等于当日收盘

conn = psycopg2.connect(connect_timeout=20, **conf)
cur = conn.cursor()
cur.execute("""SELECT trade_date, side, shares, price FROM sa_trades
               WHERE code='00100' ORDER BY trade_date, id""")
rows = [(str(r[0])[:19], r[1], int(r[2]), float(r[3])) for r in cur.fetchall()]
conn.close()

# ---- 现实：t0 之后 00100 全部流水 ----
after = [r for r in rows if r[0] >= T0]
before = [r for r in rows if r[0] < T0]
sh_before = sum(n if s == "buy" else -n for _, s, n, _ in before)
cf, sh = 0.0, sh_before
print(f"t0 之前持股 {sh_before} 股；t0 之后共 {len(after)} 笔")
print("\n== t0 之后 00100 真实流水（现金流：买负卖正） ==")
for d, s, n, p in after:
    delta = -n * p if s == "buy" else n * p
    cf += delta
    sh += n if s == "buy" else -n
    print(f"  {d}  {'买' if s=='buy' else '卖'} {n:>5}@{p:>7g}  现金流 {delta:>+12,.0f}  持股->{sh}")
real_oper = cf
print(f"\n期末持股 {sh} 股（与期初 {sh_before} 相同 → 现金流即真实盈亏）")
print(f"【现实】这波 00100 操作净盈亏 = {real_oper:+,.0f} HKD = {real_oper*FX:+,.0f} CNY")
legacy_drag = sh_before * (P_NOW_MM - BUY_PX)
print(f"  老仓 {sh_before} 股同期跌价 {legacy_drag:+,.0f} HKD（两边相同，比较时抵消）")
print(f"  含老仓的整票变化 = {real_oper + legacy_drag:+,.0f} HKD")

# ---- 死拿不动对照 ----
hold_forever = BUY_SH * P_NOW_MM - PRINCIPAL
print(f"\n【对照A】11-10 买了就死拿到今天：2940×{P_NOW_MM} = {BUY_SH*P_NOW_MM:,.0f}，"
      f"相对本金 {PRINCIPAL:,.0f} → {hold_forever:+,.0f} HKD = {hold_forever*FX:+,.0f} CNY")

# ---- 反事实 ----
proceeds = BUY_SH * SELL_PX_1111
print(f"\n11-11 全卖回款 2940×{SELL_PX_1111} = {proceeds:,.0f} HKD"
      f"（相对本金已实现 {proceeds-PRINCIPAL:+,.0f} HKD）")
print("\n== 反事实：回款全买智谱，按不同 11-11 买价，持有到 11-20 收盘 ==")
for label, b in (("15:47 你真实买价 498.6", 498.6), ("当日收盘 499.2", 499.2),
                 ("当日早盘买价 501.5", 501.5), ("当日最高 523.0", 523.0),
                 ("当日最低 454.2", 454.2)):
    lots = int(proceeds // (b * 100)) * 100
    cash_left = proceeds - lots * b
    end_value = lots * P_NOW_ZP + cash_left
    cf_pnl = end_value - PRINCIPAL          # 期末资产 - 期初本金
    gap = cf_pnl - real_oper                # 反事实 - 现实（负=反事实更差）
    gap_vs_hold = cf_pnl - hold_forever
    print(f"  {label:<24} 买 {lots:>4} 股@ {b:>6g}，余现金 {cash_left:>9,.0f}；"
          f"期末 {end_value:>9,.0f} → 净盈亏 {cf_pnl:>+10,.0f} HKD ({cf_pnl*FX:>+10,.0f} CNY)"
          f" | 比现实 {gap:>+10,.0f} HKD ({gap*FX:>+9,.0f} CNY)"
          f" | 比死拿 {gap_vs_hold:>+10,.0f} HKD")

print("\n注：智谱每手 100 股（流水均为 100 倍数），故向下取整；未计佣金/印花税/汇兑。")
