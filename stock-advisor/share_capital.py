# -*- coding: utf-8 -*-
"""股本与市值口径（2026-12-20 需求 id=12）。

背景
----
需求原文：「港股股缺少总股本/总市值字段，流通盘只能反推」。
详情：做智谱(02513)、MiniMax(00100)的市值/股价换算时，工具只能给流通盘
（成交量/换手率逐日反推的中位数，窗口内历史值），拿不到交易所登记的总股本与
总市值。后果：按目标市值反推股价只能用流通盘算，得出的是上限；总股本里含
未流通的老股，同等总市值对应股价更低，算出来的目标价会偏乐观。

口径为什么必须分清
------------------
「总市值 ÷ 现价 = 总股本」与「流通市值 ÷ 现价 = 流通股本」是**两个不同的数**。
实测智谱（2026-12-20，现价 510.0 HKD）：

    总股本 487,588,090 股（东财 F10 已发行股份）→ 总市值 2486.70 亿
    流通股本 263,059,605 股（东财 F10 港股类别股份）→ 流通市值 1341.60 亿
    流通只占总股本的 54.0%

同一个「目标市值 2486.70 亿」：

    按总股本反推 → 510.00 HKD（正确口径）
    按流通股本反推 → 945.14 HKD（**高 85.3%**，这就是「偏乐观」的量级）

所以本模块**永远同时给两个口径并标明用的是哪个**，绝不只给流通口径。

数据源
------
1. **东财 RPT_HKF10_FN_MAININDICATOR**（datacenter.eastmoney.com，港股 F10 主指标）
   交易所/公司披露口径：
   · ISSUED_COMMON_SHARES = 已发行股份总数（**总股本**）
   · HK_COMMON_SHARES     = 港股类别股份数（**流通股本**，港股口径）
   · OPERATE_INCOME       = 累计营业收入（收入口径见 company_valuation.py）
   实测交叉验证：487,588,090 × 510.0 = 248,669,925,900，与腾讯行情 f45（总市值）
   **逐位一致**；f44（流通市值）1341.60 亿同样一致。
2. **腾讯行情 f45/f44**（经 101 /quote）：总市值 / 流通市值，单位**亿原币**。
   只用来交叉校验 —— 行情里的市值是**算出来的**，股本才是登记数。
3. **sa_stock_valuation**（A股）：东财 datacenter 的估值历史，带
   total_shares / free_shares / total_market_cap / circulating_market_cap。

边界
----
- 港股的「总股本」含未上市流通的老股 / 内资股，**不能**当可买量；
  「流通股本」也不等于「港股通可买量」（后者还要扣掉持股占比门槛）。
- 本模块只做口径与换算，**不判断贵贱**、不给买卖建议。
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_HK_F10_URL = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
               "?reportName=RPT_HKF10_FN_MAININDICATOR&columns=ALL&pageSize=12"
               "&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
               "&filter=(SECUCODE%3D%22{code}.HK%22)")
_HK_REFERER = "https://emweb.securities.eastmoney.com/"

# 口径标签：写进输出，调用方不许自己编
CALIBER_TOTAL = "total"      # 总股本口径（含未流通老股）
CALIBER_FLOAT = "float"     # 流通股本口径

# 交叉校验容差：总股本差 1% 以内算一致
CROSS_CHECK_TOL_PCT = 1.0


# ---------------------------------------------------------------------------
# 取数（唯一的 IO 出口；测试全部走下面这些纯函数）
# ---------------------------------------------------------------------------

def fetch_hk_f10(code: str, timeout: int = 20) -> list[dict]:
    """港股 F10 主指标原始行。取不到就返回 []（**不抛异常**，让上层如实说缺数据）。

    ⚠ 本机不通东财 push2his，但 datacenter.eastmoney.com 是另一个域名、
    实测可达（valuation_data.py 早就在用它抓 A 股估值）。
    """
    c = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(c) != 5:
        return []
    url = _HK_F10_URL.format(code=c)
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Referer": _HK_REFERER})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:                     # noqa: BLE001
        return []
    if not payload.get("success", True):
        return []
    result = payload.get("result")
    if not isinstance(result, dict):
        return []
    return list(result.get("data") or [])


# ---------------------------------------------------------------------------
# 纯计算
# ---------------------------------------------------------------------------

def _num(v):
    """安全转 float：None / '-' / 非数字 → None（绝不返回 0 冒充缺数据）。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:                 # NaN
        return None
    return f


