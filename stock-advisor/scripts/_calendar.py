# -*- coding: utf-8 -*-
"""交易日历（经 101 行情服务的腾讯源）—— **独立于本库**的真实交易日。

🔴 为什么基准不能取自本库（2026-12-28 用户指令「禁止再出现数据停留」的根因）：
「哪张表最新」本身就是被检查的对象 ⇒ 若拿本库当基准，
   所有表**一起**停更时反而「大家一致 ⇒ 没问题」⇒ 永远发现不了停更。
所以基准必须来自**库外**：101 的 /kline（腾讯源）拿指数日线 ——
   那是市场自己产生的交易日，跟本库同步与否无关。

实测（2026-12-28，101）：
    A股 secid=1.000001  → 60 根（2026-09-28 ~ 2026-12-25）
    港股 secid=100.HSI  → 60 根（2026-09-30 ~ 2026-12-24，12-25 是港股法定假期）
"""
from __future__ import annotations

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
    """最近一个交易日（'' 表示取不到）。"""
    try:
        cal = trading_days(market, days=days, timeout=timeout)
    except Exception:  # noqa: BLE001
        return ""
    return cal[-1] if cal else ""


def lag_days(calendar: list, data_date: str) -> int:
    """数据日期落后多少个交易日（0 = 最新）。

    🔴 用**交易日个数**而不是自然天：法定假期/周末下自然天会虚报滞后。
    """
    if not calendar or not data_date:
        return 0 if not calendar else 999
    d = str(data_date)[:10]
    return sum(1 for x in calendar if x > d)
