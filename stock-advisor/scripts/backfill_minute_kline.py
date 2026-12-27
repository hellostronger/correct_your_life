# -*- coding: utf-8 -*-
"""分钟K落库回填（东财直连）—— 2026-12-17。

为什么需要它
------------
生产 app 跑在 101，**101 出口东财被封** → 历史港股分钟K取不到：
/api/intraday-assets 对历史日期会把 9 只港股整只剔除（= 全仓 76%），
"较昨收" 直接变成垃圾数字（12-16 实测 -409,605，而官方是 +5,332）。
本机（Windows）实测东财可达（push2his），所以在本机把分钟K 抓下来直接写进
sa_kline_minute，101 侧走 kline_candle 的「库命中即回」路径就能拿到完整数据。

同时把 A 股的分钟K也统一成东财 fqt=1（前复权），避免 A 股（新浪，不复权）
与港股（东财，前复权）两套基准混用。

用法
----
    python scripts/backfill_minute_kline.py --month 2026-12
    python scripts/backfill_minute_kline.py --from 2026-12-01 --to 2026-12-16 --refresh
    python scripts/backfill_minute_kline.py --month 2026-12 --codes 02513,00136

注意：东财按 (镜像×市场×时间) 反爬，**必须串行 + 间隔 + 重试**；
并发 10 路会被直接 RemoteDisconnected（2026-12-17 实测）。
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time

import requests

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import os  # noqa: E402


def load_db_conf() -> dict:
    """读仓库根 .env 的 DB_* 凭据（不依赖其它脚本，避免连带 import 副作用）。"""
    env_file = BASE.parent / ".env"
    conf = {
        "host": os.environ.get("DB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "user": os.environ.get("DB_USERNAME", "postgres"),
        "password": os.environ.get("DB_PASSWORD", ""),
        "dbname": os.environ.get("DB_DATABASE", "postgres"),
    }
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            mapping = {"DB_HOST": "host", "DB_PORT": "port", "DB_USERNAME": "user",
                       "DB_PASSWORD": "password", "DB_DATABASE": "dbname"}
            if key in mapping:
                conf[mapping[key]] = int(value) if key == "DB_PORT" else value
    return conf


HOSTS = ["push2his.eastmoney.com", "63.push2his.eastmoney.com",
         "92.push2his.eastmoney.com", "44.push2his.eastmoney.com"]
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Referer": "https://quote.eastmoney.com/",
}
FIELDS2 = "f51,f52,f53,f54,f55,f56,f57"


def secid_of(code: str) -> str:
    """A股 0/1 前缀、港股 116 前缀（与 app._em_secid 同口径）。"""
    code = str(code or "").strip()
    if len(code) == 5 and code.isdigit():
        return "116." + code
    if code.startswith(("6", "9", "5")):
        return "1." + code
    if code.startswith(("4", "8")):
        return "0." + code
    return "0." + code


def fetch_minute(secid: str, date: str, klt: int, session, tries: int = 3):
    """取某只票某天的分钟K（东财 fqt=1 前复权）→ list[dict]。失败返回 []。"""
    last = None
    for attempt in range(tries):
        for host in HOSTS:
            try:
                resp = session.get("https://%s/api/qt/stock/kline/get" % host, timeout=15,
                                   headers=HEADERS,
                                   params={"secid": secid, "klt": int(klt), "fqt": 1,
                                           "lmt": 400, "fields1": "f1,f2,f3",
                                           "fields2": FIELDS2,
                                           "beg": date.replace("-", ""),
                                           "end": date.replace("-", ""), "source": "pc"})
                resp.raise_for_status()
                klines = ((resp.json() or {}).get("data") or {}).get("klines") or []
                out = []
                for line in klines:
                    p = str(line).split(",")
                    if len(p) < 7 or p[0][:10] != date:
                        continue
                    try:
                        o, c, h, l = (float(p[1]), float(p[2]), float(p[3]), float(p[4]))
                        v, amt = float(p[5]), float(p[6])
                    except ValueError:
                        continue
                    if not (o > 0 and c > 0):
                        continue
                    out.append({"t": p[0][11:16], "o": o, "c": c, "h": h, "l": l,
                                "v": v, "amt": amt})
                if out:
                    return out
                last = RuntimeError("%s 返回 0 根" % host)
            except Exception as exc:            # noqa: BLE001
                last = exc
        time.sleep(1.0 + attempt * 1.5)
    raise RuntimeError(str(last)[:120])


def save_bars(conn, code: str, klt: int, date: str, bars: list[dict]) -> int:
    n = 0
    with conn.cursor() as cur:
        for b in bars:
            cur.execute(
                "INSERT INTO sa_kline_minute (code, klt, bar_time, open, high, low,"
                " close, volume, amount, source, fetched_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'em', now())"
                " ON CONFLICT (code, klt, bar_time) DO UPDATE SET"
                " open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,"
                " close = EXCLUDED.close, volume = EXCLUDED.volume,"
                " amount = EXCLUDED.amount, source = EXCLUDED.source,"
                " fetched_at = now()",
                (code, int(klt), "%s %s:00" % (date, b["t"]), b["o"], b["h"], b["l"],
                 b["c"], b["v"], b["amt"]))
            n += 1
    return n


def held_codes(conn) -> list[str]:
    """当前有净持仓的代码（sa_trades 买卖轧差）**+ 接回监控里的票**。

    ⚠️ 2026-12-27：只按持仓取会**漏掉已清仓的票**。实测 00100（MINIMAX-W）
    11-18 清仓 ⇒ 不在持仓里 ⇒ 分时只覆盖 11-12~11-27 共 6 天，
    而其它票有 16~21 天。**止跌确认是接回提醒的第二道闸**，
    缺分时 ⇒ 该闸对已清仓票长期失效 ⇒ 闸门本身不响，比证据送不到更致命。
    ⇒ 接回监控（sa_reentry_watch）里 active 的票必须一起补。
    """
    codes: list[str] = []
    with conn.cursor() as cur:
        cur.execute("""SELECT code,
                              SUM(CASE WHEN side='buy' THEN shares ELSE -shares END) AS net
                       FROM sa_trades GROUP BY code HAVING SUM(
                              CASE WHEN side='buy' THEN shares ELSE -shares END) > 0
                       ORDER BY code""")
        codes = [str(r[0]) for r in cur.fetchall()]
        # 接回监控里的票（已清仓但要盯着接回）
        try:
            cur.execute("SELECT DISTINCT code FROM sa_reentry_watch "
                        "WHERE status='active' ORDER BY code")
            for r in cur.fetchall():
                c = str(r[0])
                if c and c not in codes:
                    codes.append(c)
        except Exception as exc:                # noqa: BLE001
            print("  [warn] 接回监控表读取失败：%s" % str(exc)[:80])
    return codes


def trading_days_for_codes(conn, codes: list[str], dt_from: str, dt_to: str) -> list[str]:
    """按**标的自己的日K**取交易日（比用东财指数更准，也不用联网）。

    ⚠️ 2026-12-27：`sa_daily_pnl` 是**空表** ⇒ `trading_days()` 只能退回东财
    上证指数，而东财按单月查询 12 月只回了 1 天 ⇒ 一轮只补到 1 天。
    港股休市日与 A 股不同，用个股日K最直接：该票有日K的那天就是它的交易日。
    """
    days: set[str] = set()
    with conn.cursor() as cur:
        for code in codes:
            got = False
            for table in ("sa_hk_kline", "sa_kline_daily"):
                try:
                    cur.execute("SELECT trade_date::text FROM " + table +
                                " WHERE code=%s AND trade_date BETWEEN %s AND %s "
                                "ORDER BY trade_date", (code, dt_from, dt_to))
                    rows = cur.fetchall()
                except Exception:
                    rows = []
                if rows:
                    for r in rows:
                        days.add(str(r[0])[:10])
                    got = True
                    break
            if not got:
                print("  [warn] %s 没有日K（港股表/A股表都没查到）" % code)
    return sorted(days)


def trading_days(session, month: str, conn=None) -> list[str]:
    """当月交易日。

    优先读库（sa_daily_pnl 已落库的交易日 = 日级曲线认定的交易日，最准、
    且不需要联网 —— 东财限流时这一步不能挂）；读不到再退回上证指数日K。
    港股休市日与 A 股不同（A 股开市的日子港股可能休市），那种日子抓不到
    分钟K 自然 0 根 → 跳过。
    """
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT date::text FROM sa_daily_pnl WHERE month = %s"
                            " ORDER BY date", (month,))
                days = [str(r[0])[:10] for r in cur.fetchall()]
            if days:
                return days
        except Exception as exc:                # noqa: BLE001
            print("  [warn] 库内交易日读取失败：%s" % str(exc)[:80])
    days = set()
    for host in HOSTS:
        try:
            resp = session.get("https://%s/api/qt/stock/kline/get" % host, timeout=15,
                               headers=HEADERS,
                               params={"secid": "1.000001", "klt": 101, "fqt": 1, "lmt": 400,
                                       "fields1": "f1,f2,f3", "fields2": "f51,f53",
                                       "beg": month.replace("-", "") + "01",
                                       "end": month.replace("-", "") + "31", "source": "pc"})
            resp.raise_for_status()
            for line in ((resp.json() or {}).get("data") or {}).get("klines") or []:
                d = str(line).split(",")[0][:10]
                if d.startswith(month):
                    days.add(d)
            break
        except Exception as exc:                # noqa: BLE001
            print("  [warn] 交易日取数失败 %s: %s" % (host, str(exc)[:80]))
            time.sleep(2.0)
    return sorted(days)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default="", help="YYYY-MM（默认今天所在月）")
    ap.add_argument("--from", dest="dt_from", default="", help="起始日 YYYY-MM-DD")
    ap.add_argument("--to", dest="dt_to", default="", help="结束日 YYYY-MM-DD")
    ap.add_argument("--klt", type=int, default=5, help="分钟档（5/15/30/60）")
    ap.add_argument("--codes", default="", help="逗号分隔；默认取当前有净持仓的票")
    ap.add_argument("--refresh", action="store_true", help="已有数据也重抓")
    ap.add_argument("--delay", type=float, default=1.2, help="每次请求间隔秒（反爬）")
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(connect_timeout=20, **load_db_conf())
    session = requests.Session()
    session.trust_env = False

    if args.codes:
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    else:
        codes = held_codes(conn)
    month = args.month or time.strftime("%Y-%m")
    if args.dt_from or args.dt_to:
        days = trading_days_for_codes(conn, codes, args.dt_from or '2000-01-01',
                                      args.dt_to or '2099-12-31')
        days = [d for d in days
                if (not args.dt_from or d >= args.dt_from)
                and (not args.dt_to or d <= args.dt_to)]
    else:
        days = trading_days(session, month, conn)
    print("月份 %s  交易日 %d 天  标的 %d 只  klt=%d"
          % (month, len(days), len(codes), args.klt))
    if not days or not codes:
        print("没有可回填的数据，退出")
        return 1

    with conn.cursor() as cur:
        cur.execute("""SELECT code, bar_time::date::text FROM sa_kline_minute
                       WHERE klt = %s AND bar_time::date = ANY(%s::date[])
                       GROUP BY code, bar_time::date""",
                    (args.klt, days))
        have = {(str(r[0]), str(r[1])[:10]) for r in cur.fetchall()}

    ok = skip = fail = 0
    bars_written = 0
    for code in codes:
        sid = secid_of(code)
        for d in days:
            if (code, d) in have and not args.refresh:
                skip += 1
                continue
            try:
                bars = fetch_minute(sid, d, args.klt, session)
            except Exception as exc:            # noqa: BLE001
                fail += 1
                print("  [FAIL] %s %s %s" % (code, d, str(exc)[:70]), flush=True)
                continue
            if not bars:
                skip += 1            # 非交易日 / 停牌
                continue
            try:
                bars_written += save_bars(conn, code, args.klt, d, bars)
                conn.commit()
                ok += 1
            except Exception as exc:            # noqa: BLE001
                fail += 1
                print("  [FAIL] 写库 %s %s %s" % (code, d, str(exc)[:70]), flush=True)
            time.sleep(args.delay)
        print("  %s 完成（成功 %d / 跳过 %d / 失败 %d，写入 %d 根）"
              % (code, ok, skip, fail, bars_written), flush=True)
    conn.close()
    print("合计：成功 %d，跳过 %d，失败 %d，写入 %d 根分钟K" % (ok, skip, fail, bars_written))
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
