# -*- coding: utf-8 -*-
"""买过的股票代码（sa_trades side='buy'）—— 数据补齐与定时刷新的统一入口。

🔴 为什么要有它（2026-12-28 用户指令）：
「所有增加买过的股票都补充拉取数据，后面禁止再出现这种数据停留的问题」
⇒ 覆盖面必须**跟着买入记录自动长**，不能靠一次性清单（清单一落就过时）。
2026-12-27 实测的教训：A 股估值/日K 停在 2026-09-30（88 天），而当天的
补数脚本只覆盖「接回监控里的票 + 它们的同行」⇒ 用户买过的 48 只里
有 14 只根本没数据、全部日K 都停在 09-30。

只放纯逻辑（不 import app、不联网）⇒ 可离线单测。
"""
from __future__ import annotations


def traded_codes(conn, market: str = "a") -> list:
    """买过的代码：A 股 6 位数字 / 港股 5 位数字。

    market: "a"（默认）或 "hk"。
    ETF 也是 6 位数字 ⇒ 一并包含（日K 要有，估值有没有由源决定）。
    """
    mkt = str(market or "a").strip().lower()
    want_len = 5 if mkt == "hk" else 6
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT code FROM sa_trades WHERE side = 'buy'")
        rows = cur.fetchall()
    out = set()
    for r in rows or []:
        c = str((r or [None])[0] or "").strip()
        if len(c) == want_len and c.isdigit():
            out.add(c)
    return sorted(out)


def has_traded_table(conn) -> bool:
    """sa_trades 存不存在（老库/只读实例可能没有）。"""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM information_schema.tables "
                        "WHERE table_name = 'sa_trades'")
            return bool(cur.fetchone())
    except Exception:  # noqa: BLE001
        return False
