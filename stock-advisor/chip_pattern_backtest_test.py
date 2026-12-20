# -*- coding: utf-8 -*-
"""chip_pattern_backtest.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：形态命中（下跌命中 / 上涨不命中）、样本不足的拒绝与「不给结论」、
前向收益方向、分位数单调性、未来不足 N 天的样本不计入该窗口、
脏数据不炸、结果可复现、默认 horizon、与 chip_distribution 的获利盘口径一致、
无未来函数（截断后前段命中不变）、源码契约。

⚠️ 日期绝不写死：全部用 date.today() 往前推算生成
（写死日期的测试会随着时间自己变红，见 AGENTS.md）。

跑法：cd stock-advisor && python chip_pattern_backtest_test.py
"""
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chip_distribution as cd
import chip_pattern_backtest as cpb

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


def mk_series(n_flat=130, n_down=30, n_up=120, base=20.0,
              down=-0.02, up=0.02, tr=0.02):
    """造一段「横盘 → 单边下跌 → 单边反弹」的日 K。

    · 横盘段：给筹码递推做预热（chip_window=120 根），同时提供回撤参照的高点
    · 下跌段：close 逐日下移 → 破 MA5/MA20、获利盘趋近 0、回撤扩大
    · 反弹段：给命中样本提供「之后 N 个交易日」的前向数据
    日期从今天往前推，绝不写死。
    """
    total = n_flat + n_down + n_up
    today = date.today()
    dates = [(today - timedelta(days=total - 1 - i)).isoformat() for i in range(total)]
    bars = []
    p = base
    for i in range(total):
        if i >= n_flat + n_down:
            p = p * (1.0 + up)
        elif i >= n_flat:
            p = p * (1.0 + down)
        c = p
        bars.append({"date": dates[i], "high": c * 1.01, "low": c * 0.99,
                     "close": c, "turnover": tr})
    return bars


# ---------------- 形态命中 ----------------

