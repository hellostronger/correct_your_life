# -*- coding: utf-8 -*-
"""数据新鲜度巡检 CLI —— 「禁止再出现数据停留」的守门人。

🔴 这条链路是被 2026-12-28 的事故逼出来的：
   用户发现「四川长虹的数据停在 09-30」，一查发现 **所有**买过的票
   的日K/估值全都停在 09-30（88 天）—— 因为**写路径根本没有定时任务**。
   补数只是治标；不装定时任务 + 不装巡检，下个月一定原地复发。

🔴 判定逻辑搬到了顶层模块 `data_freshness.py`（app.py 的 /api/data-freshness
   与微信机器人的 data_freshness 工具也用它）⇒ CLI 与服务**共用同一份口径**，
   不造第二把尺子；本文件只留「命令行 + --repair 补拉」的壳。

巡检做什么
----------
对 4 张表（A 股日K / A 股估值 / 港股日K / 港股估值）× **买过的票**：
    1. 拿**库外**的真实交易日历（data_freshness.trading_days，101 腾讯源指数日线）
       ⇒ 算出每只票「落后几个交易日」；
    2. 落后 > 0 ⇒ 数据停留（打印清单，退出码非 0）；
    3. --repair ⇒ 就地补拉（调各同步脚本，只补落后那些）。

🔴 口径豁免（不能误报）：
   **基金/ETF 没有 PE/PB/PS** ⇒ 估值维度「口径不适用」，不是数据停留。
   判据 = 该票最新一行三个倍数全空 ⇒ 标「不适用」并列出（不静默跳过）。
   ⚠ 港股/普通股票没有倍数 = **数据缺失**，不能豁免。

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

import data_freshness  # noqa: E402
import _dbconf  # noqa: E402

# 表 → 补拉脚本（只补落后的那些，不做全量）
REPAIR_SCRIPTS = {
    ("a", "sa_market_kline"): "sync_market_kline.py",
    ("a", "sa_stock_valuation"): "refresh_ashare_valuation.py",
    ("hk", "sa_hk_kline"): "sync_hk_kline.py",
    ("hk", "sa_hk_valuation"): "fetch_hk_valuation.py",
}


def _print_market(conn, mkt: str) -> dict:
    res = data_freshness.check_market(conn, mkt)
    print("  [%s] 最近交易日 %s（近 %d 个交易日）｜买过 %d 只"
          % (mkt, res.get("last_trading_day") or "取不到",
             len(res.get("calendar") or []), len(res.get("codes") or [])),
          flush=True)
    for t in (res.get("tables") or []):
        print("  [%s] %-20s 买过 %d 只｜齐全 %d｜停留 %d｜不适用 %d"
              % (mkt, t["table"], t["total"], t["ok"],
                 len(t["stale"]), len(t["not_applicable"])), flush=True)
        for s in (t["stale"] or [])[:20]:
            if s["date"] == "无记录":
                print("       停留 %s：库里没有记录" % s["code"], flush=True)
            else:
                print("       停留 %s：最后 %s（落后 %d 个交易日）"
                      % (s["code"], s["date"], s["lag"]), flush=True)
    na = []
    for t in (res.get("tables") or []):
        for x in (t.get("not_applicable") or []):
            na.append("%s %s（估值记录 %s）" % (mkt, x["code"], x["date"]))
    if na:
        print("  口径不适用（基金/ETF 无 PE/PB/PS，不算数据停留）：%d 只" % len(na),
              flush=True)
        for line in na[:12]:
            print("       %s" % line, flush=True)
        if len(na) > 12:
            print("       …… 另有 %d 只" % (len(na) - 12), flush=True)
    return res


def _repair(market: str, res: dict) -> int:
    """对停留的票就地补拉（调各同步脚本，只补落后那些）。"""
    by_table: dict = {}
    for t in (res.get("tables") or []):
        for s in (t.get("stale") or []):
            by_table.setdefault(t["table"], []).append(s["code"])
    n = 0
    for table, cs in by_table.items():
        name = REPAIR_SCRIPTS.get((market, table))
        if not name:
            continue
        path = BASE / "scripts" / name
        print("  [repair] %s <- %s" % (name, ",".join(cs)), flush=True)
        try:
            p = subprocess.run([sys.executable, str(path), "--codes", ",".join(cs)],
                               capture_output=True, text=True, timeout=1800)
            for line in (p.stdout or "").strip().splitlines()[-3:]:
                print("      %s" % line, flush=True)
            if p.returncode != 0:
                print("      ⚠ 退出码 %s：%s"
                      % (p.returncode, (p.stderr or "").strip()[-200:]), flush=True)
        except Exception as exc:  # noqa: BLE001
            print("      ⚠ 补拉异常: %s" % exc, flush=True)
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="all", help="a / hk / all")
    ap.add_argument("--repair", action="store_true", help="发现停留就地补拉")
    args = ap.parse_args()

    import psycopg2

    conf = _dbconf.load_db_conf()
    conn = psycopg2.connect(connect_timeout=30, **conf)
    print("=== 数据新鲜度巡检 %s ==="
          % datetime.now().strftime("%Y-%m-%d %H:%M:%S"), flush=True)
    markets = ["a", "hk"] if args.market == "all" else [args.market]
    total_stale = 0
    results = {}
    try:
        for mkt in markets:
            try:
                res = _print_market(conn, mkt)
            except Exception as exc:  # noqa: BLE001
                print("  [%s] 巡检失败：%s" % (mkt, exc), flush=True)
                total_stale += 1
                continue
            results[mkt] = res
            total_stale += int(res.get("stale_total") or 0)
    finally:
        conn.close()

    if args.repair and total_stale:
        print("  [repair] 开始补拉", flush=True)
        for mkt, res in results.items():
            if res.get("stale_total"):
                _repair(mkt, res)

    print("=== 巡检结果：数据停留 %d 项 ===" % total_stale, flush=True)
    return 0 if total_stale == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
