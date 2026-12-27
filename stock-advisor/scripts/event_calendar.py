# -*- coding: utf-8 -*-
"""事件日历 CLI：建表 / 导入种子 / 查询。

写入侧一律 **默认只读**，要写必须加 --apply（与仓库里其它修复工具同一纪律）。

用法：
    python scripts/event_calendar.py --list --code 00100
    python scripts/event_calendar.py --init --apply       # 建表（幂等）
    python scripts/event_calendar.py --load --apply       # 导入 data/event_calendar.json
    python scripts/event_calendar.py --export out.json    # 导出
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, os.environ.get("SA_APP_ROOT", str(ROOT)))

import event_calendar as EC  # noqa: E402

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


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="列出事件（默认动作）")
    ap.add_argument("--init", action="store_true", help="建表（幂等）")
    ap.add_argument("--load", action="store_true", help="导入种子文件")
    ap.add_argument("--seed", default="", help="种子文件路径")
    ap.add_argument("--code", default="", help="按代码过滤")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--export", default="", help="导出到 JSON 文件")
    ap.add_argument("--apply", action="store_true", help="真的写库（默认只读）")
    args = ap.parse_args()

    import psycopg2
    conf = load_db_conf()
    conn = psycopg2.connect(connect_timeout=30, **conf)

    if args.init:
        if not args.apply:
            print("只读模式：--init 需要加 --apply 才会建表")
        else:
            n = EC.ensure_table(conn)
            print("[event_calendar] 建表完成，执行 %d 条 DDL" % n)

    if args.load:
        rows = EC.load_seed(args.seed or None)
        if not rows:
            print("[event_calendar] 种子为空，未写入")
        elif not args.apply:
            print("只读模式：将要导入 %d 条（加 --apply 落库）" % len(rows))
            for r in rows[:5]:
                print("   %-22s %-6s %-8s %s" % (r.get("event_key"), r.get("code"),
                                                 r.get("event_type"), r.get("event_date")))
        else:
            n = EC.upsert_events(conn, rows)
            print("[event_calendar] 导入 %d 条" % n)

    if args.export:
        rows = EC.list_events(conn, code=args.code, limit=args.limit)
        data = EC.to_jsonable(rows)
        pathlib.Path(args.export).write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print("[event_calendar] 导出 %d 条 → %s" % (len(data), args.export))

    if args.list or not (args.init or args.load or args.export):
        rows = EC.list_events(conn, code=args.code, limit=args.limit)
        data = EC.to_jsonable(rows)
        print("%-22s %-6s %-9s %-11s %-19s %-9s %8s %8s %8s  %s" %
              ("event_key", "code", "type", "date", "event_time", "impact",
               "close", "chg%", "excess%", "url"))
        for r in data:
            print("%-22s %-6s %-9s %-11s %-19s %-9s %8s %8s %8s  %s" % (
                r["event_key"], r["code"], r["event_type"], r["event_date"],
                r["event_time"] or "-", r["impact"] or "-",
                r["close_price"] if r["close_price"] is not None else "-",
                r["change_pct"] if r["change_pct"] is not None else "-",
                r["excess_pct"] if r["excess_pct"] is not None else "-",
                (r["source_url"] or "")[:60]))
        print("共 %d 条" % len(data))

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
