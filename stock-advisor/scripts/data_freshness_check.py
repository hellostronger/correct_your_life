# -*- coding: utf-8 -*-
"""数据新鲜度巡检 —— 「禁止再出现数据停留」的守门人。

🔴 这条链路是被 2026-12-28 的事故逼出来的：
   用户发现「四川长虹的数据停在 09-30」，一查发现 **所有**买过的票
   的日K/估值全都停在 09-30（88 天）—— 因为**写路径根本没有定时任务**。
   补数只是治标；不装定时任务 + 不装巡检，下个月一定原地复发。

巡检做什么
----------
对 4 张表（A股日K / A股估值 / 港股日K / 港股估值）× **买过的票**：
    1. 拿**库外**的真实交易日历（scripts/_calendar.py，101 腾讯源指数日线）
       ⇒ 算出每只票「落后几个交易日」；
    2. 落后 > 0 ⇒ 数据停留（打印清单，退出码非 0）；
    3. --repair ⇒ 就地补拉（调各同步脚本，只补落后的那些）。

🔴 口径豁免（不能误报）：
   **基金/ETF 没有 PE/PB/PS** ⇒ 估值维度「口径不适用」，不是数据停留。
   判据 = 该票最新一行三个倍数全空 ⇒ 标「不适用」并列出（不静默跳过）。

用法：
    python scripts/data_freshness_check.py --market a
    python scripts/data_freshness_check.py --market hk
    python scripts/data_freshness_check.py --market all --repair
"""
from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys
from datetime import datetime

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

import _calendar  # noqa: E402
import _dbconf  # noqa: E402
import _traded  # noqa: E402

# A 股基金/ETF 代码段（15/16/50/51/52/56/58 开头）。A 股股票不会撞上这些段
# （沪深股票是 00/30/60/68/83/87 开头），所以这个判据是安全的。
FUND_PREFIXES = ("15", "16", "50", "51", "52", "56", "58")


def _is_fund(code: str) -> bool:
    c = str(code or "").strip()
    return len(c) == 6 and c.isdigit() and c.startswith(FUND_PREFIXES)


def _kline_dates(conn, table: str, codes: list) -> dict:
    out = {}
    if not codes:
        return out
    with conn.cursor() as cur:
        cur.execute("SELECT code, max(trade_date) FROM %s "
                    "WHERE code = ANY(%%s) GROUP BY code" % table, (codes,))
        for c, d in cur.fetchall():
            out[str(c)] = str(d)[:10] if d else ""
    return out


def _valuation_rows(conn, table: str, codes: list) -> dict:
    """{code: {"date":…, "multiples": (pe, pb, ps)}} —— 取每只票最新一行。"""
    out = {}
    if not codes:
        return out
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT ON (code) code, trade_date, pe_ttm, pb, ps_ttm "
                    "FROM %s WHERE code = ANY(%%s) "
                    "ORDER BY code, trade_date DESC" % table, (codes,))
        for c, d, pe, pb, ps in cur.fetchall():
            out[str(c)] = {"date": str(d)[:10] if d else "",
                           "multiples": (pe, pb, ps)}
    return out


def _has_multiples(row: dict) -> bool:
    """该行有没有**有效的**估值倍数（>0 才算数）。"""
    if not row:
        return False
    for v in (row.get("multiples") or ()):
        try:
            if v is not None and float(v) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _check_market(conn, market: str, verbose: bool = True) -> dict:
    mkt = str(market or "a").strip().lower()
    is_hk = (mkt == "hk")
    codes = _traded.traded_codes(conn, mkt)
    cal = _calendar.trading_days(mkt, days=90)
    last_td = cal[-1] if cal else ""
    tables = ([("sa_hk_kline", "日K"), ("sa_hk_valuation", "估值")] if is_hk
              else [("sa_market_kline", "日K"), ("sa_stock_valuation", "估值")])
    stale, na_list = [], []
    for table, label in tables:
        if table.endswith("valuation"):
            rows = _valuation_rows(conn, table, codes)
        else:
            rows = {c: {"date": d, "multiples": (1, 1, 1)}
                    for c, d in _kline_dates(conn, table, codes).items()}
        bad, na_here = [], []
        for c in codes:
            row = rows.get(c) or {}
            d = row.get("date") or ""
            if table.endswith("valuation") and not _has_multiples(row):
                # 🔴 只有**基金/ETF** 才是「口径不适用」（本来就没有 PE/PB/PS）。
                #    港股/普通股票没有倍数 = **数据缺失**，不能豁免
                #    （2026-12-28 实测：01072 港股估值无记录，差点被当成「不适用」）。
                if not is_hk and _is_fund(c):
                    na_here.append((c, d or "无记录"))
                    continue
                bad.append((c, d or "无记录", _lag(cal, d)))
                continue
            lag = _lag(cal, d)
            if lag > 0:
                bad.append((c, d or "无记录", lag))
        na_list.extend(na_here)
        if verbose:
            print("  [%s] %-20s 买过 %d 只｜齐全 %d｜停留 %d｜不适用 %d"
                  % (mkt, table, len(codes),
                     len(codes) - len(bad) - len(na_here), len(bad), len(na_here)),
                  flush=True)
            for c, d, lag in bad[:20]:
                if d == "无记录":
                    print("       停留 %s：库里没有记录" % c, flush=True)
                else:
                    print("       停留 %s：最后 %s（落后 %d 个交易日）"
                          % (c, d, lag), flush=True)
            if len(bad) > 20:
                print("       …… 另有 %d 只" % (len(bad) - 20), flush=True)
        stale.extend([(table, c, d, lag) for c, d, lag in bad])
    return {"market": mkt, "codes": codes, "calendar": cal,
            "last_trading_day": last_td, "stale": stale, "not_applicable": na_list}


