# -*- coding: utf-8 -*-
"""修复 `sa_hk_kline` 里被污染的港股日 K（2026-10-27 起）。

为什么需要它（2026-12-28 实测）
--------------------------------
把 `sa_hk_kline.close` 与 101 data_service（腾讯 `newfqkline`）和雅虎财经三方对账：

- 2026-09-01 ~ 2026-10-26：**0 条不符**；
- 2026-10-27 ~ 2026-12-24：**8442 行里 2376 行（28%）不符**，108/110 只票中招；
  典型：02513 11-13 库=462.00 真值=408.40（差 53.6）；00100 11-16 库=131.50 真值=124.90。

坏行的特征：**open/high 多半是对的，low/close/pct 被污染**（像取到了另一天的值）。
损坏窗口起点正好等于库里 `source='em'` 行的起点（2026-10-27）——
东财港股日 K 那段时间返回的就是错的。

为什么不会被自动修好
--------------------
`factor_zoo._sync_hk` 是**增量**同步：起点 = `max(trade_date)+1`，只往后追加，
`ON CONFLICT DO UPDATE` 永远碰不到已有日期 ⇒ 坏值会一直留在库里。
而这张表被下面这些全部读：`hk_sector`（自算港股板块指数 → 选股板块分）、
`factor_zoo`（因子）、`oversold`（超跌判定）、`scripts/fetch_hk_valuation`（估值）、
`app.py` 港股回测池、`reentry_replay`（接回回放）⇒ **打分链路一直在错价上算**。

修法
----
按**生产同一条路径**（`market_data.fetch_kline` → 101 data_service → 腾讯）重取窗口，
只 upsert 与库里不一致的行；写之前把原值备份进 `sa_hk_kline_bak_<日期>`（可回滚）。

用法：
    python scripts/repair_hk_kline.py --since 2026-10-27            # 只读体检
    python scripts/repair_hk_kline.py --since 2026-10-27 --apply    # 落库

默认只读；`--apply` 才写库。写库分批提交，不留长事务。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import psycopg2  # noqa: E402
from psycopg2.extras import execute_values  # noqa: E402

PRICE_TOL = 0.05     # 价格容差（0.05 港元以内算一致）
PCT_TOL = 0.02       # 涨跌幅容差（百分点）


def load_env() -> None:
    for cand in (ROOT.parent / ".env", ROOT / ".env"):
        if cand.exists():
            for line in cand.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            return


def db_conf() -> dict:
    load_env()
    return dict(
        host=os.environ.get("DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("DB_PORT", "5432")),
        user=os.environ.get("DB_USERNAME", "postgres"),
        password=os.environ.get("DB_PASSWORD", ""),
        dbname=os.environ.get("DB_DATABASE", "dify"),
        connect_timeout=45,
    )


def _num(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _diff(a, b, tol):
    a, b = _num(a), _num(b)
    if a is None and b is None:
        return 0.0
    if a is None or b is None:
        return 999999.0
    return abs(a - b)


def _diff_rel(a, b):
    """相对差（成交量/成交额用，1% 以内算一致）。"""
    a, b = _num(a), _num(b)
    if a is None and b is None:
        return 0.0
    if a is None or b is None:
        return 999999.0
    return abs(a - b) / max(abs(b), 1.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-10-27", help="起始日（含）")
    ap.add_argument("--until", default=date.today().isoformat(), help="结束日（含）")
    ap.add_argument("--codes", default="", help="逗号分隔；空=库里全部港股")
    ap.add_argument("--apply", action="store_true", help="真的写库（默认只读）")
    ap.add_argument("--limit", type=int, default=0, help="最多修多少行（0=不限）")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--backup-table", default="")
    ap.add_argument("--sleep", type=float, default=0.0, help="每只票之间的间隔秒")
    ap.add_argument("--no-insert-missing", action="store_true",
                    help="不补入库里缺失的交易日（默认补）")
    args = ap.parse_args()

    import market_data  # noqa: E402  （只在取数时 import，不 import app，避免 init_db）

    conn = psycopg2.connect(**db_conf())
    conn.autocommit = True
    cur = conn.cursor()

    if args.codes.strip():
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
    else:
        cur.execute("SELECT DISTINCT code FROM sa_hk_kline WHERE code ~ '^[0-9]{5}$' ORDER BY code")
        codes = [r[0] for r in cur.fetchall()]
    print("窗口 %s ~ %s，港股 %d 只" % (args.since, args.until, len(codes)), flush=True)

    # 取数（生产同一条路径）
    fetched: dict[str, dict] = {}
    failed: list[tuple[str, str]] = []

    def _one(code: str):
        try:
            rows = market_data.fetch_kline(code, args.since, args.until, timeout=25)
            return code, rows, ""
        except Exception as exc:  # noqa: BLE001
            return code, [], "%s: %s" % (type(exc).__name__, str(exc)[:120])

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for code, rows, err in ex.map(_one, codes):
            if err:
                failed.append((code, err))
                continue
            fetched[code] = {str(r["trade_date"])[:10]: r for r in rows}
            if args.sleep:
                time.sleep(args.sleep)
    print("取数完成 %d 只（失败 %d），耗时 %.1fs" % (len(fetched), len(failed), time.time() - t0), flush=True)
    if failed:
        print("  取数失败示例：", failed[:3], flush=True)

    # 库里现值
    cur.execute(
        "SELECT code, trade_date::text, open, high, low, close, pct, volume, amount "
        "FROM sa_hk_kline WHERE trade_date >= %s AND trade_date <= %s",
        (args.since, args.until))
    db_rows = {(r[0], r[1]): r for r in cur.fetchall()}
    print("库内窗口行数 %d" % len(db_rows), flush=True)

    fixes: list[tuple] = []
    missing_rows: list[tuple] = []
    for code, bydate in fetched.items():
        for d, r in bydate.items():
            old = db_rows.get((code, d))
            if old is None:
                missing_rows.append((code, d, r))
                continue
            d_close = _diff(old[5], r.get("close"), PRICE_TOL)
            d_low = _diff(old[4], r.get("low"), PRICE_TOL)
            d_high = _diff(old[3], r.get("high"), PRICE_TOL)
            d_open = _diff(old[2], r.get("open"), PRICE_TOL)
            d_pct = _diff(old[6], r.get("pct"), PCT_TOL)
            d_vol = _diff_rel(old[7], r.get("volume"))
            d_amt = _diff_rel(old[8], r.get("amount"))
            if max(d_close, d_low, d_high, d_open, d_pct) > 0 or d_vol > 0.01 or d_amt > 0.01:
                fixes.append((code, d, old, r, d_close))
    fixes.sort(key=lambda x: -x[4])

    print()
    print("=== 待修 %d 行；另有 %d 个交易日库里缺失（补入）===" % (len(fixes), len(missing_rows)), flush=True)
    if missing_rows:
        _mc: dict[str, int] = {}
        for code, d, _r in missing_rows:
            _mc[d] = _mc.get(d, 0) + 1
        print("  缺失日期分布:", sorted(_mc.items())[:12], flush=True)
    by_code: dict[str, int] = {}
    by_day: dict[str, int] = {}
    for code, d, _o, _r, _x in fixes:
        by_code[code] = by_code.get(code, 0) + 1
        by_day[d] = by_day.get(d, 0) + 1
    print("涉及票 %d 只；涉及交易日 %d 天" % (len(by_code), len(by_day)), flush=True)
    print("差值最大的 12 行：", flush=True)
    for code, d, old, r, x in fixes[:12]:
        oc, nc = _num(old[5]), _num(r.get("close"))
        delta = (nc - oc) if (oc is not None and nc is not None) else float("nan")
        print("  %s %s  close %s -> %s (差 %+.2f)  low %s -> %s"
              % (code, d, oc, nc, delta, _num(old[4]), _num(r.get("low"))), flush=True)

    if not args.apply:
        print()
        print("（只读模式，未写库；确认后加 --apply）", flush=True)
        cur.close()
        conn.close()
        return 0

    if args.limit and len(fixes) > args.limit:
        fixes = fixes[:args.limit]
        print("按 --limit 截断到 %d 行" % len(fixes), flush=True)

    bak = args.backup_table or ("sa_hk_kline_bak_" + datetime.now().strftime("%Y%m%d"))
    cur.execute("SET lock_timeout TO '20s'")
    try:
        cur.execute("CREATE TABLE IF NOT EXISTS %s (LIKE sa_hk_kline)" % bak)
        print("备份表 %s 就绪" % bak, flush=True)
    except psycopg2.errors.LockNotAvailable:
        print("建备份表等锁超时，跳过（本次不写）", flush=True)
        cur.close()
        conn.close()
        return 2

    # 备份原值（只备份将被改的行）
    payload = [(code, d) for code, d, _o, _r, _x in fixes]
    if payload:
        sql = ("INSERT INTO {bak} SELECT k.* FROM sa_hk_kline k "
               "JOIN (VALUES %s) AS v(code, d) "
               "ON k.code = v.code AND k.trade_date = v.d::date "
               "ON CONFLICT DO NOTHING").format(bak=bak)
        execute_values(cur, sql, payload, page_size=500)
    cur.execute("SELECT count(*) FROM %s" % bak)
    print("已备份 %s 行" % cur.fetchone()[0], flush=True)

    # 落库：分批 upsert，每批提交
    upd = []
    for code, d, old, r, _x in fixes:
        upd.append((code, d, r.get("open"), r.get("high"), r.get("low"), r.get("close"),
                    r.get("volume"), r.get("amount"), r.get("pct"), r.get("turnover_rate"),
                    r.get("source", "")))
    n_fix = len(upd)
    if not args.no_insert_missing:
        for code, d, r in missing_rows:
            upd.append((code, d, r.get("open"), r.get("high"), r.get("low"), r.get("close"),
                        r.get("volume"), r.get("amount"), r.get("pct"), r.get("turnover_rate"),
                        r.get("source", "")))
    print("写入计划：修正 %d 行 + 补入缺失 %d 行 = %d 行" % (n_fix, len(upd) - n_fix, len(upd)), flush=True)
    done = 0
    conn.autocommit = False
    cur.execute("SET lock_timeout TO '20s'")
    for i in range(0, len(upd), 300):
        chunk = upd[i:i + 300]
        execute_values(
            cur,
            """INSERT INTO sa_hk_kline
                 (code, trade_date, open, high, low, close, volume, amount,
                  pct, turnover_rate, source, fetched_at)
               VALUES %s
               ON CONFLICT (code, trade_date) DO UPDATE SET
                 open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,
                 close=EXCLUDED.close, volume=EXCLUDED.volume, amount=EXCLUDED.amount,
                 pct=EXCLUDED.pct, turnover_rate=EXCLUDED.turnover_rate,
                 source=EXCLUDED.source, fetched_at=EXCLUDED.fetched_at""",
            [(c, d, o, h, lo, cl, v, am, p, tr, s, datetime.now()) for c, d, o, h, lo, cl, v, am, p, tr, s in chunk],
            page_size=100)
        conn.commit()
        done += len(chunk)
        print("  已写 %d/%d" % (done, len(upd)), flush=True)

    print("完成：修 %d 行，备份在 %s" % (done, bak), flush=True)
    cur.close()
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