def test_pattern_hit_on_downtrend():
    """单边下跌 → 命中形态；命中点的读数与当时可见数据一致。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=120)
    out = cpb.run_backtest(bars, code="600000", name="下跌测试")
    ck(out.get("ok") is True, "下跌序列算出结果")
    ck(out["code"] == "600000" and out["name"] == "下跌测试", "代码/名称透传")
    ck(out["sample_count"] > 0, "单边下跌命中形态（n=%d）" % out["sample_count"])
    ck(out["sufficient"] is True, "命中样本数够（n=%d）" % out["sample_count"])
    ck(len(out["samples"]) == out["sample_count"], "samples 长度与 sample_count 一致")
    # 每个命中点都必须同时满足三个条件（用样本里回显的读数自证）
    ok_cond = all(s["close"] < s["ma_short"] and s["close"] < s["ma_long"]
                  and s["profit_ratio"] < out["pattern"]["max_profit_ratio"]
                  and s["drawdown_pct"] > out["pattern"]["drop_pct"]
                  for s in out["samples"])
    ck(ok_cond, "每个命中样本都同时满足破均线/低获利盘/深回撤")
    ck(all(s["profit_ratio"] < 10.0 for s in out["samples"]), "命中时获利盘均 < 10%")
    dates = [s["date"] for s in out["samples"]]
    ck(dates == sorted(dates), "命中样本按日期升序")
    # find_patterns 与 run_backtest 的命中点一致（两个公开 API 同一口径）
    hits = cpb.find_patterns(bars, code="600000")
    ck([h["date"] for h in hits] == dates, "find_patterns 与 run_backtest 命中点一致")


def test_pattern_no_hit_on_uptrend():
    """单边上涨 → 一次都不该命中（close 在均线之上、获利盘高、无回撤）。"""
    bars = mk_series(n_flat=130, n_down=0, n_up=90)
    out = cpb.run_backtest(bars)
    ck(out.get("ok") is True, "上涨序列算出结果")
    ck(out["sample_count"] == 0, "单边上涨命中 0 次（n=%d）" % out["sample_count"])
    ck(out["sufficient"] is False, "0 样本 → 不给结论")
    ck("样本不足" in out["conclusion"], "0 样本的结论里写明样本不足")
    ck(len(out["samples"]) == 0, "上涨序列没有命中样本")


# ---------------- 样本不足 ----------------

def test_too_few_bars():
    """日 K 少于 30 根 → 拒绝计算。"""
    out = cpb.run_backtest(mk_series(n_flat=10, n_down=0, n_up=0))
    ck(out.get("ok") is False, "bar 数不足 → ok=False")
    ck("样本不足" in out.get("error", ""), "拒绝原因写明样本不足")
    ck(cpb.find_patterns(mk_series(n_flat=10, n_down=0, n_up=0)) == [],
       "bar 数不足 → find_patterns 返回空")


def test_insufficient_samples():
    """命中样本不足 min_samples → 不给分位数/概率，明确写「样本不足」。"""
    bars = mk_series(n_flat=130, n_down=12, n_up=0, down=-0.03)
    out = cpb.run_backtest(bars)
    ck(out.get("ok") is True, "数据够长 → 正常出结果")
    ck(0 < out["sample_count"] < 8, "命中样本在 1~7 之间（n=%d）" % out["sample_count"])
    ck(out["sufficient"] is False, "样本不足 → sufficient=False")
    ck("样本不足" in out["conclusion"], "conclusion 写明样本不足")
    ck("不给结论" in out["conclusion"], "conclusion 写明不给结论")
    h = out["horizons"]["20"]
    ck(h["n"] is not None and h["n"] >= 0, "样本不足也给出 n")
    ck(h["ret_p50"] is None and h["ret_p10"] is None and h["ret_p90"] is None,
       "样本不足不给分位数（给 null）")
    ck(h["prob_positive"] is None and h["prob_touch_target"] is None,
       "样本不足不给概率（给 null）")
    ck(h["sufficient"] is False, "horizon 自身的 sufficient 也为 False")
    ck(any("样本不足" in w for w in out["warnings"]), "warnings 写明样本不足、未给结论")


# ---------------- 前向统计 ----------------

def test_forward_return_direction():
    """下跌后接反弹 → 命中样本的未来收益为正（方向与构造一致）。"""
    bars = mk_series(n_flat=130, n_down=10, n_up=120, down=-0.03, up=0.02)
    out = cpb.run_backtest(bars)
    ck(out["sample_count"] > 0, "下跌段命中形态")
    r20 = [s["ret_20"] for s in out["samples"] if s["ret_20"] is not None]
    r60 = [s["ret_60"] for s in out["samples"] if s["ret_60"] is not None]
    r120 = [s["ret_120"] for s in out["samples"] if s["ret_120"] is not None]
    ck(len(r20) > 0 and all(v > 0 for v in r20),
       "命中样本未来 20 日收益率全为正（构造里后面是反弹）")
    ck(len(r60) > 0 and all(v > 0 for v in r60),
       "命中样本未来 60 日收益率全为正")
    ck(len(r120) > 0 and all(v > 0 for v in r120),
       "命中样本未来 120 日收益率全为正")
    ck(all(s["entry"] == s["close"] for s in out["samples"]), "entry = 形态当日收盘价")
    ck(all(s["maxdd_20"] is None or s["maxdd_20"] >= 0 for s in out["samples"]),
       "最大回撤取正值口径")


def test_quantiles_monotone():
    """分位数单调：p10 <= p25 <= p50 <= p75 <= p90。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=120)
    out = cpb.run_backtest(bars)
    for key in ("20", "60", "120"):
        h = out["horizons"][key]
        ck(h["n"] >= 8, "%s 日窗口有效样本 n=%d >= 8" % (key, h["n"]))
        vals = [h["ret_p10"], h["ret_p25"], h["ret_p50"], h["ret_p75"], h["ret_p90"]]
        ck(all(v is not None for v in vals), "%s 日窗口给了分位数" % key)
        ck(vals[0] <= vals[1] <= vals[2] <= vals[3] <= vals[4],
           "%s 日窗口分位数单调" % key)
        ck(h["ret_avg"] is not None and h["prob_positive"] is not None
           and h["prob_touch_target"] is not None
           and h["maxdd_p50"] is not None and h["maxdd_p90"] is not None,
           "%s 日窗口统计量齐全" % key)
        ck(0.0 <= h["prob_positive"] <= 100.0 and 0.0 <= h["prob_touch_target"] <= 100.0,
           "%s 日窗口概率在 0~100 之间" % key)
        ck(h["maxdd_p50"] <= h["maxdd_p90"], "%s 日窗口回撤 p50 <= p90" % key)


