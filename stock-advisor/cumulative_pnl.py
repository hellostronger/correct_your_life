# -*- coding: utf-8 -*-
"""逐票累计盈亏（从第一笔成交算到现在）—— 纯计算层，零 IO、不联网、不碰数据库。

用户要的是「每个股票从第一笔开始算的累计亏损，再加总」：
快照页原本只有**账户级**累计（从开户日 2026-01-09 起、系统口径），
没有「每只票自己亏了多少」的明细，而且**已清仓的票在持仓接口里已经归零** ——
它的历史亏损查不到了。这个模块补的就是这块：**只看全部历史流水**，
逐票重算一遍从第一笔到现在的累计盈亏。

口径（写清楚，别让人误用）
------------------------
· **移动平均成本法**（与 app.calc_position 同一口径）：
  买入后成本 = (原成本 + 买入金额) / (原股数 + 买入股数)；
  卖出时按**当时**的移动平均成本结转已实现盈亏，**卖出本身不改变平均成本**；
  清仓（股数归零）后平均成本一并归零，下一轮买入重新起算。
· **累计盈亏 = 已实现盈亏 + 当前浮动盈亏**（浮动 = (现价 − 平均成本) × 当前股数）。
  清仓的票浮动为 0，累计 = 已实现 —— 这样**卖掉的票不会从累计里消失**。
· **起点是每只票自己的第一笔成交**（不是账户开户日），所以每行都给 first_date。
· **收益率分母 = 该票累计买入成交额**（buy_amount）。用累计投入额而不是当前市值，
  因为清仓票的持仓成本已经是 0，用它当分母会算出无意义的百分比。
· **缺现价不猜**：拿不到现价的票，浮动盈亏记 None、累计只算已实现，
  并在 missing_prices 里点名 —— 不能拿 0 价把亏损抹掉。
· **币种**：5 位代码 = HKD，其余 = CNY；**分币种算完再按 fx 折成人民币合计**，
  绝不能把 HKD 和 CNY 直接相加。收益率用原币算（同一币种内比率，汇率不影响）。
"""
from __future__ import annotations

import math
import re


def is_hk(code: str) -> bool:
    """5 位数字 = 港股（HKD），其余按 A 股（CNY）。与 app._market_of 同口径。"""
    return bool(re.fullmatch(r"\d{5}", str(code)))


def currency_of(code: str) -> str:
    return "HKD" if is_hk(code) else "CNY"


