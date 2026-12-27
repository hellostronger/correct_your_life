# -*- coding: utf-8 -*-
"""数据新鲜度：库外交易日历 + 四张表巡检（纯逻辑 + DB 读取；不 import app）。

🔴 为什么要抽成顶层模块（2026-12-28）：
   巡检原本写在 `scripts/data_freshness_check.py`（CLI 包装）里，但 app.py
   也要用它（给微信机器人的只读工具 `/api/data-freshness` 供数）
   ⇒ CLI 与 app **共用同一份实现**，不造第二把尺子。

口径（2026-12-28 用户指令「禁止再出现这种数据停留」）：
- 基准 = **库外**的真实交易日历（101 行情服务的腾讯指数日线）
  ⇒ 拿本库当基准的话，所有表一起停更反而「一致 ⇒ 没问题」，永远发现不了；
- 滞后用**交易日个数**（不是自然天）：法定假期/周末会让自然天虚报滞后；
- 豁免只有一种：基金/ETF 没有 PE/PB/PS ⇒「口径不适用」；
  🔴 港股/普通股票没有倍数 = **数据缺失**，不能豁免。

本模块不联网也能跑（只有取交易日历时要行情服务），可离线单测。
"""

from __future__ import annotations

import os
import pathlib
import sys

BASE = pathlib.Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

# ---------------- 交易日历（库外基准） ----------------

# 每个市场的候选基准源（第一个能取到交易日就用它）
CALENDAR_SOURCES = {
    "a": [("1.000001", "上证指数")],
    "hk": [("100.HSI", "恒生指数"), ("116.00700", "腾讯控股"), ("116.00100", "MiniMax")],
}