def test_future_insufficient_excluded():
    """未来不足 N 个交易日的命中样本，不计入该 horizon 的 n，但仍计入总样本。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=0)
    out = cpb.run_backtest(bars)
    ck(out["sample_count"] > 0, "命中样本不为空")
    for key in ("20", "60", "120"):
        n_ok = sum(1 for s in out["samples"] if s["ret_%s" % key] is not None)
        ck(out["horizons"][key]["n"] == n_ok,
           "%s 日窗口 n 与样本里有效个数一致" % key)
        ck(out["horizons"][key]["n"] <= out["sample_count"],
           "%s 日窗口 n 不超过总样本数" % key)
    ck(out["horizons"]["120"]["n"] < out["sample_count"],
       "未来不足 120 日的样本被排除在 120 日窗口外")
    ck(out["horizons"]["120"]["n"] == 0, "序列末尾的样本没有 120 日窗口")
    ck(all(s["ret_120"] is None for s in out["samples"]),
       "未来不足 120 日的样本 ret_120 为 None")
    ck(out["sample_count"] == len(out["samples"]),
       "被排除的样本仍计入 overall sample_count")


def test_touch_target():
    """触及目标概率：反弹段足够高时应能触到 +35% 目标。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=120, down=-0.03, up=0.03)
    out = cpb.run_backtest(bars)
    h = out["horizons"]["120"]
    ck(h["prob_touch_target"] is not None, "120 日窗口给了触及目标概率")
    ck(h["prob_touch_target"] > 0.0, "反弹幅度足够时确实触到过 +35% 目标")
    ck(h["n_touch_target"] > 0, "触及目标的样本数不为 0")
    ck(any(s["touched_target_120"] is True for s in out["samples"]),
       "样本里标出了触及目标的布尔值")
    ck(out["pattern"]["cost_target_pct"] == 35.0, "目标涨幅默认 35%")


# ---------------- 脏数据 / 可复现 ----------------

def test_dirty_data():
    """脏数据不炸：None/字符串换手率、缺 high/low、非 dict 行。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=60)
    n0 = len(bars)
    bars[3]["turnover"] = None
    bars[4]["turnover"] = "abc"
    bars[5]["high"] = None
    bars[6]["close"] = -1.0
    bars[7] = {"date": "2020-01-01"}          # 缺 high/low/close
    bars.insert(0, "not a dict")
    out = cpb.run_backtest(bars)
    ck(out.get("ok") is True, "脏 bar 被跳过、不炸")
    ck(out["data"]["bars"] < n0 + 1, "脏 bar 计数正确")
    ck(out["data"]["turnover_missing"] >= 2, "缺换手率的根数被记下来")
    ck(any("换手率" in w for w in out["warnings"]), "缺换手率给出警告")
    ck(out["data"]["skipped"] >= 4, "跳过的脏行数被记下来")
    ck(all(s["close"] < s["ma_short"] for s in out["samples"]),
       "脏数据下命中样本仍满足破均线")


def test_reproducible():
    """同一输入两次跑，结果逐字段完全一致（可复现）。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=120)
    a = cpb.run_backtest(bars, code="600737", name="南航")
    b = cpb.run_backtest(bars, code="600737", name="南航")
    ck(a == b, "两次跑结果完全一致")
    ck([s["date"] for s in a["samples"]] == [s["date"] for s in b["samples"]],
       "两次跑样本日期一致")
    ck(a["horizons"] == b["horizons"], "两次跑各 horizon 统计一致")
    # 原始输入不能被就地改写（否则第二次跑的口径就变了）
    raw = mk_series(n_flat=130, n_down=30, n_up=120)
    snapshot = [dict(x) for x in raw]
    cpb.run_backtest(raw)
    ck(raw == snapshot, "不修改调用方传入的 bars")


# ---------------- 参数 ----------------

