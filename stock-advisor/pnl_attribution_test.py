"""月度逐股盈亏归因 pnl_attribution.py 离线测试：全 stub，不联网、不碰库、不 import app。

覆盖：月份边界（含跨年/闰月）、期间盈亏恒等式、买入/卖出/清仓/日内往返、
港股折算、缺价不猜价并从合计剔除、对账差额、排序与 Top3、分享占比，
以及 app.py / static/index.html 的源码级接线断言。
跑法：cd stock-advisor && python pnl_attribution_test.py
"""
import re
import sys
from pathlib import Path

import pnl_attribution as pa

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


TODAY = "2026-11-24"
FX = 0.85


def _deps(trades, klines, names=None, fx=FX, today=TODAY):
    def kline(code):
        return klines.get(code, [])

    return {
        "today": lambda: today,
        "fx": lambda: fx,
        "query_trades": lambda end: trades,
        "kline": kline,
        "names": lambda codes: {c: (names or {}).get(c, c) for c in codes},
    }


def _trade(id_, d, code, side, shares, price):
    return {"id": id_, "trade_date": d + " 09:30:00", "code": code,
            "side": side, "shares": shares, "price": price}


def _kl(rows):
    return [f"{d},{p}" for d, p in rows]


def _row(out, code):
    for r in out["rows"]:
        if r["code"] == code:
            return r
    return None


# ---------------- 月份边界 ----------------

def test_bounds():
    ck(pa.prev_month_end("2026-09") == "2026-08-31", "上月末 9 月 -> 8/31")
    ck(pa.prev_month_end("2026-03") == "2026-02-28", "平年 2 月末 28")
    ck(pa.prev_month_end("2028-03") == "2028-02-29", "闰年 2 月末 29")
    ck(pa.prev_month_end("2026-01") == "2025-12-31", "跨年 1 月 -> 去年 12/31")
    ck(pa.month_bounds("2026-09", TODAY) == ("2026-08-31", "2026-09-30", "2026-09-01"),
       "历史月期末取月末")
    ck(pa.month_bounds("2026-11", TODAY)[1] == "2026-11-24", "当月期末取今天")
    ck(pa.month_bounds("2026-02", "2026-03-05") == ("2026-01-31", "2026-02-28", "2026-02-01"),
       "2 月收官取月末")


# ---------------- 逐股归因 ----------------

def test_hold_only():
    trades = [_trade(1, "2026-08-10", "600000", "buy", 100, 10.0)]
    kl = {"600000": _kl([("2026-08-31", 10.0), ("2026-09-30", 8.0)])}
    out = pa.build(_deps(trades, kl), "2026-09")
    r = _row(out, "600000")
    ck(out["ok"] is True, "ok")
    ck(r["q0"] == 100 and r["q1"] == 100, "期初=期末 100 股")
    ck(r["pnl_cny"] == -200.0, "纯持仓跌 20% -> -200")
    ck(r["price_effect_cny"] == -200.0 and r["trade_effect_cny"] == 0.0,
       "价格效应 -200 / 交易效应 0")
    ck(r["chg_pct"] == -20.0, "涨跌幅 -20%")
    ck(out["summary"]["total_cny"] == -200.0, "合计 -200")
    ck(out["summary"]["loss_count"] == 1 and out["summary"]["gain_count"] == 0,
       "亏损 1 只")


def test_buy_in_month():
    trades = [_trade(1, "2026-09-24", "600000", "buy", 100, 9.0)]
    kl = {"600000": _kl([("2026-08-31", 10.0), ("2026-09-30", 8.0)])}
    out = pa.build(_deps(trades, kl), "2026-09")
    r = _row(out, "600000")
    ck(r["q0"] == 0 and r["q1"] == 100, "本月买入：0 -> 100")
    ck(r["mv0_cny"] == 0.0 and r["mv1_cny"] == 800.0, "期初市值 0 / 期末 800")
    ck(r["net_flow_cny"] == -900.0, "净现金流 -900（买入为负）")
    ck(r["pnl_cny"] == -100.0, "买 9 跌到 8 -> -100")
    ck(r["price_effect_cny"] == 0.0 and r["trade_effect_cny"] == -100.0,
       "价格效应 0 / 交易效应 -100（买点高于期末价）")


