# -*- coding: utf-8 -*-
"""筹码分布 chip_distribution.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：网格步长/边界、三角 CDF 单调性与退化保护、单日摊薄归一、主计算的
获利比例/平均成本/分位区间/集中度/筹码峰、样本不足与换手率缺失的拒绝路径、
坏数据清洗、极端输入（一字板、换手率 100%、超 100% 封顶）。
跑法：cd stock-advisor && python chip_distribution_test.py
"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chip_distribution as cd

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


def mk_bars(n=120, start=10.0, drift=0.0, tr=0.02, spread=0.5,
           first_day=None, missing_tr=0):
    """造一段日 K：每天在 start 附近震荡，close 落在 [low, high] 内。"""
    bars = []
    for i in range(n):
        d = "2026-01-%02d" % (i % 28 + 1) if i < 28 else "2026-%02d-%02d" % (i // 28, i % 28 + 1)
        base = start + drift * i
        c = base + (0.1 if i % 2 else -0.1)
        lo = base - spread
        hi = base + spread
        t = tr if (missing_tr == 0 or i >= missing_tr) else None
        bars.append({"date": d, "high": hi, "low": lo, "close": c, "turnover": t})
    return bars


# ---------------- pick_step / build_levels ----------------

def test_grid():
    ck(cd.pick_step(10.0, 12.0) == 0.01, "窄区间用 0.01 步长")
    ck(cd.pick_step(1000.0, 1800.0) > cd.pick_step(10.0, 12.0), "宽区间步长更粗")
    ck(cd.pick_step(0.0, 5000.0) <= cd.MAX_LEVELS * 10.0, "再宽也不超过上限太多")
    lv = cd.build_levels(10.03, 12.07, 0.01)
    ck(lv.size >= 200 and abs(lv[0] - 10.03) < 1e-6 and abs(lv[-1] - 12.07) < 1e-6,
       "网格覆盖 [lo, hi] 且两端取整")
    ck(all(lv[i] < lv[i + 1] for i in range(lv.size - 1)), "网格严格升序")
    ck(abs((lv[1] - lv[0]) - 0.01) < 1e-9, "网格等距")


# ---------------- 三角 CDF / 单日摊薄 ----------------

def test_tri():
    x = np.linspace(0.0, 10.0, 1001)
    cdf = cd._tri_cdf(x, 0.0, 5.0, 10.0)
    ck(abs(cdf[0]) < 1e-9 and abs(cdf[-1] - 1.0) < 1e-9, "CDF 首尾 0 / 1")
    ck(all(cdf[i] <= cdf[i + 1] + 1e-12 for i in range(cdf.size - 1)), "CDF 单调不减")
    ck(abs(cdf[500] - 0.5) < 0.02, "对称三角中位数 0.5")
    deg = cd._tri_cdf(np.array([0.0, 5.0, 10.0]), 0.0, 0.0, 10.0)
    ck(np.all(np.isfinite(deg)), "峰值贴左端不产生 nan")
    deg2 = cd._tri_cdf(np.array([0.0, 5.0, 10.0]), 0.0, 10.0, 10.0)
    ck(np.all(np.isfinite(deg2)), "峰值贴右端不产生 nan")

    lv = cd.build_levels(9.0, 11.0, 0.01)
    w = cd.day_weights(9.5, 10.5, 10.0, lv, 0.01)
    ck(abs(float(w.sum()) - 1.0) < 1e-9, "单日摊薄归一到 1")
    mode = 10.0
    near = float(w[np.abs(lv - mode) <= 0.05].sum())
    far = float(w[np.abs(lv - mode) > 0.4].sum())
    ck(near > far * 3, "三角密度集中在均价附近")
    flat = cd.day_weights(10.0, 10.0, 10.0, lv, 0.01)
    ck(abs(float(flat.sum()) - 1.0) < 1e-9 and int((flat > 0).sum()) == 1,
       "一字板（high==low）全堆一格且归一")


# ---------------- 主计算 ----------------

def test_compute_basic():
    bars = mk_bars(n=120, start=10.0, tr=0.02)
    out = cd.compute_chip_distribution(bars, code="600000", name="测试")
    ck(out.get("ok") is True, "正常数据算出结果")
    ck(out["code"] == "600000" and out["name"] == "测试", "代码/名称透传")
    ck(0.0 <= out["profit_ratio"] <= 100.0, "获利比例在 0~100 之间")
    ck(9.0 <= out["avg_cost"] <= 11.0, "平均成本落在价格区间内")
    ck(out["cost_90"][0] <= out["cost_70"][0] and out["cost_70"][1] <= out["cost_90"][1],
       "70% 区间被 90% 区间包含")
    ck(0.0 <= out["concentration_90"] <= 1.0, "集中度在 0~1 之间")
    ck(len(out["peaks"]) >= 1, "至少给出一个筹码峰")
    ck(out["data"]["bars"] == 120, "数据区间记录 bar 数")
    ck(out["data"]["from"] <= out["data"]["to"], "数据起止有序")
    ck(len(out["curve"]) == cd.CURVE_POINTS, "压缩曲线点数固定")
    ck(all(out["curve"][i]["price"] < out["curve"][i + 1]["price"]
           for i in range(len(out["curve"]) - 1)), "曲线价格升序")


def test_profit_ratio_monotone():
    """现价高于全部筹码 → 获利比例 100%；现价低于全部 → 0%。"""
    bars = mk_bars(n=60, start=10.0, tr=0.02)
    bars[-1]["close"] = 12.0
    bars[-1]["high"] = 12.0
    bars[-1]["low"] = 12.0
    hi = cd.compute_chip_distribution(bars)
    ck(hi["profit_ratio"] > 99.0, "现价远高于成本 → 获利比例≈100")
    bars2 = mk_bars(n=60, start=10.0, tr=0.02)
    bars2[-1]["close"] = 8.0
    bars2[-1]["high"] = 8.0
    bars2[-1]["low"] = 8.0
    lo = cd.compute_chip_distribution(bars2)
    # 最后一天那 2% 的新筹码正好落在 8.0（与现价同价），算「现价下方」时算进去，
    # 所以下界是「接近 0」而不是严格 0。
    ck(lo["profit_ratio"] < 5.0, "现价远低于成本 → 获利比例接近 0")
    ck(lo["avg_cost"] < hi["avg_cost"], "现价更低 → 平均成本更低")


def test_full_turnover():
    """换手率 100% → 筹码每天被完全替换，平均成本≈最后一天收盘。"""
    bars = mk_bars(n=40, start=10.0, tr=1.0)
    bars[-1]["close"] = 10.3
    out = cd.compute_chip_distribution(bars)
    ck(abs(out["avg_cost"] - 10.3) < 0.6, "满换手时平均成本≈最新收盘")


def test_zero_turnover():
    """换手率全 0 → 筹码永远停在第一天（初始假设）。"""
    bars = mk_bars(n=40, start=10.0, tr=0.0)
    out = cd.compute_chip_distribution(bars)
    ck(abs(out["avg_cost"] - 10.0) < 0.35, "零换手时成本不随时间漂移")


def test_refuse_paths():
    short = cd.compute_chip_distribution(mk_bars(n=5))
    ck(short.get("ok") is False and "样本不足" in short.get("error", ""),
       "bar 数不足 → 拒绝计算并说明")
    bars = mk_bars(n=100, tr=0.02, missing_tr=60)
    miss = cd.compute_chip_distribution(bars)
    ck(miss.get("ok") is False and "换手率缺失" in miss.get("error", ""),
       "换手率缺失过多 → 拒绝计算（不悄悄填 0）")
    ok = cd.compute_chip_distribution(mk_bars(n=100, tr=0.02, missing_tr=5))
    ck(ok.get("ok") is True and ok["warnings"], "少量缺失 → 出结果但带警告")


def test_bad_data():
    bars = mk_bars(n=60, tr=0.02)
    bars[3]["high"] = None
    bars[5]["close"] = -1
    bars[7] = {"date": "2026-02-02"}
    bars.append({"date": "2026-03-01", "high": 10.2, "low": 9.8, "close": 10.0,
                 "turnover": 0.02})
    out = cd.compute_chip_distribution(bars)
    ck(out.get("ok") is True, "坏 bar 被跳过、不炸")
    ck(out["data"]["bars"] == 58, "坏 bar 计数正确（60-3+1）")
    unsorted = mk_bars(n=60, tr=0.02)
    unsorted.reverse()
    a = cd.compute_chip_distribution(unsorted)
    b = cd.compute_chip_distribution(mk_bars(n=60, tr=0.02))
    ck(a["avg_cost"] == b["avg_cost"], "乱序输入按日期排序后结果一致")


def test_cap_and_extremes():
    bars = mk_bars(n=60, tr=0.02)
    bars[0]["turnover"] = 5.0
    out = cd.compute_chip_distribution(bars)
    ck(out.get("ok") is True and any("封顶" in w for w in out["warnings"]),
       "换手率超 100% → 封顶并警告")
    same = [{"date": "2026-01-%02d" % (i + 1), "high": 10.0, "low": 10.0,
             "close": 10.0, "turnover": 0.02} for i in range(40)]
    out2 = cd.compute_chip_distribution(same)
    ck(out2.get("ok") is True and abs(out2["avg_cost"] - 10.0) < 0.05,
       "全程一字板不炸且成本=10")
    empty = cd.compute_chip_distribution([])
    ck(empty.get("ok") is False, "空输入拒绝")


def test_two_price_regime():
    """两段价格区间 → 应出现两个筹码峰，且密集区覆盖两个价位。"""
    bars = []
    for i in range(80):
        base = 10.0 if i < 40 else 12.0
        bars.append({"date": "2026-%02d-%02d" % (i // 28 + 1, i % 28 + 1),
                     "high": base + 0.2, "low": base - 0.2, "close": base,
                     "turnover": 0.02})
    out = cd.compute_chip_distribution(bars)
    peaks = [p["price"] for p in out["peaks"]]
    ck(len(peaks) >= 2, "两段行情给出两个以上筹码峰")
    bands = out["bands"]
    ck(all(bands[i]["high"] < bands[i + 1]["low"] or
           bands[i + 1]["high"] < bands[i]["low"] for i in range(len(bands) - 1)),
       "密集区之间不重叠（重叠的已并成一段）")
    ck(any(p < 10.5 for p in peaks) and any(p > 11.5 for p in peaks),
       "两个峰分别落在 10 元段与 12 元段")
    ck(out["chip_support"] is None or out["chip_support"]["high"] <= out["price"] + 1e-6,
       "支撑位在现价之下")
    ck(out["chip_resistance"] is None or out["chip_resistance"]["low"] >= out["price"] - 1e-6,
       "压力位在现价之上")


def test_source_contract():
    """模块不得依赖 app / 数据库 / 网络：源码级断言。"""
    src = (Path(__file__).resolve().parent / "chip_distribution.py").read_text(
        encoding="utf-8")
    for bad in ("import app", "psycopg2", "requests", "socket", "urlopen"):
        ck(bad not in src, "不出现 %s（纯计算层）" % bad)


def main():
    print("== chip_distribution 离线测试 ==")
    for fn in (test_grid, test_tri, test_compute_basic, test_profit_ratio_monotone,
               test_full_turnover, test_zero_turnover, test_refuse_paths,
               test_bad_data, test_cap_and_extremes, test_two_price_regime,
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