def test_defaults_and_params():
    """默认 horizon = (20,60,120)；params 可覆盖。"""
    ck(cpb.PATTERN_DEFAULTS["horizons"] == (20, 60, 120), "默认 horizon 是 (20,60,120)")
    bars = mk_series(n_flat=130, n_down=30, n_up=120)
    out = cpb.run_backtest(bars)
    ck(set(out["horizons"].keys()) == {"20", "60", "120"}, "输出三个 horizon")
    ck(out["pattern"]["horizons"] == (20, 60, 120), "pattern 回显默认 horizon")
    ck(out["pattern"]["min_samples"] == 8, "pattern 回显默认 min_samples")
    ck(out["pattern"]["chip_window"] == 120, "pattern 回显默认 chip_window")
    out2 = cpb.run_backtest(bars, params={"horizons": (10,)})
    ck(set(out2["horizons"].keys()) == {"10"}, "params 可覆盖 horizon")
    ck(out2["pattern"]["horizons"] == (10,), "pattern 回显覆盖后的 horizon")
    out3 = cpb.run_backtest(bars, params={"min_samples": 3, "bogus": 1})
    ck(out3["pattern"]["min_samples"] == 3, "params 可覆盖 min_samples")
    ck(any("未知参数" in w for w in out3["warnings"]), "未知参数被点名警告")
    out4 = cpb.run_backtest(bars, params={"max_profit_ratio": "abc"})
    ck(out4["pattern"]["max_profit_ratio"] == 10.0, "非法参数退回默认")
    ck(any("退回默认" in w for w in out4["warnings"]), "非法参数给出警告并退回默认")


# ---------------- 与 chip_distribution 的口径一致性 ----------------

def test_profit_ratio_matches_chip_distribution():
    """递推得到的「当时获利盘」必须与 chip_distribution 同口径。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=60)
    _clean, pr = cpb.chip_profit_ratio_series(bars)
    ref = cd.compute_chip_distribution(bars)
    ck(len(pr) == len(bars), "递推出每根 bar 的获利盘")
    ck(abs(float(pr[-1]) - ref["profit_ratio"]) < 0.01,
       "最后一根 bar 的获利盘与 chip_distribution 一致（%.4f vs %.4f）"
       % (float(pr[-1]), ref["profit_ratio"]))
    ck(all(0.0 <= v <= 100.0 for v in pr), "获利盘都在 0~100 之间")
    down_pr = [float(pr[i]) for i in range(130, 160)]
    ck(max(down_pr) < 10.0, "下跌段获利盘确实很低（max=%.2f%%）" % max(down_pr))


def test_no_lookahead():
    """无未来函数：截断输入后，前段命中点的判定不变。"""
    bars = mk_series(n_flat=130, n_down=30, n_up=120)
    full = cpb.run_backtest(bars)
    part = cpb.run_backtest(bars[:160])
    d_full = [s["date"] for s in full["samples"]]
    d_part = [s["date"] for s in part["samples"]]
    ck(len(d_part) > 0, "截断后仍有命中点")
    ck(d_part == [d for d in d_full if d in set(d_part)],
       "截断后的命中日期与全量一致（前段不受后面数据影响）")
    by_date = {s["date"]: s for s in full["samples"]}
    same_ma = all(abs(by_date[d]["ma_short"] - s["ma_short"]) < 1e-6
                  and abs(by_date[d]["ma_long"] - s["ma_long"]) < 1e-6
                  and abs(by_date[d]["drawdown_pct"] - s["drawdown_pct"]) < 1e-6
                  for d, s in zip(d_part, part["samples"]))
    ck(same_ma, "截断后均线/回撤读数完全一致")


def test_source_contract():
    """模块不得依赖 app / 数据库 / 网络：源码级断言。"""
    src = (Path(__file__).resolve().parent / "chip_pattern_backtest.py").read_text(
        encoding="utf-8")
    for bad in ("import app", "psycopg2", "requests", "socket", "urlopen", "sqlalchemy"):
        ck(bad not in src, "不出现 %s（纯计算层）" % bad)


def main():
    print("== chip_pattern_backtest 离线测试 ==")
    for fn in (test_pattern_hit_on_downtrend, test_pattern_no_hit_on_uptrend,
               test_too_few_bars, test_insufficient_samples,
               test_forward_return_direction, test_quantiles_monotone,
               test_future_insufficient_excluded, test_touch_target,
               test_dirty_data, test_reproducible, test_defaults_and_params,
               test_profit_ratio_matches_chip_distribution, test_no_lookahead,
               test_source_contract):
        print("-- %s" % fn.__name__)
        fn()
    print("")
    if FAILS:
        print("FAILED %d/%d" % (len(FAILS), N))
        for f in FAILS:
            print("  - %s" % f)
        return 1
    print("ALL PASS %d" % N)
    return 0


if __name__ == "__main__":
    sys.exit(main())