def test_partial_sell():
    trades = [_trade(1, "2026-08-10", "600000", "buy", 200, 10.0),
              _trade(2, "2026-09-10", "600000", "sell", 100, 15.0)]
    kl = {"600000": _kl([("2026-08-31", 10.0), ("2026-09-30", 12.0)])}
    out = pa.build(_deps(trades, kl), "2026-09")
    r = _row(out, "600000")
    ck(r["q0"] == 200 and r["q1"] == 100, "卖 100 后 200 -> 100")
    ck(r["net_flow_cny"] == 1500.0, "卖出 +1500")
    ck(r["pnl_cny"] == 700.0, "2000 -> 1200 + 1500 = +700")
    ck(r["price_effect_cny"] == 400.0, "期初 200 股涨 2 元 = +400")
    ck(r["trade_effect_cny"] == 300.0, "卖出 100 股卖价 15 高于期末 12 = +300")
    ck(r["pnl_cny"] == round(r["price_effect_cny"] + r["trade_effect_cny"], 2),
       "价格效应 + 交易效应 = 个股盈亏")


def test_fully_sold():
    trades = [_trade(1, "2026-08-10", "001309", "buy", 200, 10.0),
              _trade(2, "2026-09-10", "001309", "sell", 200, 15.0)]
    kl = {"001309": _kl([("2026-08-31", 10.0), ("2026-09-30", 12.0)])}
    out = pa.build(_deps(trades, kl), "2026-09")
    r = _row(out, "001309")
    ck(r["q1"] == 0 and r["mv1_cny"] == 0.0, "清仓：期末 0 股 / 市值 0")
    ck(r["pnl_cny"] == 1000.0, "清仓盈亏 = 3000 - 2000")
    ck(r["trade_effect_cny"] == 600.0, "交易效应 = 200 股卖价高于期末 3 元")
    ck(r["price_effect_cny"] == 400.0, "价格效应按期末价对照 = 400")


def test_day_trade_no_kline():
    trades = [_trade(1, "2026-09-05", "000001", "buy", 100, 10.0),
              _trade(2, "2026-09-06", "000001", "sell", 100, 11.0)]
    out = pa.build(_deps(trades, {}), "2026-09")
    r = _row(out, "000001")
    ck(r["pnl_cny"] == 100.0, "日内往返无K线也能算出 +100（纯现金流）")
    ck(r["price_effect_cny"] is None and r["trade_effect_cny"] is None,
       "无价时不编价格效应")
    ck(out["summary"]["total_cny"] == 100.0, "合计含日内往返")


def test_hk_fx():
    trades = [_trade(1, "2026-08-10", "02513", "buy", 100, 10.0)]
    kl = {"02513": _kl([("2026-08-31", 10.0), ("2026-09-30", 12.0)])}
    out = pa.build(_deps(trades, kl), "2026-09")
    r = _row(out, "02513")
    ck(r["currency"] == "HKD", "5 位数字判港股")
    ck(r["mv0_cny"] == 850.0 and r["mv1_cny"] == 1020.0, "港股按 fx 0.85 折 CNY")
    ck(r["pnl_cny"] == 170.0, "港股盈亏 170 元人民币")
    ck(out["fx"] == 0.85 and "冻结" in out["fx_note"], "历史月标注冻结汇率")
    out2 = pa.build(_deps(trades, kl, fx=0.0), "2026-09")
    ck(out2["ok"] is False and "汇率" in out2["error"], "fx 取不到直接报错不拿 1.0 冒充")


def test_missing_price():
    trades = [_trade(1, "2026-08-10", "600000", "buy", 100, 10.0)]
    out = pa.build(_deps(trades, {}), "2026-09", reference_total=-12.34)
    r = _row(out, "600000")
    ck(r["pnl_cny"] is None, "完全取不到日K：pnl 置 None 不猜")
    ck(r["missing"] == ["期初价", "期末价"], "missing 点名期初/期末价")
    ck(out["summary"]["missing_count"] == 1, "summary 透出缺价数")
    ck(out["summary"]["reconciled"] is False, "对不上账时 reconciled=False")
    ck(any("缺价未计入" in n for n in out["notes"]), "notes 明示缺价")
    ck(out["summary"]["total_cny"] == 0.0, "缺价票不进合计")

    # 只有 8/31 一根：9 月末按「<= 该日最后一根」回看（与 daily_assets 同口径），
    # 不是缺价 —— 停牌/长假期间沿用最后收盘价，这是系统既有语义。
    kl = {"600000": _kl([("2026-08-31", 10.0)])}
    out2 = pa.build(_deps(trades, kl), "2026-09")
    ck(_row(out2, "600000")["pnl_cny"] == 0.0 and out2["summary"]["missing_count"] == 0,
       "停牌回看最后收盘：pnl 0、不算缺价")


