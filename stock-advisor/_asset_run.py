"""离线直跑 build_series（不 import app，避免启动副作用），检查真实 11 月结果。"""
from __future__ import annotations
import json
import pathlib
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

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

SVC = "http://101.43.25.101:8080"
TODAY = "2026-11-20"
MONTH = "2026-11"


def svc(path, params, timeout=40):
    url = SVC + path + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


fx = float(svc("/quote", {"symbols": "whHKDCNY"})["quotes"]["whHKDCNY"]["price"])
print("fx", fx)


def q_trades(end):
    conn = psycopg2.connect(connect_timeout=20, **conf)
    cur = conn.cursor()
    cur.execute("""SELECT id, code, trade_date::date, side, shares, price FROM sa_trades
                   WHERE trade_date::date <= %s::date ORDER BY trade_date, id""", (end,))
    rows = [{"id": r[0], "code": r[1], "date": r[2].isoformat(), "side": r[3],
             "shares": int(r[4]), "price": float(r[5])} for r in cur.fetchall()]
    conn.close()
    return rows


def tx_symbol(code):
    if len(code) == 5 and code.isdigit():
        return "hk" + code
    return ("sh" if code[0] in "695" else "sz") + code


def em_secid(sym):
    if sym.startswith("hk"):
        return "116." + sym[2:]
    return ("1." if sym.startswith("sh") else "0.") + sym[2:]


_cache = {}


def kline(code):
    if code in _cache:
        return _cache[code]
    d = svc("/kline", {"secid": em_secid(tx_symbol(code)), "days": 160,
                       "fields": "f51,f53", "source": "auto"})
    lines = d.get("klines") or []
    _cache[code] = lines
    return lines


deps = {
    "today": lambda: TODAY,
    "fx": lambda: fx,
    "load_anchors": account_anchors.load_store,
    "query_trades": q_trades,
    "list_flows": broker_cash.list_flows,
    "kline": kline,
}
t = time.time()
out = daily_assets.build_series(deps, month=MONTH, today=TODAY)
print("耗时 %.2fs" % (time.time() - t))
for k in ("ready", "error", "start", "end", "trading_days", "missing_codes",
          "price_complete", "peak", "lowest", "month_change_cny", "month_change_pct"):
    print(k, "=", out.get(k))
print("\n== 每日 ==")
for r in out.get("rows", []):
    print(f"  {r['date']}  市值 {r['holdings_mv_cny']:>12,.2f}  现金 {r['cash_cny']:>11,.2f}"
          f"  总资产 {r['total_cny']:>12,.2f}  日变 {r['day_change_cny']}")
print("\n== 价格覆盖 ==", len(_cache), "只")
for c in sorted(_cache):
    dates, px = daily_assets.parse_klines(_cache[c])
    nov = [d for d in dates if d.startswith(MONTH)]
    print(f"  {c}: 11月 {len(nov)} 根, 首 {nov[0] if nov else '-'} 末 {nov[-1] if nov else '-'}")