def parse_f10(rows: list) -> list:
    """东财 F10 行 → 归一化报告期列表（按报告期倒序）。

    每项：{report_date, report_type, revenue, revenue_prev, revenue_yoy,
           issued_shares, hk_shares, currency}
    """
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        d = str(r.get("REPORT_DATE") or "")[:10]
        if not d:
            continue
        out.append({
            "report_date": d,
            "report_type": str(r.get("REPORT_TYPE") or ""),
            "revenue": _num(r.get("OPERATE_INCOME")),
            "revenue_prev": _num(r.get("OPERATE_INCOME_SQ")),
            "revenue_yoy": _num(r.get("OPERATE_INCOME_YOY")),
            "issued_shares": _num(r.get("ISSUED_COMMON_SHARES")),
            "hk_shares": _num(r.get("HK_COMMON_SHARES")),
            "currency": str(r.get("CURRENCY") or ""),
        })
    out.sort(key=lambda x: x["report_date"], reverse=True)
    return out


def latest_with_field(periods: list, field: str) -> dict:
    """最近一期带指定字段值的报告期（连同它的报告期/口径一起返回）。"""
    for p in periods or []:
        v = _num(p.get(field))
        if v and v > 0:
            return {"value": v, "report_date": p.get("report_date"),
                    "report_type": p.get("report_type"),
                    "currency": p.get("currency")}
    return {"value": None, "report_date": None, "report_type": None,
            "currency": ""}


def implied_shares(market_cap: float, price: float) -> float | None:
    """总市值 ÷ 现价 = 股本（股）。市值单位与现价单位必须一致（都是原币）。"""
    mc = _num(market_cap)
    px = _num(price)
    if not mc or not px or px <= 0 or mc <= 0:
        return None
    return mc / px


def price_for_mcap(market_cap: float, shares: float) -> float | None:
    """目标市值 ÷ 股本 = 对应股价。"""
    mc = _num(market_cap)
    sh = _num(shares)
    if not mc or not sh or sh <= 0 or mc <= 0:
        return None
    return mc / sh


def float_backout(bars: list) -> dict:
    """换手率反推流通股本（**对照口径**，不是登记数）。

    每天：流通股本 ≈ 当日成交量 / 当日换手率；窗口内取中位数。
    这是需求里说的「成交量/换手率逐日反推的中位数」—— 它的毛病是
    ① 换手率本身按流通盘算，反推的是「口径一致的近似」，不是交易所登记数；
    ② 窗口内公司增发/回购会让中位数偏离当期真实流通盘。
    所以本模块把它当**交叉校验的对照组**，永远标 caliber=float、
    source=turnover_backout，不与登记口径混用。
    """
    vals = []
    for b in bars or []:
        if not isinstance(b, dict):
            continue
        tr = _num(b.get("turnover_rate"))
        vol = _num(b.get("volume"))
        if tr and tr > 0 and vol and vol > 0:
            vals.append(vol / tr)
    if not vals:
        return {"value": None, "samples": 0, "note": "没有换手率，无法反推流通盘"}
    vals.sort()
    n = len(vals)
    med = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2.0
    return {"value": med, "samples": n,
            "note": "换手率反推的中位数（近似，不是交易所登记数）"}


def _cross(field: str, a: float, b: float, a_label: str, b_label: str) -> dict:
    """两个来源的同一个量做对比。"""
    a = _num(a)
    b = _num(b)
    row = {"field": field, "a": a, "b": b, "a_label": a_label,
           "b_label": b_label, "dev_pct": None, "verdict": "只有一方有数据"}
    if a and b and a > 0 and b > 0:
        dev = (b / a - 1.0) * 100.0
        row["dev_pct"] = round(dev, 4)
        row["verdict"] = ("一致" if abs(dev) <= CROSS_CHECK_TOL_PCT
                          else "不一致（%.2f%%）" % dev)
    return row


