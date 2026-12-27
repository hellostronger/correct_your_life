# -*- coding: utf-8 -*-
"""事件日历的**原页时刻探针** —— 回原页把「页面上的原发稿时刻」挖出来。

为什么要有：事件日历要求每条事件带**页面上的原发稿时刻**（用户 2026-12-28：
「界面新闻是晚上发的把，你还有源链接吗，是不是时间错了」）。
库里/聚合站给的时刻只能当线索，必须回原页核对。

用法（在能出网的机器上跑）：
    python3 event_probe.py urls.json      # urls.json = [{"key":..,"url":..}, ...]
输出 JSON Lines：{"key":..,"status":..,"published":..,"raw":[..],"len":..}
  · published = 用 news_fetcher 的**修好后**解析器抽到的时刻（北京时区 ISO）
  · raw       = 页面里所有时间线索的原文（人可复核，不信解析器也能自己看）
"""
from __future__ import annotations

import json
import re
import sys

sys.path.insert(0, "/opt/stock-advisor")

import requests  # noqa: E402

import news_fetcher as NF  # noqa: E402

UA_DESKTOP = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}
UA_MOBILE = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                   "Mobile/15E148 Safari/604.1"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 页面里所有时间线索的原文（不解释，只收集）
RAW_PATS = [
    re.compile(r'"datePublished"\s*:\s*"([^"]{8,40})"'),
    re.compile(r'"dateModified"\s*:\s*"([^"]{8,40})"'),
    re.compile(r'"publishTime"\s*:\s*"([^"]{8,40})"'),
    re.compile(r'"pubDate"\s*:\s*"([^"]{8,40})"'),
    re.compile(r'"ct"\s*:\s*"(\d{10,13})"'),
    re.compile(r'"publish_time"\s*:\s*"([^"]{8,40})"'),
    re.compile(r'<meta[^>]+(?:name|property)=["\'](?:article:published_time|'
               r'og:published_time|publishdate|publishtime|apub:time|PubDate|'
               r'weibo:article:create_at|og:release_date)["\'][^>]+content=["\']([^"\']{4,40})["\']', re.I),
    re.compile(r'(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日'
               r'(?:\s*[ T]?\s*(\d{1,2}):(\d{2}))?'),
    re.compile(r'(20\d{2})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})'),
]

MOBILE_HOSTS = ("mp.weixin.qq.com", "baijiahao.baidu.com", "m.jrj.com.cn")


def raw_hints(html: str, limit: int = 8) -> list[str]:
    out: list[str] = []
    for pat in RAW_PATS:
        for m in pat.finditer(html):
            s = " ".join(x for x in m.groups() if x) if m.groups() else m.group(0)
            s = s.strip()
            if s and s not in out:
                out.append(s)
            if len(out) >= limit:
                return out
    return out


def probe(item: dict) -> dict:
    url = item.get("url") or ""
    key = item.get("key") or url
    ua = UA_MOBILE if any(h in url for h in MOBILE_HOSTS) else UA_DESKTOP
    rec = {"key": key, "url": url, "status": None, "published": None,
           "raw": [], "len": 0, "err": ""}
    try:
        r = requests.get(url, headers=ua, timeout=20)
        rec["status"] = r.status_code
        rec["final"] = r.url
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
            r.encoding = "utf-8"
        html = r.text
        rec["len"] = len(html)
        rec["raw"] = raw_hints(html)
        try:
            rec["published"] = NF.extract_publish_time(html, now=NF._bj_now())
        except Exception as exc:                           # noqa: BLE001
            rec["err"] = "extract: %s" % exc
    except Exception as exc:                               # noqa: BLE001
        rec["err"] = "%s: %s" % (type(exc).__name__, exc)
    return rec


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: event_probe.py urls.json", file=sys.stderr)
        return 2
    items = json.loads(open(sys.argv[1], encoding="utf-8").read())
    if isinstance(items, dict):
        items = [{"key": k, "url": v} for k, v in items.items()]
    for it in items:
        rec = probe(it)
        print(json.dumps(rec, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