def trading_days(market: str = "a", days: int = 90, timeout: int = 30) -> list:
    """返回该市场最近的交易日列表（升序，'YYYY-MM-DD'）。

    取不到就抛异常 —— **不拿工作日近似**：法定假期会让「工作日近似」
    凭空多出好几个「应有却没有」的日子，巡检会天天误报。
    """
    import market_data
    mkt = str(market or "a").strip().lower()
    if mkt not in CALENDAR_SOURCES:
        raise ValueError("未知市场: %s" % market)
    last_err = ""
    for secid, label in CALENDAR_SOURCES[mkt]:
        try:
            payload = market_data.service_get(
                "/kline", {"secid": secid, "source": "tx", "days": int(days)},
                timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            last_err = "%s: %s" % (label, str(exc)[:120])
            continue
        out = set()
        for line in (payload.get("klines") or []):
            d = str(line).split(",")[0][:10]
            if len(d) == 10 and d[4] == "-" and d[7] == "-":
                out.add(d)
        if out:
            return sorted(out)
        last_err = "%s: 返回空" % label
    raise RuntimeError("取交易日历失败: %s" % last_err)


def last_trading_day(market: str = "a", days: int = 90, timeout: int = 30) -> str:
    """最近一个交易日（'' = 取不到）。"""
    try:
        cal = trading_days(market, days=days, timeout=timeout)
    except Exception:  # noqa: BLE001
        return ""
    return cal[-1] if cal else ""


def lag_days(calendar: list, data_date: str) -> int:
    """数据日期落后多少个交易日（0 = 最新）。

    🔴 用**交易日个数**而不是自然天：法定假期/周末下自然天会虚报滞后。
    """
    if not calendar:
        return 999
    if not data_date:
        return 999
    d = str(data_date)[:10]
    return sum(1 for x in calendar if x > d)


# ---------------- 巡检 ----------------

# A 股基金/ETF 代码段（15/16/50/51/52/56/58 开头）。A 股股票不会撞上这些段
# （沪深股票是 00/30/60/68/83/87 开头）⇒ 这个判据是安全的。
FUND_PREFIXES = ("15", "16", "50", "51", "52", "56", "58")

# 每个市场要盯的表：[(表名, 中文标签)]
TABLES = {
    "a": [("sa_market_kline", "日K"), ("sa_stock_valuation", "估值")],
    "hk": [("sa_hk_kline", "日K"), ("sa_hk_valuation", "估值")],
}


def is_fund(code: str) -> bool:
    """基金/ETF（没有 PE/PB/PS ⇒ 估值维度口径不适用）。"""
    c = str(code or "").strip()
    return len(c) == 6 and c.isdigit() and c.startswith(FUND_PREFIXES)


def _traded_codes(conn, market: str = "a") -> list:
    """买过的代码（sa_trades side='buy'）—— 覆盖面跟着买入记录自动长。"""
    want_len = 5 if str(market).lower() == "hk" else 6
    out = set()
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT code FROM sa_trades WHERE side = 'buy'")
        for r in cur.fetchall() or []:
            c = str((r or [None])[0] or "").strip()
            if len(c) == want_len and c.isdigit():
                out.add(c)
    return sorted(out)


def _kline_dates(conn, table: str, codes: list) -> dict:
    """{code: 最后日期}"""
    out = {}
    if not codes:
        return out
    with conn.cursor() as cur:
        cur.execute("SELECT code, max(trade_date) FROM %s "
                    "WHERE code = ANY(%%s) GROUP BY code" % table, (codes,))
        for c, d in cur.fetchall() or []:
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
        for c, d, pe, pb, ps in cur.fetchall() or []:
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


def check_market(conn, market: str = "a", calendar=None) -> dict:
    """巡检一个市场。返回 {market, codes, calendar, last_trading_day, tables, stale_total}"""
    mkt = str(market or "a").strip().lower()
    is_hk = (mkt == "hk")
    codes = _traded_codes(conn, mkt)
    cal = list(calendar) if calendar is not None else trading_days(mkt)
    last_td = cal[-1] if cal else ""
    tables = []
    stale_total = 0
    for table, label in TABLES.get(mkt, []):
        if table.endswith("valuation"):
            rows = _valuation_rows(conn, table, codes)
        else:
            rows = {c: {"date": d, "multiples": (1, 1, 1)}
                    for c, d in _kline_dates(conn, table, codes).items()}
        bad, na = [], []
        for c in codes:
            row = rows.get(c) or {}
            d = row.get("date") or ""
            if table.endswith("valuation") and not _has_multiples(row):
                # 🔴 只有**基金/ETF** 才是「口径不适用」（本来就没有 PE/PB/PS）。
                #    港股/普通股票没有倍数 = **数据缺失**，不能豁免
                if not is_hk and is_fund(c):
                    na.append({"code": c, "date": d or "无记录"})
                    continue
                bad.append({"code": c, "date": d or "无记录", "lag": lag_days(cal, d)})
                continue
            lag = lag_days(cal, d)
            if lag > 0:
                bad.append({"code": c, "date": d or "无记录", "lag": lag})
        stale_total += len(bad)
        tables.append({"table": table, "label": label, "total": len(codes),
                       "ok": len(codes) - len(bad) - len(na),
                       "stale": bad, "not_applicable": na})
    return {"market": mkt, "codes": codes, "calendar": cal,
            "last_trading_day": last_td, "tables": tables,
            "stale_total": stale_total}


def check_all(conn) -> dict:
    """巡检 A 股 + 港股。返回 {markets, stale_total, checked_at}"""
    out = []
    for mkt in ("a", "hk"):
        try:
            out.append(check_market(conn, mkt))
        except Exception as exc:  # noqa: BLE001
            out.append({"market": mkt, "error": str(exc)[:200], "tables": [],
                        "codes": [], "calendar": [], "last_trading_day": "",
                        "stale_total": 0})
    return {"markets": out,
            "stale_total": sum(m.get("stale_total") or 0 for m in out),
            "checked_at": None}


# ---------------- 文案（微信友好：短行 + 「·」列表） ----------------

def format_freshness(res: dict, limit: int = 8) -> str:
    """新鲜度巡检 → 微信短文本。"""
    r = res or {}
    lines = ["数据新鲜度巡检"]
    stale = 0
    for m in (r.get("markets") or []):
        if m.get("error"):
            lines.append("· %s：查不到（%s）" % (m.get("market"), m.get("error")))
            stale += 1
            continue
        for t in (m.get("tables") or []):
            lines.append("· %s%s：%d 只齐全｜停留 %d｜不适用 %d（截至 %s）"
                         % (m.get("market"), t.get("label"), t.get("ok") or 0,
                            len(t.get("stale") or []), len(t.get("not_applicable") or []),
                            m.get("last_trading_day") or "取不到"))
            stale += len(t.get("stale") or [])
            for s in (t.get("stale") or [])[:limit]:
                lines.append("   停留 %s：最后 %s（落后 %d 个交易日）"
                             % (s.get("code"), s.get("date"), s.get("lag")))
    lines.append("合计数据停留 %d 项" % (r.get("stale_total") if r.get("stale_total") is not None else stale))
    return "\n".join(lines)
