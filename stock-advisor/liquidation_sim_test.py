"""清仓模拟 liquidation_sim.py 离线测试：全 stub，不联网、不碰库、不 import app。

覆盖：平均成本回放、所选日累计盈亏、现在累计盈亏、少亏/多赚方向、
纯行情 vs 后续交易的差额拆解、部分卖出、港股 fx、缺价不猜价、今天清仓、
日期校验、行过滤/排序，以及 app.py / index.html 源码级接线。
跑法：cd stock-advisor && python liquidation_sim_test.py
"""
import sys
from pathlib import Path

import liquidation_sim as ls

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


def _trade(id_, d, code, side, shares, price):
    return {"id": id_, "trade_date": d + " 09:30:00", "code": code,
            "side": side, "shares": shares, "price": price}


def _kl(rows):
    return [f"{d},{p}" for d, p in rows]


def _deps(trades, klines=None, quotes=None, names=None, fx=FX, today=TODAY):
    klines = klines or {}
    quotes = quotes or {}
    return {
        "today": lambda: today,
        "fx": lambda: fx,
        "query_trades": lambda end: trades,
        "kline": lambda code: klines.get(code, []),
        "quotes": lambda codes: {c: quotes[c] for c in codes if c in quotes},
        "names": lambda codes: {c: (names or {}).get(c, c) for c in codes},
    }


def _row(out, code):
    for r in out["rows"]:
        if r["code"] == code:
            return r
    return None


# ---------------- 回放 ----------------

def test_replay():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 100, 10.0),
              _trade(2, "2026-08-10", "600000", "sell", 40, 15.0),
              _trade(3, "2026-09-01", "600000", "buy", 60, 20.0)]
    s = ls.replay(trades, "2026-08-31")["600000"]
    ck(s["net"] == 60 and s["avg"] == 10.0, "8/31: 卖 40 后持 60、成本 10")
    ck(s["realized"] == 200.0, "已实现 (15-10)*40 = 200")
    ck(s["buy"] == 1000.0 and s["sell"] == 600.0, "买入/卖出金额")
    s2 = ls.replay(trades, "2026-09-30")["600000"]
    ck(s2["net"] == 120 and abs(s2["avg"] - 15.0) < 1e-9,
       "9/30: 120 股、摊薄成本 15")
    ck(round(s2["realized"], 2) == 200.0, "后续买入不改已实现")
    ck(ls.replay([], "2026-09-30") == {}, "空流水 -> 空")
    # 卖出超过持股：标 error，不抛
    bad = ls.replay([_trade(1, "2026-09-01", "X", "sell", 10, 1.0)], "2026-09-30")
    ck("超过持股" in (bad["X"]["error"] or ""), "脏流水标 error 不炸")


# ---------------- 主流程 ----------------

