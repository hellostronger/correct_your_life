"""只读：取两票现价/11月日K/汇率，以及 /api/holdings 的累计总盈亏口径。"""
from __future__ import annotations
import json
import urllib.parse
import urllib.request

SVC = "http://101.43.25.101:8080"
LOCAL = "http://127.0.0.1:8686"


def get(base, path, params, timeout=60):
    url = base + path + "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


q = get(SVC, "/quote", {"symbols": "hk00100,hk02513,whHKDCNY"})["quotes"]
for k in ("hk00100", "hk02513", "whHKDCNY"):
    print(k, json.dumps(q[k], ensure_ascii=False))

for secid, name in (("116.00100", "MINIMAX"), ("116.02513", "智谱")):
    ks = get(SVC, "/kline", {"secid": secid, "days": 30,
                             "fields": "f51,f52,f53,f54,f55", "source": "auto"})["klines"]
    print(f"\n== {name} 11-10 起日K (date,open,close,high,low) ==")
    for k in ks:
        p = k.split(",")
        if p[0] >= "2026-11-10":
            print("  ", p[0], p[1], p[2], p[3], p[4])

try:
    h = get(LOCAL, "/api/holdings", {}, timeout=120)
    rows = h if isinstance(h, list) else h.get("holdings", h.get("data", []))
    print("\n== /api/holdings 中 00100 / 02513 ==")
    for it in rows:
        if str(it.get("code")) in ("00100", "02513"):
            print("  ", json.dumps(it, ensure_ascii=False, default=str))
    print("\n== holdings 汇总键 ==", list(h.keys()) if isinstance(h, dict) else "list")
except Exception as e:
    print("holdings 取数失败:", repr(e))
