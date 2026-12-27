# -*- coding: utf-8 -*-
"""原页时刻**定位器** —— 把页面里带上下文的时刻原文抠出来（带来源标签）。

比 event_probe 更细：event_probe 只说「页面里有 2026-11-10 23:16」，
这个脚本说「这句话出现在哪个标签/变量旁边」，便于判断它到底是
**发稿时刻**还是别的日期（版权年、相关阅读…）。
"""
from __future__ import annotations

import json
import re
import sys

sys.path.insert(0, "/opt/stock-advisor")
import requests  # noqa: E402

UA_DESKTOP = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"),
              "Accept-Language": "zh-CN,zh;q=0.9"}
UA_MOBILE = {"User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148"),
             "Accept-Language": "zh-CN,zh;q=0.9"}

# (标签, 正则) —— 标签是人看的口径说明
PATS = [
    ("datePublished", re.compile(r'datePublished.{0,60}', re.I)),
    ("dateModified", re.compile(r'dateModified.{0,60}', re.I)),
    ("pubDate/publishTime", re.compile(r'(?:pubDate|publishTime|publish_time|pubtime|pubTime).{0,70}', re.I)),
    ("time变量", re.compile(r'(?:var|let|const)\s+\w*time\w*\s*=.{0,70}', re.I)),
    ("ct变量", re.compile(r'["\']?ct["\']?\s*[:=].{0,50}')),
    ("meta时间", re.compile(r'<meta[^>]*(?:time|date|datePublished|publish)[^>]{0,120}>', re.I)),
    ("中文年月日", re.compile(r'.{0,40}20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日.{0,40}')),
    ("ISO日期", re.compile(r'.{0,30}20\d{2}-\d{2}-\d{2}[ T]\d{2}:\d{2}.{0,30}')),
    ("斜杠日期", re.compile(r'.{0,30}20\d{2}/\d{2}/\d{2}.{0,30}')),
]

MOBILE_HOSTS = ("mp.weixin.qq.com", "baijiahao.baidu.com", "m.jrj.com.cn", "m.cnstock.com")


def probe(item: dict) -> dict:
    url = item.get("url") or ""
    ua = UA_MOBILE if any(h in url for h in MOBILE_HOSTS) else UA_DESKTOP
    rec = {"key": item.get("key") or url, "url": url, "hits": []}
    try:
        r = requests.get(url, headers=ua, timeout=25)
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
            r.encoding = "utf-8"
        html = r.text
        rec["status"] = r.status_code
        rec["len"] = len(html)
        seen = set()
        for label, pat in PATS:
            n = 0
            for m in pat.finditer(html):
                s = " ".join(m.group(0).split())
                if s in seen:
                    continue
                seen.add(s)
                rec["hits"].append({"tag": label, "ctx": s[:160]})
                n += 1
                if n >= 3:
                    break
    except Exception as exc:                               # noqa: BLE001
        rec["err"] = "%s: %s" % (type(exc).__name__, exc)
    return rec


def main() -> int:
    items = json.loads(open(sys.argv[1], encoding="utf-8").read())
    for it in items:
        print(json.dumps(probe(it), ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
