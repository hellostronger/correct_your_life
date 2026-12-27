# -*- coding: utf-8 -*-
"""原页**正文文本**取证 —— 把页面里的可见文字按行抠出来（含时刻）。

用途：判断页面上的时刻到底是**发稿时刻**还是**正文里提到的事件时刻**。
界面新闻那篇上次是从正文读到「2026年11月10日 23:16」，
这次要确认它在正文里的位置（是不是发稿栏）。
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
MOBILE_HOSTS = ("mp.weixin.qq.com", "baijiahao.baidu.com", "m.jrj.com.cn", "m.cnstock.com")

KEY = re.compile(r'(20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}:\d{2}(:\d{2})?|'
                 r'凌晨|收盘|发布|上线|开源|权重|更新)')


def visible_lines(html: str) -> list[str]:
    body = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', html)
    body = re.sub(r'(?s)<[^>]+>', '\n', body)
    out = []
    for ln in body.split('\n'):
        s = " ".join(ln.split())
        if len(s) < 4:
            continue
        out.append(s)
    return out


def probe(item: dict) -> dict:
    url = item.get("url") or ""
    ua = UA_MOBILE if any(h in url for h in MOBILE_HOSTS) else UA_DESKTOP
    rec = {"key": item.get("key") or url, "url": url, "lines": []}
    try:
        r = requests.get(url, headers=ua, timeout=25)
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
            r.encoding = "utf-8"
        html = r.text
        rec["status"] = r.status_code
        rec["len"] = len(html)
        want = item.get("grep") or ""
        pat = re.compile(want) if want else KEY
        n = 0
        for ln in visible_lines(html):
            if pat.search(ln):
                rec["lines"].append(ln[:200])
                n += 1
                if n >= int(item.get("max", 14)):
                    break
    except Exception as exc:                               # noqa: BLE001
        rec["err"] = "%s: %s" % (type(exc).__name__, exc)
    return rec


def main() -> int:
    for it in json.loads(open(sys.argv[1], encoding="utf-8").read()):
        print(json.dumps(probe(it), ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