def test_basic_hold():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 100, 10.0),
              _trade(2, "2026-09-01", "600000", "buy", 100, 20.0),
              _trade(3, "2026-08-01", "000001", "buy", 100, 5.0),
              _trade(4, "2026-09-15", "000001", "sell", 100, 6.0),
              _trade(5, "2026-10-10", "000002", "buy", 100, 8.0)]
    kl = {
        "600000": _kl([("2026-08-31", 16.0), ("2026-09-30", 18.0), ("2026-11-24", 12.0)]),
        "000001": _kl([("2026-09-30", 7.0), ("2026-11-24", 7.0)]),
        "000002": _kl([("2026-11-24", 9.0)]),
    }
    quotes = {"600000": 12.0, "000001": 7.0, "000002": 9.0}
    names = {"600000": "甲", "000001": "乙", "000002": "丙"}
    out = ls.build(_deps(trades, kl, quotes, names), "2026-09-30")
    ck(out["ok"] is True, "ok")
    ck(out["at"]["total_cny"] == 700.0, "清仓日累计 600 + 100 = 700")
    ck(out["now"]["total_cny"] == -400.0, "现在累计 -600 + 100 + 100 = -400")
    ck(out["diff_cny"] == -1100.0, "差额 = 现在 - 清仓 = -1100")
    ck(out["benefit_cny"] == 1100.0, "清仓更好 1100（少亏）")
    ck(out["benefit_word"] == "少亏", "方向词=少亏")
    ck("少亏" in out["verdict"], "结论文案含少亏")
    ck(out["hold_drift_cny"] == -1200.0, "纯行情 -1200（600000 18->12）")
    ck(out["trade_effect_cny"] == 100.0, "后续买入 000002 赚 100")
    ck(round(out["benefit_cny"] + out["hold_drift_cny"] + out["trade_effect_cny"], 2) == 0.0,
       "清仓收益 = -纯行情 - 后续交易（恒等式）")
    ck(out["at"]["positions_count"] == 1 and out["now"]["positions_count"] == 2,
       "清仓日 1 只 / 现在 2 只")
    ck(out["at"]["realized_cny"] == 100.0 and out["at"]["float_cny"] == 600.0,
       "清仓日已实现/浮动拆开")
    ck(out["at"]["market_value_cny"] == 3600.0 and out["now"]["market_value_cny"] == 3300.0,
       "清仓市值 / 现在市值")
    # 000001 在所选日前已清仓：只进合计，不占行
    ck(_row(out, "000001") is None, "所选日前清仓的票不占行")
    ck(out["summary"]["closed_before_date"] == 1, "已清仓计数")
    r = _row(out, "600000")
    ck(r["name"] == "甲" and r["shares_at"] == 200 and r["shares_now"] == 200,
       "行字段：名称/持股")
    ck(r["pnl_at_cny"] == 600.0 and r["pnl_now_cny"] == -600.0 and r["benefit_cny"] == 1200.0,
       "行：清仓 600 / 现在 -600 / 清仓更好 1200")
    ck(r["chg_since_pct"] == -33.33, "清仓后涨跌 -33.33%")
    ck(out["rows"][0]["code"] == "600000", "行按清仓收益降序")
    ck(any("差额已包含所选日之后的真实买卖" in x for x in out["notes"]),
       "notes 说明后续交易")


def test_partial_sell_after():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 200, 10.0),
              _trade(2, "2026-10-15", "600000", "sell", 100, 14.0)]
    kl = {"600000": _kl([("2026-09-30", 18.0), ("2026-11-24", 12.0)])}
    out = ls.build(_deps(trades, kl, {"600000": 12.0}), "2026-09-30")
    ck(out["at"]["total_cny"] == 1600.0, "清仓日 200 股 (18-10)=1600")
    ck(out["now"]["total_cny"] == 600.0, "现在：卖 100@14 赚 400 + 100 股浮亏 200")
    ck(out["benefit_cny"] == 1000.0, "清仓更好 1000")
    ck(out["hold_drift_cny"] == -1200.0, "一直拿着会亏 1200")
    ck(out["trade_effect_cny"] == 200.0, "卖在 14 比拿到 12 多 200")
    r = _row(out, "600000")
    ck(r["shares_at"] == 200 and r["shares_now"] == 100, "行持股 200 -> 100")
    ck(len(r["trades_after"]) == 1 and r["trades_after"][0]["side"] == "sell",
       "行带后续卖出记录")


def test_hk_fx():
    trades = [_trade(1, "2026-08-01", "02513", "buy", 100, 10.0)]
    kl = {"02513": _kl([("2026-09-30", 12.0), ("2026-11-24", 8.0)])}
    out = ls.build(_deps(trades, kl, {"02513": 8.0}), "2026-09-30")
    r = _row(out, "02513")
    ck(r["currency"] == "HKD", "5 位码判港股")
    ck(out["at"]["total_cny"] == 170.0 and out["now"]["total_cny"] == -170.0,
       "港股按 fx 0.85 折：+170 / -170")
    ck(out["benefit_cny"] == 340.0, "清仓更好 340")
    ck(out["hold_drift_cny"] == -340.0, "纯行情 -340")


def test_today():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 100, 10.0)]
    kl = {"600000": _kl([("2026-11-24", 12.0)])}
    out = ls.build(_deps(trades, kl, {"600000": 12.0}), TODAY)
    ck(out["is_today"] is True, "is_today 标记")
    ck(out["diff_cny"] == 0.0 and out["benefit_cny"] == 0.0, "今天清仓差额 0")
    ck(out["benefit_word"] == "持平" and "基本持平" in out["verdict"], "持平文案")
    ck(out["hold_drift_cny"] == 0.0, "今天纯行情 0")


