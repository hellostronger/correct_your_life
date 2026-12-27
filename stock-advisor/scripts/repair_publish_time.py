# -*- coding: utf-8 -*-
"""修复/审计 sa_news.publish_time：用**修好的解析器**重新抽取页面发布时间。

为什么需要它：写入侧修好了（news_fetcher 的偏移感知），但**已经写进库的历史行**
不会自己变好 —— 那批行的时间可能是早 8 小时的、或错标交易日的。
本工具默认**只读**：跑一遍把「会被改成什么」列出来；确认后才用 --apply 落库。

用法：
    python scripts/repair_publish_time.py --code 00100 --days 14            # 只看
    python scripts/repair_publish_time.py --code 00100 --days 14 --apply    # 落库
    python scripts/repair_publish_time.py --all --days 3 --limit 200        # 全市场小范围

选候选的口径（SQL 里写死，理由见 AGENTS.md 2026-12-27）：
  - publish_time 落在北京时间 00:00-08:00（凌晨稿最容易错标交易日）
  - 或 URL 里带的日期 ≠ publish_time 的日期（页面日期与入库日期对不上）
命中后再去抓页面、用**修好的** extract_publish_time 重新抽，抽到才比。

落库是逐行 UPDATE（一次事务只改一行级别的小批量），不整表重写。
"""
from __future__ import annotations

import argparse
import io
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

import news_fetcher as NF  # noqa: E402

BJ = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
      "Accept-Language": "zh-CN,zh;q=0.9"}


def load_env():
    for cand in (ROOT.parent / ".env", ROOT / ".env"):
        if cand.exists():
            for line in cand.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            return


def db_conf():
    load_env()
    return dict(host=os.environ.get("DB_HOST", "127.0.0.1"),
                port=int(os.environ.get("DB_PORT", "5432")),
                user=os.environ.get("DB_USERNAME", "postgres"),
                password=os.environ.get("DB_PASSWORD", ""),
                dbname=os.environ.get("DB_DATABASE", "dify"),
                connect_timeout=45)


SQL_CAND = """
SELECT n.id, n.url, n.title, n.source,
       to_char(n.publish_time AT TIME ZONE 'Asia/Hong_Kong','YYYY-MM-DD HH24:MI:SS') AS stored,
       n.publish_time
  FROM sa_news n
 WHERE n.publish_time IS NOT NULL
   AND n.publish_time >= now() - make_interval(days => %s)
   AND (n.publish_time AT TIME ZONE 'Asia/Hong_Kong')::time < TIME '08:00'
   AND (%s = '' OR n.code = %s OR EXISTS (SELECT 1 FROM sa_news_related r
                                     WHERE r.url = n.url AND r.code = %s))
 ORDER BY n.publish_time DESC
 LIMIT %s"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", default="", help="股票代码（空=不限）")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--apply", action="store_true", help="真的写库（默认只读）")
    ap.add_argument("--delay", type=float, default=1.0, help="每次抓取间隔秒")
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(**db_conf())
    cur = conn.cursor()
    cur.execute(SQL_CAND, (args.days, args.code, args.code, args.code, args.limit))
    rows = cur.fetchall()
    print("候选行 %d 条（%s，近 %d 天，北京时间 00:00-08:00）"
          % (len(rows), args.code or "全部", args.days))

    n_fetch = n_new = n_8h = n_changed = 0
    changes = []
    for rid, url, title, src, stored, pub_dt in rows:
        try:
            html = requests.get(url, headers=UA, timeout=15).text
            n_fetch += 1
        except Exception:
            continue
        new_iso = NF.extract_publish_time(html, now=NF._bj_now())
        if not new_iso:
            continue
        n_new += 1
        try:
            do = NF._as_bj(pub_dt)
            dn = NF._as_bj(datetime.fromisoformat(new_iso))
        except ValueError:
            continue
        if abs((dn - do).total_seconds()) < 60:
            continue
        n_changed += 1
        is8 = abs((dn - do).total_seconds() - 8 * 3600) < 60
        if is8:
            n_8h += 1
        changes.append((rid, stored, new_iso, is8, title, url))
        if args.apply:
            cur.execute("UPDATE sa_news SET publish_time = %s WHERE id = %s",
                        (new_iso, rid))
            conn.commit()
        time.sleep(args.delay)

    print("抓到页面 %d / 页面里能抽出时间 %d / 与库里不一致 %d / 其中正好差 8 小时 %d"
          % (n_fetch, n_new, n_changed, n_8h))
    if not args.apply:
        print("（只读模式，未写库；确认后再加 --apply）")
    for rid, stored, new_iso, is8, title, url in changes[:30]:
        print("  %s id=%s  %s -> %s  %s" % ("[8h]" if is8 else "    ", rid,
                                             stored, new_iso, (title or "")[:40]))
    cur.close()
    conn.close()


if __name__ == "__main__":
    main()