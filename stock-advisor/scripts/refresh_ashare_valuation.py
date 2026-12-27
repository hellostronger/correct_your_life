# -*- coding: utf-8 -*-
"""A 股估值日序列刷新（2026-12-27 为「超跌判定第三维」建的）。

## 为什么需要它

超跌判定的第三维「自身估值」要回答「现在到底便不便宜」：
  · 自身历史分位 ⇒ 需要**每天一条**的估值快照；
  · 同行横截面分位 ⇒ 需要同行当前的 PE/PB/PS。
而本地 `sa_stock_valuation` **停在 2026-09-30**（A 股的日K也一样，
app.py 已记：A 股价格走 101 /kline）⇒ 不刷新的��，超跌判定对 A 股
只会得出「数据过期，判不了」。

## 数据源

东财 datacenter `RPT_VALUEANALYSIS_DET`（A 股估值日历史）：
每天一行，带 CLOSE_PRICE / PE_TTM / PB_MRQ / PS_TTM / TOTAL_MARKET_CAP /
TOTAL_SHARES / FREE_SHARES_A / BOARD_CODE(申万行业)。
实测 101 侧与本机都通（HTTP 200，JSON 完整）。

## 口径

  · **只补新日期**（> 库里该代码已有的 max(trade_date)）⇒ 幂等，
    不去改写已有的 360 万行历史；
  · PB 用 `PB_MRQ`（最近报告期净资产），PS 用 `PS_TTM`；
  · 写库走 COPY 进临时表 + 一次性 upsert（远程库批量写唯一可用姿势）。

用法：
    python scripts/refresh_ashare_valuation.py --codes 600478,300058 --dry-run
    python scripts/refresh_ashare_valuation.py          # 接回监控里的 A 股 + 同行业
"""
from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import oversold  # noqa: E402
sys.path.insert(0, str(BASE / "scripts"))
import _traded  # noqa: E402  （买过的代码清单，纯逻辑）

EM_URL = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
          "?reportName=RPT_VALUEANALYSIS_DET&columns=ALL"
          "&pageSize=500&sortColumns=TRADE_DATE&sortTypes=-1"
          "&filter=")

HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0 Safari/537.36"),
           "Referer": "https://data.eastmoney.com/"}


