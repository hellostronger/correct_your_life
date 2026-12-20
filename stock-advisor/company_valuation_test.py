# -*- coding: utf-8 -*-
"""公司估值锚定（company_valuation.py）离线测试：全 stub，不联网、不连库、不 import app。

钉住的口径（需求池 id=13：缺大模型公司收入/PS 口径 → 给不出「合理市值」）
--------------------------------------------------------------------
  1. TTM 公式必须与 data_service/dividend.py::_fetch_hk_main 一致：
     TTM = 最新累计 − 上年同期累计 + 上一完整财年年报；年报即 TTM。
  2. **数据不全不许硬凑** —— 缺上年同期/缺上年年报 ⇒ ok=False 并点名缺什么，
     绝不能拿「半年×2」假装是 TTM。
  3. 年化是另一回事：annualized 的 note 必须写明「不是 TTM」。
  4. PS 锚定要正算反算自洽（收入×PS→市值→股价 ↔ 市值÷收入→PS）。
  5. 没有收入口径时必须说清楚「只能做市值比例→股价换算，给不出应该值多少亿」。

跑法：cd stock-advisor && python company_valuation_test.py
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import company_valuation as cv        # noqa: E402

N = 0
FAILS = []


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


def near(a, b, rel=1e-9, eps=1e-6):
    """相对容差比较（金额动辄上亿，绝对容差没意义）。"""
    try:
        a = float(a)
        b = float(b)
    except (TypeError, ValueError):
        return False
    if a == b:
        return True
    return abs(a - b) <= max(abs(b) * rel, eps)


# ---------------------------------------------------------------------------
# 夹具：日期全部相对今天浮动（写死日期的测试会 rotting —— AGENTS.md 明确写过）
# 数值是历史事实（真实 F10 数据），所以可以当常量用
# ---------------------------------------------------------------------------

def _anchor_interim_year():
    """最近一个**已经过完**的 6 月所在年 —— 所有中报/年报日期都由它推出来。"""
    t = datetime.now()
    return t.year if t.month >= 7 else t.year - 1


def _anchor_q3_year():
    """最近一个已经过完的 9 月所在年。"""
    t = datetime.now()
    return t.year if t.month >= 10 else t.year - 1


def _d(year, month, day):
    return "%04d-%02d-%02d" % (year, month, day)


def _row(year, month, day, rev, rev_sq, yoy=None, issued=None, hk=None,
         currency="HKD"):
    kind = {12: "年报", 9: "三季报", 6: "中报", 3: "一季报"}.get(month, "报告期")
    row = {
        "REPORT_DATE": _d(year, month, day),
        "REPORT_TYPE": "%d年%s" % (year, kind),
        "OPERATE_INCOME": rev,
        "OPERATE_INCOME_SQ": rev_sq,
        "CURRENCY": currency,
    }
    if yoy is not None:
        row["OPERATE_INCOME_YOY"] = yoy
    if issued is not None:
        row["ISSUED_COMMON_SHARES"] = issued
    if hk is not None:
        row["HK_COMMON_SHARES"] = hk
    return row


def fx_zhipu():
    """智谱 02513：TTM = 953892000 − 190877000 + 724334000 = 1,487,349,000。"""
    y = _anchor_interim_year()
    return [
        _row(y, 6, 30, 953892000, 190877000, 399.7417184889, 487588090, 263059605),
        _row(y - 1, 12, 31, 724334000, 312414000, 131.8506853086, 487588090, 263059605),
        _row(y - 1, 6, 30, 190877000, 44909000, 325.0306174709, 487588090, 263059605),
        _row(y - 2, 12, 31, 312414000, 124538000, 150.8583725449, 487588090, 263059605),
    ]


def fx_minimax():
    """MiniMax 00100：TTM = 793967045.7 − 217829039.4 + 555542294.4 = 1,131,680,300.7。"""
    y = _anchor_interim_year()
    return [
        _row(y, 6, 30, 793967045.7, 217829039.4, 283.098360117, 352480183, 271377649),
        _row(y - 1, 12, 31, 555542294.4, 219411533.2, 158.9457130688, 352480183, 271377649),
        _row(y - 1, 9, 30, 379696603.5, 136321959.6, 174.6838696412),
        _row(y - 1, 6, 30, 217829039.4, None, None, 352480183, 271377649),
        _row(y - 2, 12, 31, 219411533.2, 24506142, None, 352480183, 271377649),
    ]


def fx_tencent():
    """腾讯 00700（9M 累计）：TTM = 608579 − 557395 + 751766 = 802,950（百万）。"""
    y = _anchor_q3_year()
    return [
        _row(y, 9, 30, 608579000000, 557395000000, 9.1827160272, 9090558139, 9090558139),
        _row(y, 6, 30, 401243000000, 364526000000, None, 9090558139, 9090558139),
        _row(y, 3, 31, 196458000000, 180022000000, None, 9090558139, 9090558139),
        _row(y - 1, 12, 31, 751766000000, 660257000000, None, 9090558139, 9090558139),
        _row(y - 1, 9, 30, 557395000000, 487811000000, None, 9090558139, 9090558139),
    ]


# ---------------------------------------------------------------------------
# ① ② ③ TTM 公式
# ---------------------------------------------------------------------------

def test_ttm_formula():
    ps = cv.parse_f10_periods(fx_zhipu())
    r = cv.ttm_revenue(ps)
    ck(r.get("ok") is True, "智谱 TTM 算得出来")
    ck(near(r.get("value"), 1487349000.0), "智谱 TTM = 1,487,349,000（%s）" % r.get("value"))
    ck(r.get("currency") == "HKD", "币种透传 HKD")
    ck("TTM" in (r.get("method") or ""), "method 写明 TTM 公式")

    ps2 = cv.parse_f10_periods(fx_minimax())
    r2 = cv.ttm_revenue(ps2)
    ck(r2.get("ok") is True, "MiniMax TTM 算得出来")
    ck(near(r2.get("value"), 1131680300.7), "MiniMax TTM = 1,131,680,300.7（%s）" % r2.get("value"))

    ps3 = cv.parse_f10_periods(fx_tencent())
    r3 = cv.ttm_revenue(ps3)
    ck(r3.get("ok") is True, "腾讯 9M 累计 TTM 算得出来")
    ck(near(r3.get("value"), 802950000000.0),
       "腾讯 TTM = 802,950,000,000（%s）" % r3.get("value"))

    # 年报即 TTM
    y = _anchor_interim_year()
    annual_only = [_row(y, 12, 31, 724334000, 312414000)]
    r4 = cv.ttm_revenue(cv.parse_f10_periods(annual_only))
    ck(r4.get("ok") is True and near(r4.get("value"), 724334000.0),
       "最新行是年报时 TTM = 该年报值")

    # used 要能看出用了哪两期
    used = r.get("used") or []
    ck(len(used) >= 2 and all("report_date" in u for u in used),
       "used 列出参与计算的报告期（可追溯）")


# ---------------------------------------------------------------------------
# ④ 数据不全：ok=False + 点名缺什么，绝不拿半年×2 凑
# ---------------------------------------------------------------------------

def test_incomplete_data():
    rows = fx_zhipu()
    latest = dict(rows[0])
    latest.pop("OPERATE_INCOME_SQ", None)
    no_sq = cv.ttm_revenue(cv.parse_f10_periods([latest] + rows[1:]))
    ck(no_sq.get("ok") is False, "缺上年同期累计 → ok=False")
    ck("上年同期" in (no_sq.get("note") or ""),
       "缺上年同期时 note 点名「上年同期」（%s）" % (no_sq.get("note") or "")[:40])
    ck(no_sq.get("value") is None, "缺上年同期时 value 为 None（不编数）")

    no_annual = [r for r in rows if not r["REPORT_DATE"].endswith("12-31")]
    no_yr = cv.ttm_revenue(cv.parse_f10_periods(no_annual))
    ck(no_yr.get("ok") is False, "缺上年年报 → ok=False")
    ck("年报" in (no_yr.get("note") or ""),
       "缺上年年报时 note 点名「年报」（%s）" % (no_yr.get("note") or "")[:40])
    ck(no_yr.get("value") is None, "缺上年年报时 value 为 None")

    # 关键：不许拿半年×2 假装是 TTM
    half_year = 953892000.0
    ck(not near(no_sq.get("value"), half_year * 2),
       "数据不全时没有退化成「半年×2」（%s）" % no_sq.get("value"))
    ck(not near(no_yr.get("value"), half_year * 2),
       "缺年报时没有退化成「半年×2」（%s）" % no_yr.get("value"))

    # 空输入
    empty = cv.ttm_revenue([])
    ck(empty.get("ok") is False and empty.get("value") is None, "空报告期 → ok=False")


# ---------------------------------------------------------------------------
# ⑤ 年化是粗口径，note 写明「不是 TTM」
# ---------------------------------------------------------------------------

def test_annualized():
    ps = cv.parse_f10_periods(fx_zhipu())
    a = cv.annualized_revenue(ps)
    ck(a.get("ok") is True, "年化算得出来")
    ck(near(a.get("value"), 953892000.0 * 2), "中报年化 = ×2（%s）" % a.get("value"))
    ck("不是 TTM" in (a.get("note") or ""),
       "年化 note 写明「不是 TTM」（%s）" % (a.get("note") or "")[:40])
    ck("粗口径" in (a.get("note") or ""), "年化 note 写明是粗口径")
    t = cv.ttm_revenue(ps)
    ck(not near(a.get("value"), t.get("value")),
       "年化值与 TTM 不同（年化只是粗口径）")

    q1 = cv.annualized_revenue(cv.parse_f10_periods(
        [_row(_anchor_interim_year(), 3, 31, 196458000000, 180022000000)]))
    ck(near(q1.get("value"), 196458000000.0 * 4), "一季报年化 = ×4（%s）" % q1.get("value"))
    q3 = cv.annualized_revenue(cv.parse_f10_periods(
        [_row(_anchor_q3_year(), 9, 30, 608579000000, 557395000000)]))
    ck(near(q3.get("value"), 608579000000.0 / 3 * 4), "三季报年化 = ÷3×4（%s）" % q3.get("value"))


# ---------------------------------------------------------------------------
# ⑥ current_ps
# ---------------------------------------------------------------------------

def test_current_ps():
    mcap = 487588090 * 510.0          # 总股本 × 510.0 HKD
    ps = cv.current_ps(market_cap=mcap, revenue=1487349000.0)
    ck(ps is not None and abs(ps - 167.17) / 167.17 <= 0.005,
       "智谱 PS(TTM) ≈ 167.17（实测 %s）" % ps)
    ck(cv.implied_ps(market_cap=mcap, revenue=1487349000.0) == ps,
       "implied_ps 与 current_ps 同值")
    ck(cv.current_ps(market_cap=mcap, revenue=0) is None, "收入为 0 → None（不炸）")
    ck(cv.current_ps(market_cap=None, revenue=1.0) is None, "市值为 None → None")
    ck(cv.current_ps(market_cap=mcap, revenue=None) is None, "收入为 None → None")


# ---------------------------------------------------------------------------
# ⑦ ps_anchor：正算反算自洽
# ---------------------------------------------------------------------------

def test_ps_anchor():
    rev = 1487349000.0
    shares = 487588090.0
    px = 510.0
    r = cv.ps_anchor(revenue=rev, ps_low=100.0, ps_high=150.0,
                     total_shares=shares, price=px, currency="HKD", code="02513")
    ck(r.get("ok") is True, "PS 锚定成功")
    ck(near(r.get("mcap_low"), rev * 100.0), "合理市值下沿 = 收入 × ps_low")
    ck(near(r.get("mcap_high"), rev * 150.0), "合理市值上沿 = 收入 × ps_high")
    ck(near(r.get("price_low"), r["mcap_low"] / shares), "股价下沿 = 市值下沿 ÷ 总股本")
    ck(near(r.get("price_high"), r["mcap_high"] / shares), "股价上沿 = 市值上沿 ÷ 总股本")
    ck(r["price_low"] < r["price_high"], "股价区间有序")
    ck(near(r.get("current_mcap"), px * shares), "当前市值 = 现价 × 总股本")
    ck(near(r.get("current_ps"), px * shares / rev), "当前 PS = 总市值 ÷ 收入")
    ck(r.get("upside_low_pct") is not None and r["upside_low_pct"] < 0
       and r.get("upside_high_pct") is not None,
       "PS 区间低于现价 → upside 为负")
    ck(bool(r.get("notes")) and bool(r.get("caveats")), "PS 锚定带口径说明与风险提示")

    # 反算自洽：由股价反推市值与 PS，和正算一致
    back_mcap = r["price_low"] * shares
    ck(near(cv.current_ps(market_cap=back_mcap, revenue=rev), 100.0),
       "反算：股价下沿对应 PS 恰为 100 倍")
    back_mcap2 = r["price_high"] * shares
    ck(near(cv.current_ps(market_cap=back_mcap2, revenue=rev), 150.0),
       "反算：股价上沿对应 PS 恰为 150 倍")

    # 边界：不炸
    bad = cv.ps_anchor(revenue=None, ps_low=10, ps_high=20, total_shares=shares)
    ck(bad.get("ok") is False and bad.get("error"), "收入缺失 → ok=False + error")
    bad2 = cv.ps_anchor(revenue=rev, ps_low=10, ps_high=20, total_shares=0)
    ck(bad2.get("ok") is False and bad2.get("error"), "总股本为 0 → ok=False + error")
    ck(bad2.get("mcap_low") is not None and bad2.get("price_low") is None,
       "总股本缺失时仍给合理市值区间，但不给股价")
    bad3 = cv.ps_anchor(revenue=rev, ps_low=0, ps_high=20, total_shares=shares)
    ck(bad3.get("ok") is False, "PS 区间不合法 → ok=False")


# ---------------------------------------------------------------------------
# ⑧ peer_ps_anchor：拿对标的 PS 锚定目标公司
# ---------------------------------------------------------------------------

def test_peer_ps_anchor():
    peer_mcap = 2_000_000_000_000.0        # 假想对标（Anthropic 2 万亿美元口径）
    peer_rev = 20_000_000_000.0
    rev = 1487349000.0
    shares = 487588090.0
    px = 510.0
    r = cv.peer_ps_anchor(peer_mcap=peer_mcap, peer_revenue=peer_rev,
                           peer_code="usPEER", target_revenue=rev,
                           target_total_shares=shares, target_price=px,
                           currency="HKD", target_code="02513")
    ck(r.get("ok") is True, "对标锚定成功")
    ck(near(r.get("peer_ps"), 100.0), "对标 PS = 对标市值 ÷ 对标收入 = 100（%s）" % r.get("peer_ps"))
    ck(near(r.get("target_mcap"), rev * 100.0), "目标合理市值 = 目标收入 × 对标 PS")
    ck(near(r.get("target_price"), rev * 100.0 / shares), "目标股价 = 合理市值 ÷ 总股本")
    ck(r.get("upside_pct") is not None and r["upside_pct"] < 0,
       "锚定价低于现价 → upside 为负（%s）" % r.get("upside_pct"))
    ck(bool(r.get("caveats")), "对标锚定带风险提示")

    no_target = cv.peer_ps_anchor(peer_mcap=peer_mcap, peer_revenue=peer_rev,
                                   peer_code="usPEER")
    ck(no_target.get("ok") is False and no_target.get("error"),
       "目标缺收入 → ok=False + error")
    no_peer = cv.peer_ps_anchor(peer_mcap=None, peer_revenue=peer_rev)
    ck(no_peer.get("ok") is False and no_peer.get("error"), "对标缺市值 → ok=False + error")


# ---------------------------------------------------------------------------
# ⑨ build_report：没有收入口径时要说清楚，但仍给市值→股价换算
# ---------------------------------------------------------------------------

def test_build_report_no_revenue():
    shares = 487588090.0
    px = 510.0
    mcap = shares * px
    r = cv.build_report(code="02513", name="智谱",
                        periods=[], table_facts=[], valuation_row=None,
                        quote={"price": px, "total_shares": shares,
                               "market_cap": mcap, "currency": "HKD"},
                        total_shares=shares, price=px, market_cap=mcap)
    ck(r.get("ok") is False, "没有收入口径 → ok=False")
    ck("没有收入口径" in (r.get("error") or ""),
       "error 写明「没有收入口径」（%s）" % (r.get("error") or "")[:40])
    ck("给不出" in (r.get("error") or ""), "error 说明给不出「应该值多少亿」")
    ck(r.get("revenue") is None and not r.get("revenue_source"),
       "没有收入口径时 revenue 为空且不标来源")
    ck(r.get("price_from_mcap") is not None and near(r["price_from_mcap"], px),
       "仍返回按目标市值反推的股价（总股本口径）")
    ck(bool(r.get("caveats")), "缺收入口径时带 caveat 说明")


def test_build_report_with_revenue():
    shares = 487588090.0
    px = 510.0
    r = cv.build_report(code="02513", name="智谱", periods=fx_zhipu(),
                        quote={"price": px}, total_shares=shares, price=px,
                        ps_low=100.0, ps_high=150.0,
                        peer={"code": "usPEER", "market_cap": 2_000_000_000_000.0,
                              "revenue": 20_000_000_000.0})
    ck(r.get("ok") is True, "有 F10 收入口径 → ok=True")
    ck(r.get("revenue_source") == "periods", "revenue_source 标出用的是 F10 报告期")
    ck(near(r.get("revenue"), 1487349000.0), "revenue = TTM 1,487,349,000")
    ck(r.get("revenue_note"), "revenue_note 有口径说明")
    ck(near(r.get("market_cap"), shares * px), "市值 = 总股本 × 现价")
    ck(near(r.get("current_ps"), shares * px / 1487349000.0), "当前 PS 正确")
    ck(isinstance(r.get("ps_anchor"), dict) and r["ps_anchor"].get("ok") is True,
       "PS 区间锚定挂上了")
    ck(isinstance(r.get("peer_anchor"), dict) and r["peer_anchor"].get("ok") is True,
       "对标锚定挂上了")
    ck(bool(r.get("notes")), "报告带口径 notes")

    # 优先级：table_facts > periods
    r2 = cv.build_report(code="02513", periods=fx_zhipu(),
                         table_facts=[{"code": "02513", "period": "TTM",
                                       "revenue": 1_600_000_000.0,
                                       "currency": "HKD", "source": "manual",
                                       "as_of": "2026-12-01", "note": "人工口径"}])
    ck(r2.get("revenue_source") == "table_facts", "table_facts 优先于 F10 报告期")
    ck(near(r2.get("revenue"), 1_600_000_000.0), "用的是人工口径的收入")

    # 兜底：A股 ps_ttm 反推
    r3 = cv.build_report(code="600000", valuation_row={"ps_ttm": 12.0,
                                                        "market_cap": 1_200_000_000.0},
                         quote={"price": 10.0, "total_shares": 120000000.0})
    ck(r3.get("revenue_source") == "valuation_row", "无 F10 时用 valuation_row 反推")
    ck(near(r3.get("revenue"), 100000000.0), "反推收入 = 市值 ÷ PS_TTM")

    # 脏输入不炸
    r4 = cv.build_report(code="x", periods="not-a-list", quote=None)
    ck(isinstance(r4, dict) and r4.get("ok") is False, "脏输入不炸（返回结构化结果）")


# ---------------------------------------------------------------------------
# ⑩ 脏数据
# ---------------------------------------------------------------------------

def test_dirty_data():
    rows = [
        None,
        "not-a-dict",
        {},
        {"REPORT_DATE": None, "OPERATE_INCOME": 1},
        {"REPORT_DATE": "not-a-date", "OPERATE_INCOME": 1},
        {"REPORT_DATE": _d(_anchor_interim_year(), 6, 30),
         "OPERATE_INCOME": "953892000", "OPERATE_INCOME_SQ": "190877000",
         "OPERATE_INCOME_YOY": "399.74", "ISSUED_COMMON_SHARES": "487588090",
         "CURRENCY": None},
        {"REPORT_DATE": _d(_anchor_interim_year() - 1, 12, 31),
         "OPERATE_INCOME": None, "OPERATE_INCOME_SQ": None},
    ]
    ps = cv.parse_f10_periods(rows)
    ck(len(ps) == 2, "脏行被跳过，只留 2 期（%d）" % len(ps))
    ck(near(ps[0].get("revenue"), 953892000.0), "字符串数字被转成 float")
    ck(ps[0].get("issued_shares") is not None, "字符串股本被转成 float")
    ck(ps[0].get("currency") == "", "缺失币种给空串而不是崩")
    r = cv.ttm_revenue(ps)
    ck(r.get("ok") is False and r.get("value") is None,
       "年报行缺营业收入 → ok=False，不编数")
    ck(cv.parse_f10_periods([]) == [], "空行返回空列表")
    ck(cv.ttm_revenue(None).get("ok") is False, "None 报告期 → ok=False")
    ck(cv.annualized_revenue(None).get("ok") is False, "None 报告期年化 → ok=False")


# ---------------------------------------------------------------------------
# ⑪ parse_f10_periods：认年报 / 中报，TTM 用对基准
# ---------------------------------------------------------------------------

def test_parse_periods():
    ps = cv.parse_f10_periods(fx_zhipu())
    ck(len(ps) == 4, "4 个报告期（%d）" % len(ps))
    ck(ps[0]["report_date"] > ps[1]["report_date"], "报告期按新的在前")
    dec = [p for p in ps if p["report_date"].endswith("12-31")]
    jun = [p for p in ps if p["report_date"].endswith("06-30")]
    ck(len(dec) == 2 and len(jun) == 2, "年报行 2 条、中报行 2 条")
    ck(all("年报" in p["report_type"] for p in dec), "年报行 report_type 认出来了")
    ck(all("中报" in p["report_type"] for p in jun), "中报行 report_type 认出来了")
    ck(all(p["is_annual"] for p in dec) and not any(p["is_annual"] for p in jun),
       "is_annual 标记正确")
    ck(near(dec[0]["revenue"], 724334000.0), "年报累计营收取对")
    ck(near(dec[0]["hk_shares"], 263059605.0), "流通股本(HK_COMMON_SHARES)取对")
    ck(near(dec[0]["issued_shares"], 487588090.0), "总股本(ISSUED_COMMON_SHARES)取对")
    # TTM 用的基准是「上一完整财年年报」，不是最新年报
    r = cv.ttm_revenue(ps)
    used_dates = [u.get("report_date") for u in (r.get("used") or [])]
    y = _anchor_interim_year()
    ck(_d(y - 1, 12, 31) in used_dates,
       "TTM 基准用的是上一财年年报 %s（%s）" % (_d(y - 1, 12, 31), used_dates))
    ck(_d(y, 6, 30) in used_dates, "TTM 用了最新中期报告期")
    ck(near(r.get("value"), 953892000.0 - 190877000.0 + 724334000.0),
       "TTM = 最新累计 − 上年同期 + 上一财年年报")


# ---------------------------------------------------------------------------
# 采集层：注入 fetcher 时不联网；模块不得依赖 app / 数据库驱动
# ---------------------------------------------------------------------------

def test_fetcher_injection():
    calls = []

    def fake_fetcher(code):
        calls.append(code)
        return fx_zhipu()

    ps = cv.fetch_f10_periods("02513.HK", fetcher=fake_fetcher)
    ck(len(ps) == 4, "注入 fetcher 拿到 4 期（%d）" % len(ps))
    ck(calls == ["02513"], "港股代码归一化成 5 位（%s）" % calls)
    ck(near(cv.ttm_revenue(ps).get("value"), 1487349000.0),
       "注入 fetcher 的数据同样能算 TTM")


def test_source_contract():
    """模块不得依赖 app / 数据库驱动（纯计算层）。"""
    src = (Path(__file__).resolve().parent / "company_valuation.py").read_text(
        encoding="utf-8")
    for bad in ("import app", "from app", "psycopg2", "sqlalchemy"):
        ck(bad not in src, "不出现 %s（纯计算层）" % bad)


def main():
    print("== company_valuation 离线测试 ==")
    for fn in (test_ttm_formula, test_incomplete_data, test_annualized,
               test_current_ps, test_ps_anchor, test_peer_ps_anchor,
               test_build_report_no_revenue, test_build_report_with_revenue,
               test_dirty_data, test_parse_periods, test_fetcher_injection,
               test_source_contract):
        print("-- %s" % fn.__name__)
        fn()
    print("")
    print("%d 项断言，失败 %d" % (N, len(FAILS)))
    if FAILS:
        print("FAILED %d/%d" % (len(FAILS), N))
        for f in FAILS:
            print("  - %s" % f)
        return 1
    print("ALL PASS %d" % N)
    return 0


if __name__ == "__main__":
    sys.exit(main())
