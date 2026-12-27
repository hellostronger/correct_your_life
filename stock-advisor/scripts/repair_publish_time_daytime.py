# -*- coding: utf-8 -*-
"""**白天段** publish_time 回填：回原页取真值。

背景（2026-12-28）：上一轮只修了「凌晨段」（库里 publish_time 落在北京时间
00:00-08:00 的行）。白天段还有两类可疑源：

  · baidu  —— 时间来自百度搜索结果页的 `dispTime`（百度自己的索引时刻）。
              实测它多数≈发布方时刻，但偶发错（界面新闻那篇：百度记 14:12，
              原页 23:16）。
  · searxng —— 时间来自搜索引擎给的 `publishedDate`，而结果里混着
              「自带错日期」的垃圾聚合站（实测平均比抓取时间早 107 小时）。

做法：**回原页**，用写���侧同一套**修好后**的解析器（news_fetcher.extract_publish_time）
重新抽页面时刻，抽到才比；抽不到就**不动**（宁可少，也不要错的）。
URL 里自带完整时刻的（如 m.jrj.com.cn/madapter/finance/2026/12/24164659637838.shtml）
作二级兜底；只有日期没有时刻的（10jqka /20261224/）**不写** ——
拿日期去覆盖一个精确时刻是降级。

写入纪律：默认**只读**，加 --apply 才落库（逐行 UPDATE，一次事务一行）。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import pathlib
import re
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, os.environ.get("SA_APP_ROOT", str(ROOT)))

import requests  # noqa: E402

import news_fetcher as NF  # noqa: E402

BJ = timezone(timedelta(hours=8))
UA_DESKTOP = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"),
              "Accept-Language": "zh-CN,zh;q=0.9"}
UA_MOBILE = {"User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148"),
             "Accept-Language": "zh-CN,zh;q=0.9"}
MOBILE_HOSTS = ("baijiahao.baidu.com", "mp.weixin.qq.com", "m.jrj.com.cn",
                "m.cnstock.com", "m.10jqka.com.cn")

# jrj 的 madapter 链接把「日+时+分+秒」塞进路径：2026/12/24164659637838.shtml
URL_DT_RE = re.compile(r"/(20\d{2})/(\d{2})/(\d{2})(\d{2})(\d{2})(\d{2})\d*\.s?html", re.I)
# 只有日期的路径：/20261224/ 或 /2026-12-24/
URL_D_RE = re.compile(r"/(20\d{2})[-/]?(\d{2})[-/]?(\d{2})/")

_KEYMAP = {"DB_HOST": "host", "DB_PORT": "port", "DB_USERNAME": "user",
           "DB_PASSWORD": "password", "DB_DATABASE": "dbname"}


def load_db_conf() -> dict:
    conf = {"host": os.environ.get("DB_HOST", "127.0.0.1"),
            "port": int(os.environ.get("DB_PORT", "5432")),
            "user": os.environ.get("DB_USERNAME", "postgres"),
            "password": os.environ.get("DB_PASSWORD", ""),
            "dbname": os.environ.get("DB_DATABASE", "postgres")}
    for cand in (ROOT.parent / ".env", pathlib.Path("/opt/.env"), ROOT / ".env"):
        try:
            if not cand.exists():
                continue
        except OSError:
            continue
        for line in cand.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            k, _, v = line.partition("=")
            name = _KEYMAP.get(k.strip())
            if name:
                conf[name] = int(v.strip()) if name == "port" else v.strip()
        break
    return conf


def url_datetime(url: str):
    """URL 路径里的完整时刻（jrj 型）；没有就返回 None。"""
    m = URL_DT_RE.search(url or "")
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=BJ)
    except ValueError:
        return None


def url_date_only(url: str):
    """URL 路径里的日期（10jqka 型）—— 只作提示，不写库。"""
    m = URL_D_RE.search(url or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=BJ)
    except ValueError:
        return None


def fetch(url: str, timeout: int = 15):
    ua = UA_MOBILE if any(h in (url or "") for h in MOBILE_HOSTS) else UA_DESKTOP
    r = requests.get(url, headers=ua, timeout=timeout)
    if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
        r.encoding = "utf-8"
    return r.text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="00100,02513")
    ap.add_argument("--sources", default="baidu,searxng")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--delay", type=float, default=1.2, help="每次抓取间隔秒")
    ap.add_argument("--host-delay", type=float, default=2.0, help="同域名最小间隔")
    ap.add_argument("--out", default="", help="变更清单 CSV 输出路径")
    ap.add_argument("--ids-from", default="",
                    help="只复核这些 id（读变更清单 CSV 的 id 列）—— 用它做幂等复检，"
                         "不用重跑全量")
    ap.add_argument("--rejects-out", default="", help="拒收清单 CSV 输出路径")
    ap.add_argument("--apply", action="store_true", help="真的写库（默认只读）")
    args = ap.parse_args()

    codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]

    import psycopg2
    conn = psycopg2.connect(connect_timeout=30, **load_db_conf())
    conn.autocommit = True          # 读阶段必须 autocommit（AGENTS.md 铁律 ①）
    sql = """
    SELECT n.id, n.code, n.url, n.title, n.source,
           to_char(n.publish_time AT TIME ZONE 'Asia/Hong_Kong','YYYY-MM-DD HH24:MI:SS'),
           n.publish_time, n.fetched_at
      FROM sa_news n
     WHERE n.publish_time IS NOT NULL
       AND n.fetched_at >= now() - make_interval(days => %s)
       AND n.source = ANY(%s)
       AND (n.code = ANY(%s)
            OR EXISTS (SELECT 1 FROM sa_news_related r
                        WHERE r.url = n.url AND r.code = ANY(%s)))
     ORDER BY n.publish_time DESC
     LIMIT %s"""
    with conn.cursor() as cur:
        cur.execute(sql, (args.days, sources, codes, codes, args.limit))
        rows = cur.fetchall()
    if args.ids_from:
        # 幂等复检：只取变更清单里那些 id，重抓一遍页面，比对现在的库值。
        want = set()
        with open(args.ids_from, encoding="utf-8-sig", newline="") as f:
            for rec in csv.DictReader(f):
                try:
                    want.add(int(rec["id"]))
                except (KeyError, TypeError, ValueError):
                    continue
        rows = [r for r in rows if r[0] in want]
        print("按 --ids-from 过滤：只看 %d 行" % len(rows))
    print("候选 %d 行（codes=%s sources=%s，近 %d 天）"
          % (len(rows), ",".join(codes), ",".join(sources), args.days), flush=True)

    now = NF._bj_now()
    host_last: dict[str, float] = {}
    n_fetch = n_page_time = n_url_time = n_no_time = 0
    n_changed = n_8h = n_written = n_reject = 0
    changes = []
    rejects = []          # 被闸门拒收的（原因分布要单独看，见 --rejects-out）
    for rid, code, url, title, source, stored_hk, stored_dt, fetched_dt in rows:
        try:
            host = re.sub(r"^www\.", "", (url or "").split("/")[2].lower())
        except Exception:
            host = ""
        gap = time.time() - host_last.get(host, 0.0)
        if gap < args.host_delay:
            time.sleep(args.host_delay - gap)
        try:
            html = fetch(url)
            host_last[host] = time.time()
            n_fetch += 1
        except Exception:
            continue
        new_dt = None
        kind = ""
        try:
            iso = NF.extract_publish_time(html, now=now)
            if iso:
                new_dt = datetime.fromisoformat(iso)
                n_page_time += 1
                kind = "page"
        except Exception:
            pass
        if new_dt is None:
            u_dt = url_datetime(url)
            if u_dt:
                new_dt = u_dt
                n_url_time += 1
                kind = "url_path"
        if new_dt is None:
            n_no_time += 1
            kind = "url_date_only" if url_date_only(url) else "no_time"
        else:
            # 未来时间闸：页面时钟错/预发布都会给出未来时刻，比没有时间更坏
            if new_dt > now + timedelta(hours=24):
                n_reject += 1
                kind = "reject_future"
                rejects.append((rid, code, source, stored_hk,
                                new_dt.strftime("%Y-%m-%d %H:%M:%S"), kind, url, title))
                new_dt = None
            elif new_dt < now - timedelta(days=180):
                n_reject += 1
                kind = "reject_too_old"
                rejects.append((rid, code, source, stored_hk,
                                new_dt.strftime("%Y-%m-%d %H:%M:%S"), kind, url, title))
                new_dt = None
            elif fetched_dt is not None and new_dt > fetched_dt + timedelta(hours=1):
                # 硬约束：**发布时间不可能晚于我们抓到它的时刻**。
                # 页面时钟错、站点预发布、垃圾站自带错日期都会踩这条。
                n_reject += 1
                kind = "reject_after_fetch"
                rejects.append((rid, code, source, stored_hk,
                                new_dt.strftime("%Y-%m-%d %H:%M:%S"), kind, url, title))
                new_dt = None
            elif (new_dt.hour == 0 and new_dt.minute == 0 and new_dt.second == 0
                  and not (stored_dt.hour == 0 and stored_dt.minute == 0
                           and stored_dt.second == 0)):
                # 页面只给了**日期**（解析出来是当天 00:00:00）：
                # 拿日期去覆盖一个精确时刻是**降级**，不写。
                n_reject += 1
                kind = "date_only_no_write"
                rejects.append((rid, code, source, stored_hk,
                                new_dt.strftime("%Y-%m-%d %H:%M:%S"), kind, url, title))
                new_dt = None
        if new_dt is not None:
            old = NF._as_bj(stored_dt)
            delta = (new_dt - old).total_seconds()
            if abs(delta) >= 120:
                n_changed += 1
                if abs(delta - 8 * 3600) < 120 or abs(delta + 8 * 3600) < 120:
                    n_8h += 1
                changes.append((rid, code, source, stored_hk,
                                new_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                round(delta / 3600.0, 2), kind, url, title))
                if args.apply:
                    with conn.cursor() as cur:
                        cur.execute("UPDATE sa_news SET publish_time = %s WHERE id = %s",
                                    (new_dt, rid))
                    n_written += 1
        time.sleep(args.delay)

    print("抓到页面 %d / 页面里抽出时刻 %d / URL 路径兜底 %d / 抽不到 %d / 拒收 %d"
          % (n_fetch, n_page_time, n_url_time, n_no_time, n_reject))
    kinds: dict[str, int] = {}
    for c in changes:
        kinds[c[6]] = kinds.get(c[6], 0) + 1
    if kinds:
        print("变更来源分布: %s" % kinds)
    print("与库里不一致 %d 行（其中正好差 8 小时 %d）；已写库 %d 行"
          % (n_changed, n_8h, n_written))
    if not args.apply:
        print("（只读模式，未写库；确认后加 --apply）")
    if args.out and changes:
        with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "code", "source", "stored_hk", "new_hk", "delta_h",
                        "kind", "url", "title"])
            for c in changes:
                w.writerow(list(c))
        print("变更清单 → %s（%d 行）" % (args.out, len(changes)))
    if args.rejects_out and rejects:
        with open(args.rejects_out, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["id", "code", "source", "stored_hk", "page_hk", "kind",
                        "url", "title"])
            for c in rejects:
                w.writerow(list(c))
        print("拒收清单 → %s（%d 行）" % (args.rejects_out, len(rejects)))
    rk: dict[str, int] = {}
    for c in rejects:
        rk[c[5]] = rk.get(c[5], 0) + 1
    if rk:
        print("拒收原因分布: %s" % rk)
    for c in changes[:25]:
        print("  id=%s %s %s -> %s (%+.2fh) %s" % (c[0], c[1], c[3], c[4], c[5], c[6]))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
