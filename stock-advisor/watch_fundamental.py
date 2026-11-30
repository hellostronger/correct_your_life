"""自选股基本面行（盈利 / 股息率 / PE TTM）：纯计算，不 import app。

口径（勿改）：
- 盈利状态由 **PE TTM 的符号**判定：pe>0 → 盈利、pe<0 → 亏损（TTM 净利>0 即
  盈利）；pe 缺 → None（指数/缺数据，诚实显示 —）。
- PE = quote.pe（腾讯 f39：A股原生、美股原生、港股由 data_service 腾讯回填）。
- 股息率 = DPS_TTM / 现价 × 100（同币种相除，与汇率无关）；DPS 来自东财分红
  明细（仅A股，data_service /dividend；港股/美股暂无源 → dps None 不编造）。
  现价缺失 → 股息率 None（没有价格就不给收益率）。
- 定投/涨幅列在 watch_fluct.perf_row，这里只管基本面三件套。
"""
from __future__ import annotations


def _num(v):
    if isinstance(v, (int, float)) and v == v:
        return float(v)
    return None


def fundamental_row(quote: dict, dps: dict | None) -> dict:
    """盈利/PE 的数据源优先级（2026-11-29 晶泰案例后定稿）：
    - **港股：真实 TTM 归母净利**（data_service 附带 ttm_profit/eps_ttm，来自东财
      F10 主指标表）——腾讯 f39 对港股不是真实 TTM（02228 给 +148x，实际 TTM 亏损）；
      PE 展示 = 现价 / TTM EPS（eps_ttm ≤ 0 → 亏损，PE 无意义 None）；
    - A股/其他：行情 f39 符号（腾讯 TTM，与东财一致已验证）。"""
    q = quote or {}
    d = dps or {}
    price = _num(q.get("price"))
    price = price if price and price > 0 else None
    ttm = _num(d.get("ttm_profit"))
    eps_ttm = _num(d.get("eps_ttm"))
    if ttm is not None:
        profit_ok = ttm > 0
        profit = "盈利" if profit_ok else "亏损"
        pe = (round(price / eps_ttm, 2)
              if (eps_ttm and eps_ttm > 0 and price) else None)
    else:
        pe = _num(q.get("pe"))
        pe = pe if pe else None                       # 0 视为无意义
        profit_ok = (pe > 0) if pe else None
        profit = ("盈利" if pe > 0 else "亏损") if pe else None
    # 破净（2026-11-30 用户要求）：PB = 股价/每股净资产。数据源分市场——
    # 港股用东财 F10 PB_TTM（腾讯港股 f46 实测为空），A股用腾讯 f46。
    # 判定：0 < PB < 1 = 破净；PB < 0 = 负净资产（资不抵债，单独标注，不混为破净）。
    pb = _num(d.get("pb"))
    if pb is None:
        pb = _num(q.get("pb"))
    below_bv = True if (pb is not None and 0 < pb < 1) else None
    negative_equity = True if (pb is not None and pb < 0) else None
    dps_ttm = _num(d.get("dps_ttm"))
    # dps 0.0 是**真零分红**（data_service 成功拉取且窗内无事件），必须与缺数据
    # (None) 区分——2026-11-29 用户问「儒意为什么没有股息率」：0.00% 才是答案。
    dps_ttm = dps_ttm if dps_ttm is not None and dps_ttm >= 0 else None
    div_yield = (round(dps_ttm / price * 100, 2)
                 if (dps_ttm is not None and price) else None)
    return {"pe": pe,
            "profit": profit,
            "profit_ok": profit_ok,
            "div_yield": div_yield,
            "dps_ttm": dps_ttm,
            "last_ex_date": d.get("last_ex_date"),
            "ttm_profit": ttm,
            "ttm_ccy": d.get("currency"),
            "pb": round(pb, 2) if pb is not None else None,
            "below_bv": below_bv,
            "negative_equity": negative_equity,
            "rev_yoy": (round(_num(d.get("rev_yoy")), 2) if _num(d.get("rev_yoy")) is not None else None),
            "rev_qoq": (round(_num(d.get("rev_qoq")), 2) if _num(d.get("rev_qoq")) is not None else None),
            "np_yoy": (round(_num(d.get("np_yoy")), 2) if _num(d.get("np_yoy")) is not None else None),
            "np_qoq": (round(_num(d.get("np_qoq")), 2) if _num(d.get("np_qoq")) is not None else None),
            "cumulative": bool(d.get("cumulative")),
            "report_date": d.get("report_date"),
            "report_type": d.get("report_type"),
            "note": d.get("note") or d.get("error")}