def load_db_conf() -> dict:
    env_file = None
    for cand in (BASE.parent / ".env", pathlib.Path("/opt/.env")):
        if cand.exists():
            env_file = cand
            break
    conf = {
        "host": os.environ.get("DB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "user": os.environ.get("DB_USERNAME", "postgres"),
        "password": os.environ.get("DB_PASSWORD", ""),
        "dbname": os.environ.get("DB_DATABASE", "postgres"),
    }
    if env_file is not None:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            mapping = {"DB_HOST": "host", "DB_PORT": "port",
                       "DB_USERNAME": "user", "DB_PASSWORD": "password",
                       "DB_DATABASE": "dbname"}
            if key in mapping:
                conf[mapping[key]] = int(value) if mapping[key] == "DB_PORT" else value
    return conf


def _f(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def fetch_valuation(code: str, timeout: int = 30) -> list:
    """取一只 A 股的估值日历史（东财 datacenter）。"""
    url = EM_URL + urllib.parse.quote('(SECURITY_CODE="%s")' % str(code).strip())
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        print("[ashare-val] %s 取数失败: %s: %s"
              % (code, type(exc).__name__, str(exc)[:80]), flush=True)
        return []
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    result = data.get("result") or {}
    rows = result.get("data") or []
    return rows if isinstance(rows, list) else []


def target_codes(conn, wanted: list) -> list:
    """要刷新的代码：指定的优先；否则取「接回监控里的 A 股」+ 它们的同行。"""
    if wanted:
        return [str(c).strip() for c in wanted if str(c).strip()]
    with conn.cursor() as cur:
        cur.execute("""SELECT code FROM sa_reentry_watch
                        WHERE status = 'active' AND length(code) = 6""")
        codes = [str(r[0]) for r in cur.fetchall() if r and r[0]]
    out = list(codes)
    for c in codes:
        try:
            peers = oversold.load_ashare_peers(conn, c, limit=80)
        except Exception:  # noqa: BLE001
            peers = []
        out.extend(peers)
    seen = set()
    uniq = []
    for c in out:
        if c and c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def last_dates(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT code, max(trade_date) FROM sa_stock_valuation GROUP BY code")
        return {str(r[0]): str(r[1])[:10] for r in cur.fetchall() if r and r[0]}


def write_rows(conn, rows: list) -> int:
    """COPY 进临时表 → 一次性 upsert。"""
    buf = io.StringIO()
    for r in rows:
        buf.write(chr(9).join((chr(92) + "N") if v is None else str(v) for v in r))
        buf.write(chr(10))
    buf.seek(0)
    with conn.cursor() as cur:
        cur.execute("""CREATE TEMP TABLE _as_val_stage (
            code VARCHAR(8), trade_date DATE, last_price NUMERIC(12,4),
            total_shares NUMERIC(20,2), free_shares NUMERIC(20,2),
            total_market_cap NUMERIC(24,2), circulating_market_cap NUMERIC(24,2),
            pe_ttm NUMERIC(14,4), pb NUMERIC(14,4), ps_ttm NUMERIC(14,4),
            turnover_rate NUMERIC(10,4), source VARCHAR(24))""")
        cur.copy_expert("""COPY _as_val_stage
            (code, trade_date, last_price, total_shares, free_shares,
             total_market_cap, circulating_market_cap, pe_ttm, pb, ps_ttm,
             turnover_rate, source) FROM STDIN""", buf)
        cur.execute("""INSERT INTO sa_stock_valuation
            (code, trade_date, last_price, total_shares, free_shares,
             total_market_cap, circulating_market_cap, pe_ttm, pb, ps_ttm,
             turnover_rate, source)
            SELECT code, trade_date, last_price, total_shares, free_shares,
                   total_market_cap, circulating_market_cap, pe_ttm, pb, ps_ttm,
                   turnover_rate, source FROM _as_val_stage
            ON CONFLICT (code, trade_date) DO UPDATE SET
              last_price = EXCLUDED.last_price,
              total_shares = EXCLUDED.total_shares,
              free_shares = EXCLUDED.free_shares,
              total_market_cap = EXCLUDED.total_market_cap,
              circulating_market_cap = EXCLUDED.circulating_market_cap,
              pe_ttm = EXCLUDED.pe_ttm,
              pb = EXCLUDED.pb,
              ps_ttm = EXCLUDED.ps_ttm,
              turnover_rate = EXCLUDED.turnover_rate,
              source = EXCLUDED.source,
              fetched_at = now()""")
    conn.commit()
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔的 A 股代码；空=接回监控里的")
    ap.add_argument("--delay", type=float, default=0.35)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--all-traded", action="store_true",
                    help="把**买过的**全部 A 股一并纳入（sa_trades side=buy）",
                    dest="all_traded")
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(connect_timeout=30, **load_db_conf())
    # 2026-12-27：读阶段必须 autocommit，读完立刻断开。
    # 这一段读的是 sa_reentry_watch（同行表）：psycopg2 裸连接执行第一条
    # SELECT 就隐式开事务，不提交就一直 idle in transaction **持着锁**。
    # 抓数几十秒里连接一直挂着，进程一死就成了 PG 侧的僵尸会话，直到 TCP
    # 超时都在挡别人的 ALTER TABLE —— 2026-12-27 生产事故就是这么来的：
    # init_db 卡在 ALTER sa_reentry_watch 上 10 分钟，端口 8686 起不来。
    conn.autocommit = True
    wanted = [c for c in str(args.codes or "").split(",") if c.strip()]
    codes = target_codes(conn, wanted)
    if args.all_traded:
        # 覆盖面跟着买入记录自动长（2026-12-28 用户指令）
        codes = sorted(set(codes) | set(_traded.traded_codes(conn, "a")))
    if args.limit:
        codes = codes[:args.limit]
    print("[ashare-val] 待刷新 %d 只" % len(codes), flush=True)
    last = last_dates(conn)
    # 抓数阶段**完全不连库**
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    conn = None
    rows: list = []
    ok = 0
    for i, code in enumerate(codes):
        raw_rows = fetch_valuation(code)
        if not raw_rows:
            continue
        ok += 1
        prev = last.get(code, "")
        for r in raw_rows:
            d = str(r.get("TRADE_DATE") or "")[:10]
            if not d:
                continue
            if prev and d <= prev:      # 只补新日期，不改写已有历史
                continue
            px = _f(r.get("CLOSE_PRICE"))
            if px is None or px <= 0:
                continue
            rows.append((
                code, d, px,
                _f(r.get("TOTAL_SHARES")), _f(r.get("FREE_SHARES_A")),
                _f(r.get("TOTAL_MARKET_CAP")), _f(r.get("NOTLIMITED_MARKETCAP_A")),
                _f(r.get("PE_TTM")), _f(r.get("PB_MRQ")), _f(r.get("PS_TTM")),
                _f(r.get("TURNOVER_RATE")), "em_datacenter"))
        if (i + 1) % 20 == 0:
            print("[ashare-val] 进度 %d/%d，已生成 %d 行"
                  % (i + 1, len(codes), len(rows)), flush=True)
        time.sleep(max(0.0, args.delay))
    print("[ashare-val] 完成：%d 只取到数据，新增 %d 行" % (ok, len(rows)), flush=True)
    if args.dry_run:
        for r in rows[-8:]:
            print("   %s" % (r,), flush=True)
        return 0
    if rows:
        # 写库用**新连接**（COPY 需要事务）
        conn = psycopg2.connect(connect_timeout=30, **load_db_conf())
        write_rows(conn, rows)
        conn.close()
    conn = psycopg2.connect(connect_timeout=30, **load_db_conf())
    with conn.cursor() as cur:
        cur.execute("SELECT max(trade_date) FROM sa_stock_valuation")
        print("[ashare-val] sa_stock_valuation 最新日期 %s" % (cur.fetchone()[0],),
              flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