def build_report(*, code: str = "", name: str = "", quote: dict = None,
                 f10_rows: list = None, valuation_row: dict = None,
                 bars: list = None, target_mcap: float = None,
                 currency: str = "") -> dict:
    """股本与市值口径报告（主口径 = 登记总股本）。

    输入：
      quote         101 /quote 的条目：{price, market_cap(亿原币), ...}
      f10_rows      东财港股 F10 原始行（港股）
      valuation_row sa_stock_valuation 最新一行（A股）
      bars          日 K（含 volume / turnover_rate），只用于换手率反推对照
      target_mcap   目标市值（元，原币）→ 反推股价
    """
    quote = quote if isinstance(quote, dict) else {}
    vrow = valuation_row if isinstance(valuation_row, dict) else {}
    notes: list = []
    warnings: list = []
    caveats: list = []

    price = _num(quote.get("price"))
    cur = currency or str(quote.get("currency") or "") or ""

    # ---- 行情里的市值：单位是**亿原币**（101 /quote 的口径）----
    mcap_yi = _num(quote.get("market_cap"))
    mcap = mcap_yi * 1e8 if mcap_yi else None
    if mcap_yi:
        notes.append("总市值取自实时行情（腾讯 f45），单位已从「亿」换算成元")
    else:
        notes.append("行情没给总市值")

    # ---- 股本：登记口径优先 ----
    periods = parse_f10(f10_rows or [])
    total_shares = None
    total_src = ""
    float_shares = None
    float_src = ""

    iss = latest_with_field(periods, "issued_shares")
    if iss["value"]:
        total_shares = iss["value"]
        total_src = "em_f10_issued_shares"
        notes.append("总股本来自东财港股 F10「已发行股份总数」，报告期 %s"
                     % (iss["report_date"] or "?"))
    hks = latest_with_field(periods, "hk_shares")
    if hks["value"]:
        float_shares = hks["value"]
        float_src = "em_f10_hk_shares"
        notes.append("流通股本来自东财港股 F10「港股类别股份数」，报告期 %s"
                     % (hks["report_date"] or "?"))

    v_total = _num(vrow.get("total_shares"))
    v_float = _num(vrow.get("free_shares"))
    if not total_shares and v_total:
        total_shares = v_total
        total_src = "valuation_db_total_shares"
        notes.append("总股本来自 sa_stock_valuation（东财估值历史）")
    if not float_shares and v_float:
        float_shares = v_float
        float_src = "valuation_db_free_shares"
        notes.append("流通股本来自 sa_stock_valuation 的 free_shares")

    # 行情反推：只作交叉校验（行情市值是算出来的，不是登记数）
    implied_total = implied_shares(mcap, price) if (mcap and price) else None

    # 换手率反推：对照组
    bo = float_backout(bars)
    if bo.get("value") and not float_shares:
        float_shares = bo["value"]
        float_src = "turnover_backout"
        warnings.append("流通股本只有换手率反推的近似值（%d 个样本），"
                        "不是交易所登记数，误差可能不小" % bo.get("samples", 0))
    cross = []
    if implied_total and total_shares:
        cross.append(_cross("total_shares", total_shares, implied_total,
                            "登记总股本", "总市值÷现价"))
    v_mcap = _num(vrow.get("total_market_cap"))
    if v_mcap and mcap:
        cross.append(_cross("total_market_cap", mcap, v_mcap,
                            "实时行情总市值", "估值库总市值"))
    v_float_mcap = _num(vrow.get("circulating_market_cap"))
    if v_float_mcap and float_shares and price:
        cross.append(_cross("free_float_market_cap",
                            float_shares * price, v_float_mcap,
                            "流通股本×现价", "估值库流通市值"))

    # ---- 目标市值 → 股价（两个口径都给）----
    target = None
    if target_mcap:
        tm = _num(target_mcap)
        p_total = price_for_mcap(tm, total_shares) if total_shares else None
        p_float = price_for_mcap(tm, float_shares) if float_shares else None
        gap = None
        if p_total and p_float and p_total > 0:
            gap = (p_float / p_total - 1.0) * 100.0
        target = {
            "target_mcap": tm,
            "price_by_total_shares": p_total,
            "price_by_float_shares": p_float,
            "gap_pct": round(gap, 2) if gap is not None else None,
            "caliber_used": CALIBER_TOTAL,
            "note": ("按目标市值反推股价**必须用总股本口径**：流通股本只占总股本的一部分"
                     "（未流通老股不在里面），用流通股本反推会系统性偏高"
                     + ("（实测高 %.1f%%）" % gap if gap is not None else "")),
        }
        if p_float and p_total and p_float > p_total:
            warnings.append("按流通股本反推的目标价 %s 比总股本口径高 %+.1f%%，"
                            "别拿它当目标价" % (round(p_float, 4), gap))

    float_ratio = None
    if total_shares and float_shares and total_shares > 0:
        float_ratio = round(float_shares / total_shares * 100.0, 2)

    caveats.append("总股本含未上市流通的老股/内资股，不能当可买量；"
                   "流通股本也不等于港股通可买量")
    caveats.append("市值单位是原币（港股为港元），跨市场比较必须先折算")
    if not total_shares:
        warnings.append("拿不到登记总股本，无法按总市值口径反推股价")

    return {
        "ok": bool(total_shares or mcap),
        "code": code, "name": name, "currency": cur,
        "price": price,
        "total_market_cap": mcap,
        "free_float_market_cap": (float_shares * price
                                   if float_shares and price else None),
        "total_shares": total_shares,
        "total_shares_source": total_src,
        "free_float_shares": float_shares,
        "free_float_shares_source": float_src,
        "float_ratio_pct": float_ratio,
        "implied_total_shares_from_mcap": implied_total,
        "caliber": CALIBER_TOTAL,
        "cross_check": cross,
        "target": target,
        "notes": notes,
        "warnings": warnings,
        "caveats": caveats,
        "as_of": (quote.get("updated_at") or ""),
    }