def _lag(cal: list, data_date: str) -> int:
    if not data_date:
        return 999
    return _calendar.lag_days(cal, data_date)


def _repair(market: str, stale: list) -> int:
    """对停留的票就地补拉（调各同步脚本，只补落后那些）。"""
    scripts = {
        ("a", "sa_market_kline"): "sync_market_kline.py",
        ("a", "sa_stock_valuation"): "refresh_ashare_valuation.py",
        ("hk", "sa_hk_kline"): "sync_hk_kline.py",
        ("hk", "sa_hk_valuation"): "fetch_hk_valuation.py",
    }
    by_table = {}
    for table, c, _d, _lag in stale:
        by_table.setdefault(table, []).append(c)
    for table, cs in by_table.items():
        name = scripts.get((market, table))
        if not name:
            continue
        path = BASE / "scripts" / name
        print("  [repair] %s <- %s" % (name, ",".join(cs)), flush=True)
        try:
            p = subprocess.run([sys.executable, str(path), "--codes", ",".join(cs)],
                               capture_output=True, text=True, timeout=1800)
            tail = (p.stdout or "").strip().splitlines()[-3:]
            for line in tail:
                print("      %s" % line, flush=True)
            if p.returncode != 0:
                print("      ⚠ 退出码 %s：%s" % (p.returncode,
                                            (p.stderr or "").strip()[-200:]),
                      flush=True)
        except Exception as exc:  # noqa: BLE001
            print("      ⚠ 补拉异常: %s" % exc, flush=True)
    return len(by_table)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="all", help="a / hk / all")
    ap.add_argument("--repair", action="store_true", help="发现停留就地补拉")
    args = ap.parse_args()

    import psycopg2

    conf = _dbconf.load_db_conf()
    conn = psycopg2.connect(connect_timeout=30, **conf)
    print("=== 数据新鲜度巡检 %s ===" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
          flush=True)
    markets = ["a", "hk"] if args.market == "all" else [args.market]
    total_stale, all_na = 0, []
    try:
        for mkt in markets:
            try:
                res = _check_market(conn, mkt)
            except Exception as exc:  # noqa: BLE001
                print("  [%s] 巡检失败：%s" % (mkt, exc), flush=True)
                total_stale += 1
                continue
            total_stale += len(res["stale"])
            all_na.extend([(mkt, c, d) for c, d in res["not_applicable"]])
            print("  [%s] 最近交易日 %s（近 90 日 %d 个交易日）"
                  % (mkt, res["last_trading_day"] or "取不到",
                     len(res["calendar"])), flush=True)
    finally:
        conn.close()

    if all_na:
        print("  口径不适用（基金/ETF 无 PE/PB/PS，不算数据停留）：%d 只"
              % len(all_na), flush=True)
        for mkt, c, d in all_na[:12]:
            print("       %s %s（估值记录 %s）" % (mkt, c, d), flush=True)
        if len(all_na) > 12:
            print("       …… 另有 %d 只" % (len(all_na) - 12), flush=True)

    if args.repair and total_stale:
        print("  [repair] 开始补拉", flush=True)
        for mkt in markets:
            try:
                import psycopg2 as _pg
                c2 = _pg.connect(connect_timeout=30, **conf)
                res = _check_market(c2, mkt, verbose=False)
                c2.close()
                if res["stale"]:
                    _repair(mkt, res["stale"])
            except Exception as exc:  # noqa: BLE001
                print("      ⚠ 补拉准备失败: %s" % exc, flush=True)

    print("=== 巡检结果：数据停留 %d 项 ===" % total_stale, flush=True)
    return 0 if total_stale == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
