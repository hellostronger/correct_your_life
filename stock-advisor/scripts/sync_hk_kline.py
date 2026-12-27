# -*- coding: utf-8 -*-
"""港股日 K 增量同步（sa_hk_kline）—— **逐票增量** + 买过的票全覆盖 + 每天 cron 跑。

🔴 修的根因（2026-12-28 实测，01072 案例）：
`factor_zoo._sync_hk` 的增量起点是**全表 max(trade_date)**，不是**逐票**的。
⇒ 库里一行都没有的票，永远只能请求「全表最新日之后」的窗口：
   01072（东方电气 H，买过 2 次）：全表最新 2026-12-24 ⇒ 只请求 12-25 之后
   ⇒ 12-25 是港股法定假期、12-26/27 是周末 ⇒ **0 行**
   ⇒ 这只票的日线**永远补不上**（2026-12-28 实测：sa_hk_kline / sa_hk_valuation
   里都查无 01072，而 101 的 /kline 能正常取到它 500 根日线）。
本脚本改成**逐票增量**：每只票用自己库里的最后日期；库里没有的用回看窗口兜底。

覆盖面 = 因子样本池（factor_zoo.load_hk_universe）∪ 买过的港股（sa_trades）
∪ --codes —— 买过的票必须在里面，否则「买过但查无数据」。

用法：
    python scripts/sync_hk_kline.py --all-traded
    python scripts/sync_hk_kline.py --codes 01072 --lookback 500
    python scripts/sync_hk_kline.py --all-traded --dry-run
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

import data_freshness  # noqa: E402
import _dbconf  # noqa: E402
import _traded  # noqa: E402

INSERT_SQL = """INSERT INTO sa_hk_kline
     (code, trade_date, open, high, low, close, volume, amount,
      pct, turnover_rate, source, fetched_at)
   VALUES %s
   ON CONFLICT (code, trade_date) DO UPDATE SET
     open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,
     close=EXCLUDED.close, volume=EXCLUDED.volume, amount=EXCLUDED.amount,
     pct=EXCLUDED.pct, turnover_rate=EXCLUDED.turnover_rate,
     source=EXCLUDED.source, fetched_at=EXCLUDED.fetched_at"""


def _last_dates(conn, codes: list) -> dict:
    """逐票最后日期：{code: 'YYYY-MM-DD'}。"""
    out = {}
    if not codes:
        return out
    with conn.cursor() as cur:
        cur.execute("SELECT code, max(trade_date) FROM sa_hk_kline "
                    "WHERE code = ANY(%s) GROUP BY code", (codes,))
        for c, d in cur.fetchall():
            out[str(c)] = str(d)[:10] if d else ""
    return out


def _store(conn, rows: list) -> int:
    if not rows:
        return 0
    from datetime import datetime as _dt
    from psycopg2.extras import execute_values
    with conn.cursor() as cur:
        execute_values(cur, INSERT_SQL, [
            (r["code"], r["trade_date"], r.get("open"), r.get("high"),
             r.get("low"), r.get("close"), r.get("volume"), r.get("amount"),
             r.get("pct"), r.get("turnover_rate"), r.get("source", ""), _dt.now())
            for r in rows], page_size=1000)
    conn.commit()
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔的港股代码")
    ap.add_argument("--all-traded", action="store_true",
                    help="把**买过的**港股一并纳入同步范围")
    ap.add_argument("--lookback", type=int, default=500,
                    help="库里没有数据的票回看多少天（默认 500）")
    ap.add_argument("--workers", type=int, default=4, help="并发数（别太高，会被风控）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    import psycopg2
    import market_data

    conf = _dbconf.load_db_conf()
    conn = psycopg2.connect(connect_timeout=30, **conf)
    codes = [c for c in str(args.codes or "").split(",") if c.strip()]
    if args.all_traded:
        codes = sorted(set(codes) | set(_traded.traded_codes(conn, "hk")))
    try:
        import factor_zoo
        codes = sorted(set(codes) | set(factor_zoo.load_hk_universe()))
    except Exception as exc:  # noqa: BLE001
        print("[hkkline] 因子样本池读取失败，只同步买过的票: %s" % exc, flush=True)
    conn.close()

    print("[hkkline] 待同步 %d 只港股%s"
          % (len(codes), ("（含买过的）" if args.all_traded else "")), flush=True)
    if not codes:
        return 0
    if args.dry_run:
        print("   ", ",".join(codes), flush=True)
        return 0

    end = data_freshness.last_trading_day("hk")
    if not end:
        print("[hkkline] 取不到港股交易日历，本次跳过", flush=True)
        return 1
    print("[hkkline] 拉取窗口终点 = %s（港股交易日历）" % end, flush=True)

    conn = psycopg2.connect(connect_timeout=30, **conf)
    last = _last_dates(conn, codes)
    conn.close()

    today = date.today()
    jobs = []
    for c in codes:
        have = last.get(c) or ""
        if have:
            try:
                start = (date.fromisoformat(have) + timedelta(days=1)).isoformat()
            except ValueError:
                start = (today - timedelta(days=int(args.lookback))).isoformat()
        else:
            start = (today - timedelta(days=int(args.lookback))).isoformat()
        if start > end:
            continue          # 已是最新
        jobs.append((c, start))

    print("[hkkline] 需要拉取 %d 只（逐票增量起点）" % len(jobs), flush=True)
    t0 = time.time()
    rows, notes = [], []
    empty = 0

    def _one(c, start):
        try:
            rs = market_data.fetch_kline(c, start, end, timeout=30)
            return c, rs, ""
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            # 「窗口内没有交易日」是正常情况（周末/假期），不是失败
            if "K 线为空" in msg:
                return c, [], "empty"
            return c, [], msg[:140]

    with ThreadPoolExecutor(max_workers=max(1, int(args.workers))) as ex:
        futs = [ex.submit(_one, c, s) for c, s in jobs]
        for fu in as_completed(futs):
            c, rs, err = fu.result()
            if err == "empty":
                empty += 1
                continue
            if err:
                notes.append("%s: %s" % (c, err))
                continue
            rows.extend(rs)

    conn = psycopg2.connect(connect_timeout=30, **conf)
    try:
        n = _store(conn, rows)
    finally:
        conn.close()
    print("[hkkline] 完成：写入 %d 行，%d 只失败，%d 只窗口内无交易日，用时 %.1fs"
          % (n if rows else 0, len(notes), empty, time.time() - t0), flush=True)
    for x in notes[:10]:
        print("   失败 %s" % x, flush=True)
    return 0 if not notes else 2


if __name__ == "__main__":
    sys.exit(main())