def test_missing_price():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 100, 10.0),
              _trade(2, "2026-08-01", "000001", "buy", 100, 5.0)]
    kl = {"000001": _kl([("2026-09-30", 6.0), ("2026-11-24", 7.0)])}
    out = ls.build(_deps(trades, kl, {"000001": 7.0}), "2026-09-30")
    ck(out["complete"] is False, "缺价 -> complete=False")
    ck(out["at"]["total_cny"] == 100.0, "缺价票不进清仓合计（只剩 000001 的 100）")
    ck(out["now"]["total_cny"] == 200.0, "缺价票也不进现在合计")
    ck(out["missing"][0]["code"] == "600000" and "清仓价" in out["missing"][0]["why"],
       "missing 点名缺清仓价")
    ck(_row(out, "600000")["pnl_at_cny"] is None, "缺价行 pnl=None 不猜")
    ck("数据不完整" in out["verdict"], "不完整时结论不硬下")


def test_bad_dates():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 100, 10.0)]
    out = ls.build(_deps(trades, {}, {}), "2026-07-01")
    ck(out["ok"] is False and "早于第一笔交易" in out["error"], "早于首笔交易拒绝")
    out2 = ls.build(_deps(trades, {}, {}), "2026-12-01")
    ck(out2["ok"] is False and "未来" in out2["error"], "未来日期拒绝")
    out3 = ls.build(_deps(trades, {}, {}), "2026-13-01")
    ck(out3["ok"] is False and "有效日期" in out3["error"], "非法日期拒绝")
    out4 = ls.build(_deps(trades, {}, {}), "2026/09/30")
    ck(out4["ok"] is False and "格式" in out4["error"], "格式错误拒绝")
    out5 = ls.build(_deps([], {}, {}), "2026-09-30")
    ck(out5["ok"] is False and "还没有任何交易" in out5["error"], "无流水拒绝")


def test_weekend_lookback():
    trades = [_trade(1, "2026-08-01", "600000", "buy", 100, 10.0)]
    # 9/30 是周三；用 10/03（周六）验证回看到 9/30
    kl = {"600000": _kl([("2026-09-30", 18.0), ("2026-11-24", 12.0)])}
    out = ls.build(_deps(trades, kl, {"600000": 12.0}), "2026-10-03")
    r = _row(out, "600000")
    ck(r["price_at"] == 18.0 and r["price_at_date"] == "2026-09-30",
       "非交易日回看最后一根收盘并回显取价日")
    ck(out["at"]["total_cny"] == 800.0, "按 9/30 收盘 18 估值")


# ---------------- 源码级接线 ----------------

def test_wiring():
    base = Path(__file__).parent
    app_src = (base / "app.py").read_text(encoding="utf-8")
    html = (base / "static" / "index.html").read_text(encoding="utf-8")
    ck("import liquidation_sim" in app_src, "app.py import liquidation_sim")
    ck('@app.get("/api/liquidation-sim")' in app_src, "端点 /api/liquidation-sim")
    ck("_ts_now_prices" in app_src and "liquidation_sim.build" in app_src,
       "端点复用现价与纯计算")
    ck('id="liq-body"' in html and 'id="liq-summary"' in html and 'id="liq-date"' in html,
       "前端卡片容器/日期/表格")
    ck("loadLiquidationSim(" in html and "/api/liquidation-sim?date=" in html,
       "前端请求接线")
    ck("renderLiquidationSim(" in html and "q.verdict" in html,
       "前端渲染结论文案")


if __name__ == "__main__":
    for fn in (test_replay, test_basic_hold, test_partial_sell_after, test_hk_fx,
               test_today, test_missing_price, test_bad_dates, test_weekend_lookback,
               test_wiring):
        print(f"\n[{fn.__name__}]")
        fn()
    print(f"\n{N - len(FAILS)}/{N} 通过")
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
