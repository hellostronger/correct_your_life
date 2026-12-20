# -*- coding: utf-8 -*-
"""公司估值锚定（收入 / PS 口径）—— 纯计算层：不联网、不连库，可离线测。

为什么要有这个
--------------
用户原话（项目需求池 id=13）：「缺大模型公司收入/PS 口径，无法做『合理市值』锚定」。
自选快照里只有营收同比（智谱 +399.74%、MiniMax +283.1%），两家都亏损、PE 无值 ——
**没有收入口径就只能做「市值比例 → 股价」的换算，给不出「应该值多少亿」的结论**。
这个模块补的就是中间那一段：把「收入（TTM）× PS 区间」变成「合理市值区间 → 股价区间」。

收入口径（与 data_service/dividend.py::_fetch_hk_main 一致，别各写一套）
--------------------------------------------------------------------
港股 F10 主指标表（东财 RPT_HKF10_FN_MAININDICATOR）的 OPERATE_INCOME 是
**累计**营收（中报 = 上半年累计、年报 = 全年），不是单季：

    TTM = 最新累计 − 上年同期累计(OPERATE_INCOME_SQ) + 上一个完整财年的全年累计
    最新行本身就是年报（12 月）时 → TTM = 该年报值

**数据不全时 ok=False 并点名缺什么，绝不拿「半年×2」硬凑 TTM** ——
年化是另一回事（annualized_revenue 单列，口径写明「不是 TTM」）。

数据源可注入
------------
本模块不自带网络/数据库依赖：行数据（periods / table_facts / quote / peer）
由调用方（app.py）注入，测试用假数据。唯一采集入口 fetch_f10_periods 也接受
注入的 fetcher（注入时完全不联网），默认实现才走东财 datacenter。

跑法：python company_valuation.py（纯计算层，无 CLI）
"""
from __future__ import annotations

import json
from datetime import date, datetime

# ---------------------------------------------------------------------------
# 建表语句（app.py 拼进 init_db 执行；幂等，可重复跑）
# ---------------------------------------------------------------------------

DDL = """CREATE TABLE IF NOT EXISTS sa_company_fundamentals (
  code        VARCHAR(16) NOT NULL,
  period      VARCHAR(16) NOT NULL DEFAULT '',
  revenue     NUMERIC(24,2),
  currency    VARCHAR(8)  NOT NULL DEFAULT '',
  source      VARCHAR(32) NOT NULL DEFAULT '',
  as_of       TIMESTAMPTZ  NOT NULL DEFAULT now(),
  note        TEXT        NOT NULL DEFAULT '',
  PRIMARY KEY (code, period, source)
);
CREATE INDEX IF NOT EXISTS idx_sa_company_fundamentals_code
  ON sa_company_fundamentals (code, as_of DESC);
"""

# 东财 datacenter F10 主指标表（港股）
_HK_F10_URL = (
    "https://datacenter.eastmoney.com/securities/api/data/v1/get"
    "?reportName=RPT_HKF10_FN_MAININDICATOR&columns=ALL&pageSize=12&pageNumber=1"
    "&sortColumns=REPORT_DATE&sortTypes=-1&filter=(SECUCODE%3D%22{code}.HK%22)"
)
_EM_REFERER = "https://emweb.securities.eastmoney.com/"
_EM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) stock-advisor/company_valuation"

_MONTH_NAMES = {12: "年报", 9: "三季报", 6: "中报", 3: "一季报"}


# ---------------------------------------------------------------------------
# 小工具（脏数据一律走这里，不抛异常）
# ---------------------------------------------------------------------------