def test_reconcile_and_share():
    trades = [_trade(1, "2026-08-10", "A0001", "buy", 100, 10.0),
              _trade(2, "2026-08-10", "A0002", "buy", 100, 20.0),
              _trade(3, "2026-08-10", "A0003", "buy", 100, 5.0)]
    kl = {
        "A0001": _kl([("2026-08-31", 10.0), ("2026-09-30", 6.0)]),   # -400
        "A0002": _kl([("2026-08-31", 20.0), ("2026-09-30", 19.0)]),  # -100
        "A0003": _kl([("2026-08-31", 5.0), ("2026-09-30", 8.0)]),    # +300
    }
    names = {"A0001": "甲", "A0002": "乙", "A0003": "丙"}
    out = pa.build(_deps(trades, kl, names), "2026-09", reference_total=-200.0)
    s = out["summary"]
    ck(s["total_cny"] == -200.0, "合计 -400-100+300 = -200")
    ck(s["diff_cny"] == 0.0 and s["reconciled"] is True, "与盈亏日历 -200 对齐")
    ck(s["loss_total_cny"] == -500.0 and s["gain_total_cny"] == 300.0,
       "亏损股合计 -500 / 盈利股 +300")
    ck([x["code"] for x in s["top_losers"]] == ["A0001", "A0002"],
       "Top 亏损按金额排序")
    ck([x["code"] for x in s["top_gainers"]] == ["A0003"], "Top 盈利")
    ck(_row(out, "A0001")["share_of_loss_pct"] == 200.0,
       "A0001 亏 400 / 当月净亏 200 = 200%（超过整月亏损）")
    ck(_row(out, "A0003")["share_of_loss_pct"] is None, "盈利票不显示占亏损")
    ck(out["rows"][0]["code"] == "A0001" and out["rows"][-1]["code"] == "A0003",
       "行按盈亏升序（最亏在前）")
    ck(_row(out, "A0001")["name"] == "甲", "名称回填")
    ck(_row(out, "A0001")["p0_date"] == "2026-08-31", "期初价日期回显")

    # 参考合计差 5 元 -> reconciled False + notes
    out2 = pa.build(_deps(trades, kl, names), "2026-09", reference_total=-195.0)
    ck(out2["summary"]["diff_cny"] == -5.0 and out2["summary"]["reconciled"] is False,
       "差 5 元判未对齐")
    ck(any("逐股合计与盈亏日历差" in n for n in out2["notes"]), "差额写进 notes")


def test_future_and_bad_month():
    out = pa.build(_deps([], {}), "2026-12")
    ck(out["ok"] is False and "未来" in out["error"], "未来月份拒绝")
    out2 = pa.build(_deps([], {}), "2026-9")
    ck(out2["ok"] is False, "月份格式错误拒绝")


# ---------------- 源码级接线 ----------------

def test_wiring():
    base = Path(__file__).parent
    app_src = (base / "app.py").read_text(encoding="utf-8")
    html = (base / "static" / "index.html").read_text(encoding="utf-8")
    ck("import pnl_attribution" in app_src, "app.py import pnl_attribution")
    ck('@app.get("/api/pnl-attribution")' in app_src, "端点 /api/pnl-attribution 存在")
    ck("reference_total" in app_src and "daily_pnl.build_month" in app_src,
       "端点复用盈亏日历月度合计做对账")
    ck('id="attr-body"' in html and 'id="attr-summary"' in html, "前端归因表格/汇总容器")
    ck("loadPnlAttribution(" in html and "/api/pnl-attribution?month=" in html,
       "前端请求并按月刷新")
    ck("renderPnlAttribution(" in html and "share_of_loss_pct" in html,
       "前端渲染占亏损比")
    ck("pnl-month-summary" in html, "盈亏日历汇总 id 已与持仓页去重")
    ck('id="pnl-summary"' in html and 'id="pnl-month-summary"' in html,
       "持仓页 pnl-summary 保留、日历用 pnl-month-summary")


if __name__ == "__main__":
    for fn in (test_bounds, test_hold_only, test_buy_in_month, test_partial_sell,
               test_fully_sold, test_day_trade_no_kline, test_hk_fx,
               test_missing_price, test_reconcile_and_share,
               test_future_and_bad_month, test_wiring):
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{N - len(FAILS)}/{N} 通过")
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
