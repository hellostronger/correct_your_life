# -*- coding: utf-8 -*-
"""超跌判定检查器（2026-12-27）—— 用生产库的真实数据跑三维度判定。

跟生产守护线程走**同一条路径**（oversold.evaluate_code），所以这里看到什么，
线上就是什么；反过来线上判不出来，这里也复现得出来。

用法：
    python scripts/oversold_check.py --code 00100 --as-of 2026-11-26 \
        --price 93.95 --clear-price 116.7482
    python scripts/oversold_check.py --code 00100          # 用当天最新价
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import oversold  # noqa: E402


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
                conf[mapping[key]] = (int(value)
                                      if mapping[key] == "DB_PORT" else value)
    return conf


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", required=True)
    ap.add_argument("--as-of", default="", help="YYYY-MM-DD；空=用库里最新")
    ap.add_argument("--price", type=float, default=0.0)
    ap.add_argument("--clear-price", type=float, default=0.0)
    ap.add_argument("--market", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(connect_timeout=20, **load_db_conf())
    price = args.price or None
    res = oversold.evaluate_code(conn, args.code, price=price,
                                  clear_price=args.clear_price or None,
                                  as_of=args.as_of, market=args.market)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        conn.close()
        return 0
    print("=" * 68)
    print("标的 %s（%s）  视角日 %s  价格序列截至 %s  估值截至 %s"
          % (res.get("code"), res.get("market"), res.get("as_of"),
             res.get("data_date"), res.get("val_date")))
    print("同行 %d 只  板块 %s"
          % (res.get("peer_count") or 0,
             ", ".join("%s(%s,%d)" % (v.get("name"), v.get("kind"), v.get("n"))
                       for v in (res.get("boards") or {}).values()) or "-"))
    print("-" * 68)
    for key, label in (("self_drop", "D1 自身跌幅"),
                       ("peer_relative", "D2 同行相对"),
                       ("valuation", "D3 自身估值")):
        d = (res.get("dims") or {}).get(key) or {}
        mark = "成立" if d.get("ok") else ("不成立" if d.get("data_ok") else "判不了")
        print("[%s] %s" % (label, mark))
        print("      %s" % (d.get("why") or ""))
    print("-" * 68)
    print("结论：%s（%d 分）" % ("超跌成立" if res.get("ok") else "超跌不成立",
                                 int(res.get("score") or 0)))
    if res.get("data_missing"):
        print("数据不足的维度：%s" % ", ".join(res["data_missing"]))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