def _num(v):
    """宽松转 float：字符串数字（含千分位逗号）/ None / 空 / NaN → None。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        v = v.replace(",", "").replace("，", "").strip()
        if not v:
            return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:            # NaN
        return None
    return f


def _parse_date(v):
    """'2026-06-30' / '2026/06/30' / date / datetime → date（失败 None）。"""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip().replace("/", "-")
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _is_annual(report_date) -> bool:
    """年报判定：报告期落在 12 月（东财 REPORT_DATE 为 12-31）。

    用**月份**判定而不是硬编码 '12-31' 字面量 —— 真实数据是 12-31，但按月份
    判定对测试里相对化出来的日期同样成立，不会在换年后自己失效。
    """
    d = _parse_date(report_date)
    return bool(d and d.month == 12)


def _months_covered(report_date):
    """报告期累计月数：年报 12 / 三季报 9 / 中报 6 / 一季报 3（认不出来 → None）。"""
    d = _parse_date(report_date)
    if not d:
        return None
    return {12: 12, 9: 9, 6: 6, 3: 3}.get(d.month)


def _default_report_type(d) -> str:
    """没有 REPORT_TYPE 时按月份生成（2026年中报 / 2025年年报 / …）。"""
    name = _MONTH_NAMES.get(d.month)
    if not name:
        return "%d月报告期" % d.month
    return "%d年%s" % (d.year, name)


def _hk_code(code) -> str:
    """'02513' / '02513.HK' → '02513'（东财 SECUCODE 用 5 位港股代码）。"""
    s = str(code or "").strip().upper()
    if s.endswith(".HK"):
        s = s[:-3]
    if s.startswith("HK") and len(s) > 2:
        s = s[2:]
    return s.zfill(5) if s.isdigit() else s


# ---------------------------------------------------------------------------
# 报告期归一化
# ---------------------------------------------------------------------------

def parse_f10_periods(rows: list) -> list:
    """东财 RPT_HKF10_FN_MAININDICATOR 行 → 归一化报告期列表（新的在前）。

    每项：
      report_date    'YYYY-MM-DD'
      report_type    '2026年中报'（缺 REPORT_TYPE 时按月份生成）
      revenue        累计营业收入（OPERATE_INCOME，港股是**累计**口径）
      revenue_prev   上年同期累计营收（OPERATE_INCOME_SQ）
      revenue_yoy    营收同比 %（OPERATE_INCOME_YOY）
      issued_shares  已发行股份总数 = 总股本（ISSUED_COMMON_SHARES）
      hk_shares      港股类别股份数 = 流通股本（HK_COMMON_SHARES）
      currency       币种（HKD / CNY / …）
      is_annual      是否年报（12 月）
    脏行（不是 dict / 没有 REPORT_DATE）直接跳过，不炸。
    """
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        rd = _parse_date(r.get("REPORT_DATE") or r.get("report_date"))
        if not rd:
            continue
        rtype = str(r.get("REPORT_TYPE") or "").strip() or _default_report_type(rd)
        out.append({
            "report_date": rd.isoformat(),
            "report_type": rtype,
            "revenue": _num(r.get("OPERATE_INCOME") if "OPERATE_INCOME" in r
                            else r.get("revenue")),
            "revenue_prev": _num(r.get("OPERATE_INCOME_SQ") if "OPERATE_INCOME_SQ" in r
                                 else r.get("revenue_prev")),
            "revenue_yoy": _num(r.get("OPERATE_INCOME_YOY") if "OPERATE_INCOME_YOY" in r
                                else r.get("revenue_yoy")),
            "issued_shares": _num(r.get("ISSUED_COMMON_SHARES") if "ISSUED_COMMON_SHARES" in r
                                  else r.get("issued_shares")),
            "hk_shares": _num(r.get("HK_COMMON_SHARES") if "HK_COMMON_SHARES" in r
                              else r.get("hk_shares")),
            "currency": str(r.get("CURRENCY") or r.get("currency") or "").strip(),
            "is_annual": _is_annual(rd),
        })
    out.sort(key=lambda x: x["report_date"], reverse=True)
    return out


def _as_periods(periods) -> list:
    """兼容两种传法：已归一化的 periods，或东财 F10 原始行（自动归一化）。"""
    items = [p for p in (periods or []) if isinstance(p, dict)]
    if not items:
        return []
    if any(("OPERATE_INCOME" in p) or ("REPORT_DATE" in p) for p in items):
        return parse_f10_periods(items)
    return sorted(items,
                  key=lambda p: str(p.get("report_date") or ""),
                  reverse=True)


def _period_brief(p) -> dict:
    return {
        "report_date": p.get("report_date"),
        "report_type": p.get("report_type"),
        "revenue": _num(p.get("revenue")),
        "revenue_prev": _num(p.get("revenue_prev")),
    }


# ---------------------------------------------------------------------------
# TTM / 年化
# ---------------------------------------------------------------------------

def ttm_revenue(periods: list) -> dict:
    """TTM 营收（滚动 12 个月）。

    口径（与 data_service/dividend.py::_fetch_hk_main 一致）：
        TTM = 最新累计 − 上年同期累计(OPERATE_INCOME_SQ) + 上一个完整财年的全年累计
        最新报告期本身就是年报（12 月）时 → TTM = 该年报值

    返回 {"ok","value","currency","method","used","note"}。
    **数据不全 → ok=False、value=None，并在 note 里点名缺哪一项**
    （绝不拿「半年×2」硬凑 TTM —— 那不是 TTM）。
    """
    res = {"ok": False, "value": None, "currency": "", "method": "",
           "used": [], "note": ""}
    ps = _as_periods(periods)
    if not ps:
        res["note"] = "没有报告期数据：缺 F10 主指标行，无法算 TTM"
        return res
    latest = ps[0]
    ld = latest.get("report_date")
    res["currency"] = str(latest.get("currency") or "").strip()
    rev = _num(latest.get("revenue"))
    if rev is None:
        res["note"] = "最新报告期(%s)缺营业收入(OPERATE_INCOME)，无法算 TTM" % ld
        return res
    if _is_annual(ld):
        res.update({
            "ok": True, "value": rev,
            "method": "年报即 TTM（最新报告期是 12 月年报，全年累计就是滚动 12 个月）",
            "used": [_period_brief(latest)],
            "note": "最新报告期为年报，TTM 直接取该年全年累计营收",
        })
        return res
    sq = _num(latest.get("revenue_prev"))
    if sq is None:
        res["note"] = ("缺上年同期累计营收(OPERATE_INCOME_SQ)（最新报告期 %s），"
                       "无法算 TTM —— 不拿半年×2 硬凑" % ld)
        return res
    annual = None
    for p in ps[1:]:
        if _is_annual(p.get("report_date")):
            annual = p
            break
    if annual is None:
        res["note"] = ("缺上一个完整财年的全年累计营收（12 月年报行），"
                       "无法算 TTM —— 不拿半年×2 硬凑")
        return res
    annual_rev = _num(annual.get("revenue"))
    if annual_rev is None:
        res["note"] = ("上一个完整财年年报(%s)缺营业收入(OPERATE_INCOME)，无法算 TTM"
                       % annual.get("report_date"))
        return res
    res.update({
        "ok": True,
        "value": rev - sq + annual_rev,
        "method": ("TTM = 最新累计 − 上年同期累计 + 上一完整财年年报"
                   "（港股中报/年报为累计口径）"),
        "used": [_period_brief(latest), _period_brief(annual)],
        "note": "TTM 口径：%s" % (latest.get("report_type") or ld),
    })
    return res


def annualized_revenue(periods: list) -> dict:
    """简单年化（**粗口径**，不是 TTM）。

    年报直接用；中报×2；一季报×4；三季报÷3×4。
    note 必须写明：这是粗口径年化、**不是 TTM**，季节性/一次性收入会让它明显
    偏离真实滚动 12 个月；报告期越靠近年初越不准确。
    """
    res = {"ok": False, "value": None, "method": "", "note": "", "currency": ""}
    ps = _as_periods(periods)
    if not ps:
        res["note"] = "没有报告期数据，无法年化"
        return res
    latest = ps[0]
    ld = latest.get("report_date")
    res["currency"] = str(latest.get("currency") or "").strip()
    rev = _num(latest.get("revenue"))
    if rev is None:
        res["note"] = "最新报告期(%s)缺营业收入(OPERATE_INCOME)，无法年化" % ld
        return res
    months = _months_covered(ld)
    if months is None:
        res["note"] = "认不出报告期月份(%s)，无法年化" % ld
        return res
    if months == 12:
        res.update({
            "ok": True, "value": rev, "method": "年报（12 个月）直接取值",
            "note": "年报本身就是滚动 12 个月，年化与 TTM 等价",
        })
        return res
    factor = 12.0 / months
    res.update({
        "ok": True,
        "value": rev * factor,
        "method": "粗口径年化：%s × %.2f（%d 个月 → 12 个月）"
                  % (latest.get("report_type") or ld, factor, months),
        "note": ("粗口径年化，**不是 TTM**：只按报告期长度线性外推，季节性收入、"
                 "一次性收入都会让它明显偏离真实滚动 12 个月；报告期越靠近年初"
                 "越不准确（只有 %d 个月样本）。" % months),
    })
    return res


# ---------------------------------------------------------------------------
# PS
# ---------------------------------------------------------------------------

def current_ps(*, market_cap: float, revenue: float) -> float | None:
    """当前 PS = 市值 ÷ 收入（市值与收入同币种同口径）。输入不合法 → None。"""
    mc = _num(market_cap)
    rv = _num(revenue)
    if mc is None or rv is None or rv <= 0 or mc < 0:
        return None
    return mc / rv


def implied_ps(*, market_cap: float, revenue: float) -> float | None:
    """隐含 PS（与 current_ps 同义，保留这个别名给不同调用方用）。"""
    return current_ps(market_cap=market_cap, revenue=revenue)


def ps_anchor(*, revenue: float, ps_low: float, ps_high: float,
              total_shares: float, price: float = None,
              currency: str = "HKD", code: str = "") -> dict:
    """按 PS 区间反推合理市值区间 → 对应股价区间。

    合理市值 = 收入 × PS；股价 = 合理市值 ÷ 总股本（**总股本口径**）。
    返回 {"ok","revenue","ps_low","ps_high","mcap_low","mcap_high",
          "price_low","price_high","current_price","current_mcap","current_ps",
          "upside_low_pct","upside_high_pct","currency","notes","caveats"}。
    """
    out = {
        "ok": False, "code": code or "", "currency": currency or "",
        "revenue": None, "ps_low": None, "ps_high": None,
        "mcap_low": None, "mcap_high": None,
        "price_low": None, "price_high": None,
        "current_price": _num(price), "current_mcap": None, "current_ps": None,
        "upside_low_pct": None, "upside_high_pct": None,
        "notes": [], "caveats": [], "error": None,
    }
    notes, caveats = out["notes"], out["caveats"]
    rv = _num(revenue)
    lo = _num(ps_low)
    hi = _num(ps_high)
    sh = _num(total_shares)
    px = _num(price)
    if rv is None or rv <= 0:
        out["error"] = "缺收入口径（或收入 ≤ 0），算不出 PS 锚定"
        return out
    if lo is None or hi is None or lo <= 0 or hi <= 0:
        out["error"] = "PS 区间不合法（ps_low / ps_high 必须是正数）"
        return out
    if sh is None or sh <= 0:
        out["error"] = "缺总股本，算不出对应股价（合理市值区间仍给出）"
        out["ok"] = False
        out["revenue"] = rv
        out["ps_low"], out["ps_high"] = lo, hi
        out["mcap_low"], out["mcap_high"] = rv * lo, rv * hi
        notes.append("市值区间按「收入 × PS」给出；没有总股本 → 给不出股价")
        return out
    if lo > hi:
        lo, hi = hi, lo
        notes.append("PS 区间上下沿写反了，已自动交换")
    out.update({
        "ok": True,
        "revenue": rv,
        "ps_low": lo,
        "ps_high": hi,
        "mcap_low": rv * lo,
        "mcap_high": rv * hi,
        "price_low": rv * lo / sh,
        "price_high": rv * hi / sh,
    })
    if px is not None and px > 0:
        out["current_price"] = px
        out["current_mcap"] = px * sh
        out["current_ps"] = current_ps(market_cap=px * sh, revenue=rv)
        out["upside_low_pct"] = (rv * lo / sh / px - 1.0) * 100.0
        out["upside_high_pct"] = (rv * hi / sh / px - 1.0) * 100.0
    notes.append("口径：总股本(已发行股份总数) × 股价 = 总市值；PS 对应总市值口径")
    notes.append("收入口径由调用方保证（优先 TTM 滚动 12 个月）")
    notes.append("PS 区间是**假设区间**，不是市场共识预期")
    caveats.append("PS 锚定不是目标价：只回答「这个收入能撑起 X 倍 PS 时，"
                   "合理市值/股价是多少」")
    caveats.append("PS 忽略毛利率差异：毛利率差的公司不能直接比 PS")
    caveats.append("高增长公司 PS 会随收入自然回落，用当前 PS 反推市值容易高估")
    return out


def peer_ps_anchor(*, peer_mcap: float, peer_revenue: float,
                   peer_code: str = "", target_revenue: float = None,
                   target_total_shares: float = None, target_price: float = None,
                   currency: str = "HKD", target_code: str = "") -> dict:
    """用对标的（如 Anthropic 的 2 万亿美元市值）的 PS 给目标公司锚定。

    对标 PS = 对标市值 ÷ 对标收入；
    目标合理市值 = 目标收入 × 对标 PS；目标股价 = 目标合理市值 ÷ 目标总股本。
    """
    out = {
        "ok": False,
        "peer_code": peer_code or "", "peer_mcap": None, "peer_revenue": None,
        "peer_ps": None,
        "target_code": target_code or "", "revenue": None,
        "target_mcap": None, "target_price": None,
        "current_price": _num(target_price), "current_mcap": None, "current_ps": None,
        "upside_pct": None, "currency": currency or "",
        "notes": [], "caveats": [], "error": None,
    }
    notes, caveats = out["notes"], out["caveats"]
    pm = _num(peer_mcap)
    pr = _num(peer_revenue)
    tr = _num(target_revenue)
    sh = _num(target_total_shares)
    px = _num(target_price)
    if pm is None or pr is None or pr <= 0:
        out["error"] = "对标缺市值或收入，算不出对标 PS"
        return out
    out["peer_mcap"] = pm
    out["peer_revenue"] = pr
    out["peer_ps"] = pm / pr
    notes.append("对标 PS = 对标市值 ÷ 对标收入 = %.2f 倍" % out["peer_ps"])
    if tr is None or tr <= 0:
        out["error"] = ("目标公司缺收入口径：给不出「应该值多少亿」"
                        "（只能拿对标 PS 本身说事）")
        caveats.append("没有目标收入 → 无法把对标 PS 映射到目标公司")
        return out
    out["revenue"] = tr
    out["target_mcap"] = tr * out["peer_ps"]
    if sh is not None and sh > 0:
        out["target_price"] = out["target_mcap"] / sh
    else:
        caveats.append("缺目标总股本 → 只给合理市值，给不出对应股价")
    if px is not None and px > 0 and sh is not None and sh > 0:
        out["current_price"] = px
        out["current_mcap"] = px * sh
        out["current_ps"] = current_ps(market_cap=px * sh, revenue=tr)
        if out["target_price"]:
            out["upside_pct"] = (out["target_price"] / px - 1.0) * 100.0
    out["ok"] = True
    notes.append("锚定方式：把对标 PS 直接乘到目标公司的收入上（默认同币种）")
    notes.append("目标股价口径：总股本（已发行股份总数）")
    caveats.append("PS 是乘数：对标 PS 偏高/偏低会把结论整体平移")
    caveats.append("只用单一对标样本，不是可比公司组中位数")
    caveats.append("跨市场/跨币种锚定未做汇率与商业模式调整")
    return out


# ---------------------------------------------------------------------------
# 组合出口
# ---------------------------------------------------------------------------

def _pick_fact(table_facts):
    """从 sa_company_fundamentals 行里挑一条最能当收入口径的：
    优先 period='TTM'（已经是滚动 12 个月），其次按 as_of / period 最新。"""
    rows = []
    for r in table_facts or []:
        if not isinstance(r, dict):
            continue
        rev = _num(r.get("revenue"))
        if rev is None or rev <= 0:
            continue
        rows.append((r, rev))
    if not rows:
        return None, None
    ttm_rows = [(r, v) for r, v in rows
                if str(r.get("period") or "").strip().upper() in ("TTM", "LTM", "TTM12")]
    if ttm_rows:
        ttm_rows.sort(key=lambda rv: str(rv[0].get("as_of") or ""), reverse=True)
        return ttm_rows[0][0], ttm_rows[0][1]
    rows.sort(key=lambda rv: (str(rv[0].get("as_of") or ""),
                               str(rv[0].get("period") or "")), reverse=True)
    return rows[0][0], rows[0][1]


def build_report(*, code: str = "", name: str = "", periods: list = None,
                 valuation_row: dict = None, table_facts: list = None,
                 quote: dict = None, total_shares: float = None,
                 price: float = None, market_cap: float = None,
                 ps_low: float = None, ps_high: float = None,
                 peer: dict = None, currency: str = "HKD") -> dict:
    """组合出口：把收入口径 + 股本 + 市值拼成一份「估值锚定」报告。

    收入来源优先级：table_facts（人工/新闻口径） > periods（东财 F10 TTM）
    > valuation_row（A股 ps_ttm 反推）；用了哪个写在 output["revenue_source"]，
    口径说明写在 output["revenue_note"]。

    **没有收入口径时**：ok=False，error 写明「只能做市值比例 → 股价换算，
    给不出『应该值多少亿』」，但仍然返回按目标市值反推的股价（总股本口径）。
    """
    out = {
        "ok": False, "code": code or "", "name": name or "", "currency": currency or "",
        "revenue": None, "revenue_source": "", "revenue_note": "", "revenue_method": "",
        "revenue_as_of": "",
        "total_shares": None, "price": None, "market_cap": None,
        "current_ps": None, "ps_anchor": None, "peer_anchor": None,
        "price_from_mcap": None, "periods": [],
        "notes": [], "caveats": [], "error": None,
    }
    notes, caveats = out["notes"], out["caveats"]
    q = quote if isinstance(quote, dict) else {}

    px = _num(price) if price is not None else _num(q.get("price"))
    mc = _num(market_cap) if market_cap is not None else _num(q.get("market_cap"))
    sh = (_num(total_shares) if total_shares is not None
          else _num(q.get("total_shares") if q.get("total_shares") is not None
                    else q.get("issued_shares")))
    if not out["code"] and q.get("code"):
        out["code"] = str(q.get("code"))
    if not out["name"] and q.get("name"):
        out["name"] = str(q.get("name"))
    if (not currency or currency == "HKD") and q.get("currency"):
        currency = str(q.get("currency"))
    out["currency"] = currency

    ps = _as_periods(periods)
    out["periods"] = ps

    if sh is None and ps:
        sh = _num(ps[0].get("issued_shares"))
        if sh is not None:
            notes.append("总股本来自东财 F10 ISSUED_COMMON_SHARES（已发行股份总数）")
    out["total_shares"] = sh
    out["price"] = px

    if mc is None and px is not None and sh is not None:
        mc = px * sh
        notes.append("市值口径：总股本 × 现价（总市值），与流通市值口径不同")
    out["market_cap"] = mc

    ttm = ttm_revenue(ps) if ps else {"ok": False, "value": None,
                                       "note": "没有报告期数据", "method": ""}
    ann = annualized_revenue(ps) if ps else {"ok": False, "value": None,
                                             "note": "没有报告期数据", "method": ""}
    fact, fact_rev = _pick_fact(table_facts)

    revenue = None
    if fact is not None:
        revenue = fact_rev
        out["revenue_source"] = "table_facts"
        out["revenue_note"] = ("人工/新闻口径（sa_company_fundamentals，"
                               "source=%s，period=%s，as_of=%s）：%s"
                               % (fact.get("source") or "", fact.get("period") or "",
                                  fact.get("as_of") or "", fact.get("note") or ""))
        out["revenue_method"] = str(fact.get("period") or "")
        out["revenue_as_of"] = str(fact.get("as_of") or "")
    elif ttm.get("ok"):
        revenue = ttm.get("value")
        out["revenue_source"] = "periods"
        out["revenue_note"] = "东财 F10 主指标表（港股中报/年报为累计口径）：%s；%s" % (
            ttm.get("note") or "", ttm.get("method") or "")
        out["revenue_method"] = str(ttm.get("method") or "")
        out["revenue_as_of"] = str(ps[0].get("report_date")) if ps else ""
    elif ann.get("ok"):
        revenue = ann.get("value")
        out["revenue_source"] = "periods_annualized"
        out["revenue_note"] = "东财 F10 报告期粗口径年化：%s" % (ann.get("method") or "")
        out["revenue_method"] = str(ann.get("method") or "")
        out["revenue_as_of"] = str(ps[0].get("report_date")) if ps else ""
        caveats.append("收入用的是**粗口径年化，不是 TTM**（TTM 算不出来）："
                       "PS 会因此失真，仅供方向参考")
    else:
        vr = valuation_row if isinstance(valuation_row, dict) else {}
        ps_ttm = _num(vr.get("ps_ttm"))
        mc_vr = _num(vr.get("market_cap")) or mc
        if ps_ttm and ps_ttm > 0 and mc_vr:
            revenue = mc_vr / ps_ttm
            out["revenue_source"] = "valuation_row"
            out["revenue_note"] = "由「市值 ÷ PS_TTM」反推（不是披露口径）"
            out["revenue_method"] = "market_cap / ps_ttm"
            caveats.append("收入是反推出来的：用它再锚 PS 属于循环论证，"
                           "只在没有更真实收入口径时兜底")
    out["revenue"] = revenue

    if revenue is not None:
        out["ok"] = True
        out["current_ps"] = current_ps(market_cap=mc, revenue=revenue)
        notes.append("收入口径：%s" % (out["revenue_note"] or out["revenue_source"]))
        notes.append("PS 口径：总市值 ÷ 收入（同币种）")
    else:
        out["ok"] = False
        out["error"] = ("没有收入口径：只能做『市值比例 → 股价』换算，"
                        "给不出『应该值多少亿』")
        caveats.append("缺收入口径 → 本报告只做市值/股价换算，不给合理市值结论")
        if mc is not None and sh is not None and sh > 0:
            out["price_from_mcap"] = mc / sh
            out["price"] = out["price_from_mcap"]
            notes.append("无收入口径时的股价按「总市值 ÷ 总股本」反推"
                         "（总股本口径），不是估值结论")

    if revenue is not None and ps_low is not None and ps_high is not None:
        out["ps_anchor"] = ps_anchor(revenue=revenue, ps_low=ps_low, ps_high=ps_high,
                                     total_shares=sh if sh is not None else 0,
                                     price=px, currency=currency, code=out["code"])

    if isinstance(peer, dict) and peer:
        out["peer_anchor"] = peer_ps_anchor(
            peer_mcap=_num(peer.get("market_cap") if peer.get("market_cap") is not None
                           else peer.get("mcap")),
            peer_revenue=_num(peer.get("revenue")),
            peer_code=str(peer.get("code") or peer.get("peer_code") or ""),
            target_revenue=revenue,
            target_total_shares=sh,
            target_price=px,
            currency=currency,
            target_code=out["code"])
    return out


# ---------------------------------------------------------------------------
# 数据库读写（外部传入 conn/cursor，本模块不引入任何数据库驱动）
# ---------------------------------------------------------------------------

_FACT_SQL = (
    "INSERT INTO sa_company_fundamentals "
    "(code, period, revenue, currency, source, as_of, note) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (code, period, source) DO UPDATE SET "
    "revenue = EXCLUDED.revenue, currency = EXCLUDED.currency, "
    "as_of = EXCLUDED.as_of, note = EXCLUDED.note"
)


def load_facts(cur, code: str) -> list:
    """从 sa_company_fundamentals 读某代码的收入事实（最新在前）。"""
    cur.execute(
        "SELECT code, period, revenue, currency, source, as_of, note "
        "FROM sa_company_fundamentals WHERE code = %s "
        "ORDER BY as_of DESC, period DESC", (code,))
    desc = getattr(cur, "description", None) or []
    cols = [d[0] for d in desc] or ["code", "period", "revenue", "currency",
                                   "source", "as_of", "note"]
    rows = []
    for row in cur.fetchall() or []:
        if isinstance(row, dict):
            rows.append(dict(row))
        else:
            rows.append(dict(zip(cols, row)))
    return rows


def save_facts(cur, rows: list) -> int:
    """写入（upsert）收入事实，返回写入行数。

    row = {"code","period","revenue","currency","source","as_of","note"}
    code 缺失的行直接跳过（主键要求 code 非空）。
    """
    data = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        code = str(r.get("code") or "").strip()
        if not code:
            continue
        period = str(r.get("period") or "").strip()
        source = str(r.get("source") or "").strip() or "manual"
        currency = str(r.get("currency") or "").strip()
        note = str(r.get("note") or "")
        revenue = _num(r.get("revenue"))
        as_of = r.get("as_of") or datetime.now()
        if isinstance(as_of, str):
            as_of = _parse_date(as_of) or datetime.now()
        data.append((code, period, revenue, currency, source, as_of, note))
    if not data:
        return 0
    cur.executemany(_FACT_SQL, data)
    return len(data)


# ---------------------------------------------------------------------------
# 采集层（可选，联网）—— 默认实现走东财 datacenter；可注入 fetcher
# ---------------------------------------------------------------------------

def _em_f10_rows(code: str, timeout: int = 12) -> list:
    """东财 datacenter 原始行（需要联网）。失败抛异常，调用方自己降级。"""
    from urllib.request import Request, urlopen
    url = _HK_F10_URL.format(code=_hk_code(code))
    req = Request(url, headers={"Referer": _EM_REFERER, "User-Agent": _EM_UA})
    with urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    result = payload.get("result") or {}
    data = result.get("data") or []
    return [r for r in data if isinstance(r, dict)]


def fetch_f10_periods(code: str, *, fetcher=None, timeout: int = 12) -> list:
    """取某只港股的 F10 主指标行并归一化成 periods。

    fetcher: 可注入的取数函数（fetcher(code) -> list[dict]，返回东财原始行）。
             注入时**完全不联网** —— 测试走这条路。
    默认实现走东财 datacenter（需要联网 + Referer）。
    """
    if fetcher is None:
        fetcher = lambda c: _em_f10_rows(c, timeout=timeout)   # noqa: E731
    rows = fetcher(_hk_code(code))
    return parse_f10_periods(rows)


def _main() -> int:
    print("company_valuation：纯计算层（收入/PS 口径），无 CLI。")
    print("公开 API：parse_f10_periods / ttm_revenue / annualized_revenue / "
          "current_ps / implied_ps / ps_anchor / peer_ps_anchor / build_report / "
          "load_facts / save_facts")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
