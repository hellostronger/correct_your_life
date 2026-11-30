# -*- coding: utf-8 -*-
"""9月逐股盈亏归因（临时分析脚本）。

口径与 daily_pnl 完全一致：
  个股9月盈亏 = 期末(9/30)持仓市值 - 期初(8/31)持仓市值 - 9月净买入资金
  港股按当前 fx 折 CNY；价格取 <= 当日最后一根前复权日K（和 /api/daily-pnl 同源）。
  所有个股加总应 ≈ 月度 pnl（-216,785.66）。
不写库、不写侧车，纯只读。
"""
import sys, os, json
from bisect import bisect_right

BASE = r"D:\correct_your_life\stock-advisor"
os.chdir(BASE)
sys.path.insert(0, BASE)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
sys.sa_bootstrap_done = True  # 跳过 init_db 和守护线程，只读分析

import app
import daily_assets as da

fx = app._ts_fx()[0]
trades = app._query_trades(end="2100-01-01")

D0, D1 = "2026-08-31", "2026-09-30"
pos = da._daily_positions(trades, [D0, D1])
p0, p1 = pos[D0], pos[D1]
codes = sorted(set(p0) | set(p1))

px_map = {}
for c in codes:
    try:
        dates, px = da.parse_klines(app._da_kline(c))
        px_map[c] = (dates, px)
    except Exception as exc:
        print("KLINE_FAIL", c, type(exc).__name__, exc, flush=True)
        px_map[c] = ([], {})

def close_on(code, d):
    dates, px = px_map.get(code, ([], {}))
    i = bisect_right(dates, d) - 1
    return px[dates[i]] if i >= 0 else None

def mult(code):
    return fx if da.is_hk_code(code) else 1.0

# 9月逐股净交易现金流（卖正买负，港股折 CNY）—— 与 daily_assets._trade_flow_cny 同口径
netbuy = {}
sep_detail = {}
for t in trades:
    d = str(t.get("trade_date") or "")[:10]
    if not (D0 < d <= D1):
        continue
    c = t["code"]
    amt = float(t["shares"]) * float(t["price"]) * mult(c)
    netbuy[c] = netbuy.get(c, 0.0) + (-amt if t["side"] == "buy" else amt)
    sep_detail.setdefault(c, []).append(
        (d, t["side"], int(t["shares"]), float(t["price"])))

rows = []
missing = []
for c in codes:
    q0, q1 = p0.get(c, 0), p1.get(c, 0)
    P0, P1 = close_on(c, D0), close_on(c, D1)
    if P0 is None or P1 is None:
        missing.append((c, P0, P1))
        continue
    m = mult(c)
    mv0, mv1 = q0 * P0 * m, q1 * P1 * m
    nb = netbuy.get(c, 0.0)
    pnl = mv1 - mv0 + nb
    px_eff = q0 * (P1 - P0) * m  # 期初持仓的纯价格效应（辅助判断）
    rows.append({
        "code": c, "q0": q0, "q1": q1,
        "P0": round(P0, 4), "P1": round(P1, 4),
        "chg_pct": round((P1 / P0 - 1) * 100, 2),
        "mv0": round(mv0, 2), "mv1": round(mv1, 2),
        "net_buy": round(nb, 2), "pnl": round(pnl, 2),
        "px_eff": round(px_eff, 2), "trade_eff": round(pnl - px_eff, 2),
        "sep_trades": sep_detail.get(c, []),
    })

rows.sort(key=lambda r: r["pnl"])
total = round(sum(r["pnl"] for r in rows), 2)
print("FX =", fx, " codes =", len(codes), " missing price =", missing, flush=True)
print("=" * 118, flush=True)
hdr = ("code      q0     q1     P0       P1      chg%     mv0        mv1      净卖出流入 "
       "盈亏(¥)    价格效应  交易效应")
print(hdr, flush=True)
for r in rows:
    print(f"{r['code']:8s} {r['q0']:6d} {r['q1']:6d} {r['P0']:8.3f} {r['P1']:8.3f} "
          f"{r['chg_pct']:7.2f} {r['mv0']:10.1f} {r['mv1']:10.1f} {r['net_buy']:10.1f} "
          f"{r['pnl']:10.1f} {r['px_eff']:9.1f} {r['trade_eff']:9.1f}", flush=True)
print("=" * 118, flush=True)
print("TOTAL attribution =", total, " (daily_pnl 9月 = -216785.66)", flush=True)
print("DIFF =", round(total - (-216785.66), 2), flush=True)
print("\n9月有交易的股票明细：", flush=True)
for c, ds in sep_detail.items():
    print(" ", c, ds, flush=True)

json.dump({"fx": fx, "total": total, "rows": rows, "missing": missing},
          open(os.path.join(BASE, "_sep_attribution.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
sys.stdout.flush()
os._exit(0)