def _f(v, default=0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _r(v, n=2) -> float:
    return round(_f(v), n)


def _date10(v) -> str:
    return str(v or "")[:10]


def _sort_key(t: dict):
    d = _date10(t.get("date") or t.get("trade_date"))
    try:
        i = int(t.get("id"))
    except (TypeError, ValueError):
        i = 0
    return (d, i)


def compute_cumulative(trades: list[dict], prices: dict | None = None,
                       fx: float = 1.0, names: dict | None = None) -> dict:
    """逐票累计盈亏 + 合计。

    trades: sa_trades 行（需含 code / trade_date|date / side / shares / price）
    prices: {code: 现价}（缺价的票不猜）
    fx:     HKD -> CNY 汇率（1.0 表示不需要折算）
    names:  {code: 名称}
    """
    prices = prices or {}
    names = names or {}
    try:
        fx = float(fx) or 1.0
    except (TypeError, ValueError):
        fx = 1.0

    by_code: dict = {}
    for t in (trades or []):
        if not isinstance(t, dict):
            continue
        code = str(t.get("code") or "")
        side = str(t.get("side") or "").lower()
        if not code or side not in ("buy", "sell"):
            continue
        d = _date10(t.get("date") or t.get("trade_date"))
        qty = int(_f(t.get("shares")))
        px = _f(t.get("price"))
        if qty <= 0:
            continue
        st = by_code.setdefault(code, {
            "code": code, "name": names.get(code, ""),
            "currency": currency_of(code),
            "shares": 0.0, "cost": 0.0, "avg_cost": 0.0,
            "realized": 0.0, "buy_amount": 0.0,
            "first_date": d, "last_date": d, "trades": 0,
            "sell_amount": 0.0,
        })
        st["trades"] += 1
        if d:
            st["first_date"] = min(st["first_date"] or d, d)
            st["last_date"] = max(st["last_date"] or d, d)
        if side == "buy":
            st["cost"] += px * qty
            st["shares"] += qty
            st["avg_cost"] = (st["cost"] / st["shares"]) if st["shares"] > 0 else 0.0
            st["buy_amount"] += px * qty
        else:
            # 卖出：按**当时**的移动平均成本结转已实现；平均成本不变
            if st["avg_cost"] > 0:
                st["realized"] += (px - st["avg_cost"]) * qty
                st["cost"] -= st["avg_cost"] * qty
            st["shares"] -= qty
            st["sell_amount"] += px * qty
            if st["shares"] <= 1e-9:      # 清仓：成本归零，下一轮买入重新起算
                st["shares"] = 0.0
                st["cost"] = 0.0
                st["avg_cost"] = 0.0

    rows = []
    missing = []
    tot_real = tot_unreal = tot_total = 0.0
    tot_buy = tot_cost = tot_mv = 0.0
    cur_real = cur_unreal = cur_total = 0.0
    hk_real = hk_unreal = hk_total = 0.0
    hk_buy = hk_cost = hk_mv = 0.0
    for code, st in by_code.items():
        price = prices.get(code)
        has_price = price is not None and float(price) > 0
        if not has_price:
            missing.append(code)
            price = None
        else:
            price = float(price)
        unreal = None
        if has_price and st["shares"] > 0 and st["avg_cost"] > 0:
            unreal = (price - st["avg_cost"]) * st["shares"]
        elif st["shares"] <= 0:
            unreal = 0.0            # 已清仓：没有浮动
        total = st["realized"] + (unreal if unreal is not None else 0.0)
        mv = (price * st["shares"]) if (has_price and st["shares"] > 0) else 0.0
        r = fx if st["currency"] == "HKD" else 1.0
        pct = None
        if st["buy_amount"] > 0:
            pct = round(total / st["buy_amount"] * 100.0, 4)
        rows.append({
            "code": code, "name": st["name"], "currency": st["currency"],
            "first_date": st["first_date"], "last_date": st["last_date"],
            "trades": st["trades"],
            "shares_now": int(st["shares"]), "avg_cost": _r(st["avg_cost"], 4),
            "price_now": _r(price, 4) if price is not None else None,
            "has_price": has_price,
            "realized": _r(st["realized"]),
            "unrealized": _r(unreal) if unreal is not None else None,
            "total": _r(total),
            "total_cny": _r(total * r),
            "realized_cny": _r(st["realized"] * r),
            "unrealized_cny": _r(unreal * r) if unreal is not None else None,
            "buy_amount": _r(st["buy_amount"]),
            "buy_amount_cny": _r(st["buy_amount"] * r),
            "cost_now_cny": _r(st["cost"] * r),
            "market_value_cny": _r(mv * r),
            "total_pct": pct,
        })
        tot_real += st["realized"] * r
        tot_buy += st["buy_amount"] * r
        tot_cost += st["cost"] * r
        tot_mv += mv * r
        if unreal is not None:
            tot_unreal += unreal * r
        tot_total += total * r
        if st["currency"] == "HKD":
            hk_real += st["realized"] * r
            hk_unreal += (unreal or 0.0) * r
            hk_total += total * r
            hk_buy += st["buy_amount"] * r
            hk_cost += st["cost"] * r
            hk_mv += mv * r
        else:
            cur_real += st["realized"] * r
            cur_unreal += (unreal or 0.0) * r
            cur_total += total * r

    # 最亏的排最前（用户先看亏的）
    rows.sort(key=lambda x: (x["total_cny"], x["code"]))
    tot_pct = round(tot_total / tot_buy * 100.0, 4) if tot_buy > 0 else None
    return {
        "ok": True,
        "by_code": rows,
        "totals": {
            "realized_cny": _r(tot_real), "unrealized_cny": _r(tot_unreal),
            "total_cny": _r(tot_total), "buy_amount_cny": _r(tot_buy),
            "cost_now_cny": _r(tot_cost), "market_value_cny": _r(tot_mv),
            "total_pct": tot_pct,
            "codes": len(rows), "trades": sum(x["trades"] for x in rows),
            "losing_codes": sum(1 for x in rows if x["total_cny"] < 0),
        },
        "by_currency": {
            "CNY": {"realized_cny": _r(cur_real), "unrealized_cny": _r(cur_unreal),
                    "total_cny": _r(cur_total)},
            "HKD": {"realized_cny": _r(hk_real), "unrealized_cny": _r(hk_unreal),
                    "total_cny": _r(hk_total), "buy_amount_cny": _r(hk_buy),
                    "cost_now_cny": _r(hk_cost), "market_value_cny": _r(hk_mv)},
        },
        "missing_prices": sorted(missing),
        "fx": fx,
        "method": ("逐票移动平均成本法：累计盈亏 = 已实现 + 浮动；起点为每票第一笔成交；"
                   "收益率分母 = 累计买入成交额；港股按 fx 折人民币"),
    }
