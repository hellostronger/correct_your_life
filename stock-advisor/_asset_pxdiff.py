"""定位：日K收盘价 vs /api/holdings 实时价，逐票找 11-20 市值差。"""
from __future__ import annotations
import json
import pathlib
import urllib.parse
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent
SVC = "http://101.43.25.101:8080"
FX = 0.8509


def svc(path, params, timeout=40):
    with urllib.request.urlopen(SVC + path + "?" + urllib.parse.urlencode(params), timeout=timeout) as r:
        return json.load(r)


with urllib.request.urlopen("http://127.0.0.1:8686/api/holdings", timeout=120) as r:
    hs = json.load(r)


def tx(code):
    if len(code) == 5 and code.isdigit():
        return "hk" + code
    return ("sh" if code[0] in "695" else "sz") + code


def secid(sym):
    if sym.startswith("hk"):
        return "116." + sym[2:]
    return ("1." if sym.startswith("sh") else "0.") + sym[2:]


tot_k, tot_q = 0.0, 0.0
for it in hs:
    if (it.get("net_shares") or 0) <= 0:
        continue
    code, sh = it["code"], it["net_shares"]
    qpx = float(it["price"])
    ks = svc("/kline", {"secid": secid(tx(code)), "days": 30,
                        "fields": "f51,f53", "source": "auto"}).get("klines") or []
    last = [k for k in ks if k.startswith("2026-11-20")]
    kpx = float(last[-1].split(",")[1]) if last else None
    f = FX if len(code) == 5 and code.isdigit() else 1.0
    vk = sh * (kpx or 0) * f
    vq = sh * qpx * f
    tot_k += vk
    tot_q += vq
    if kpx is None or abs(kpx - qpx) > 1e-6:
        print(f"  {code} 股数 {sh:>6} 实时 {qpx:>9g} 日K {kpx} 差市值 {(vk-vq):>+10,.2f} CNY")
print(f"\n合计 日K {tot_k:,.2f}  实时 {tot_q:,.2f}  差 {tot_k-tot_q:+,.2f}")
print("/api/account-anchors holdings_mv_cny 应为", round(tot_q, 2))
