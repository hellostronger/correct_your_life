# -*- coding: utf-8 -*-
"""A 股日 K 增量同步（sa_market_kline）—— 买过的票全覆盖 + 每天 cron 跑。

🔴 为什么必须有这个脚本（2026-12-28 用户指令「禁止再出现数据停留」）：
`sa_market_kline` 的写路径原来**只有手动批量脚本**，**没有任何定时任务**
⇒ 库停在 2026-09-30（88 天）。而读路径（超跌三维度 D1/D2、回测、
筹码分布、均线）全都读它 ⇒ 停更 = 这些功能集体失灵。

🔴 拉取窗口的终点用**交易日历**（scripts/_calendar.py，经 101 腾讯源），
不是 `date.today()`：周末/法定假期当天下班没数据，硬拉到今天只会
   多打一次空请求，还会让「落后了几个交易日」算错。

拉取走 101 行情服务的 `/kline`（source=auto：东财 → 腾讯兜底），
用 `market_data.sync_code` —— 它是**逐票增量**（每只票用自己库里的最后日期），
所以「库里一行都没有」的票会走 years 回看窗口补齐（这正是 2026-12-28
实测过的：14 只没数据的票一次补齐）。

用法：
    python scripts/sync_market_kline.py --all-traded
    python scripts/sync_market_kline.py --codes 600478,600839
    python scripts/sync_market_kline.py --all-traded --dry-run
"""
from __future__ import annotations

import argparse
import pathlib
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "scripts"))

import data_freshness  # noqa: E402
import _dbconf  # noqa: E402
import _traded  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔的 A 股代码")
    ap.add_argument("--all-traded", action="store_true",
                    help="同步**买过的**全部 A 股（sa_trades side=buy）")
    ap.add_argument("--years", type=float, default=3.0, help="首次回补年数")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    import psycopg2
    import market_data

    conf = _dbconf.load_db_conf()
    conn = psycopg2.connect(connect_timeout=30, **conf)
    codes = [c for c in str(args.codes or "").split(",") if c.strip()]
    if args.all_traded:
        codes = sorted(set(codes) | set(_traded.traded_codes(conn, "a")))
    conn.close()

    print("[kline] 待同步 %d 只 A 股" % len(codes), flush=True)
    if not codes:
        return 0
    if args.dry_run:
        print("   ", ",".join(codes), flush=True)
        return 0

    end = data_freshness.last_trading_day("a")
    if not end:
        print("[kline] 取不到交易日历，本次跳过（不拿自然日糊弄）", flush=True)
        return 1
    print("[kline] 拉取窗口终点 = %s（交易日历）" % end, flush=True)

    deps = {"get_conn": lambda: psycopg2.connect(connect_timeout=30, **conf)}
    t0 = time.time()
    done, failed, rows_total = 0, 0, 0
    notes = []
    for i, c in enumerate(codes, 1):
        r = market_data.sync_code(deps, c, years=float(args.years), end=end)
        got = int(r.get("fetched") or 0)
        if got or r.get("up_to_date"):
            done += 1
        else:
            failed += 1
            notes.append("%s: %s" % (c, str(r.get("error") or r.get("why") or "")[:100]))
        rows_total += got
        print("  [%d/%d] %s -> %d 行（%s）"
              % (i, len(codes), c, got,
                 ("%s~%s" % (r.get("oldest"), r.get("newest"))) if r.get("newest")
                 else str(r.get("error") or r.get("why") or "")[:60]), flush=True)
    print("[kline] 完成：成功 %d 只，失败 %d 只，写入 %d 行，用时 %.1fs"
          % (done, failed, rows_total, time.time() - t0), flush=True)
    for n in notes[:10]:
        print("   失败 %s" % n, flush=True)
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
