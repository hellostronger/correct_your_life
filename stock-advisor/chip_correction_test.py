# -*- coding: utf-8 -*-
"""筹码分布修正层 chip_correction.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：缺机构数据/缺户数数据时的"未做修正"路径、机构锁仓比例计算（含同一 holder
多期只取最新、去重）、上方抛压修正方向与公式、股东户数骤降/上升提示、
脏数据（ratio 缺失/字符串/越界/缺报告期）容错、模型输出不可用的失败路径、
对照口径完整性、以及"不修改入参"。

**不写死日期**：报告期与户数日期一律用 datetime.now() 往前推算生成
（AGENTS.md：写死日期的测试会自己在没人改代码的时候变红）。

跑法：cd stock-advisor && python chip_correction_test.py
"""
import sys
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chip_correction as cc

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


# 相对时间夹具：报告期/户数日期都从"现在"往前推，绝不写死
NOW = datetime.now()


def period(days_back):
    """往前推 days_back 天，格式化成报告期字符串（YYYY-MM-DD）。"""
    return (NOW - timedelta(days=days_back)).strftime("%Y-%m-%d")


def date_str(days_back):
    return (NOW - timedelta(days=days_back)).strftime("%Y-%m-%d")


def mk_base(avg_cost=10.0, cost_90=(8.0, 12.0), profit_ratio=66.7,
            concentration_90=0.2, ok=True):
    """造一份 compute_chip_distribution 的输出形态（不真的去算 K 线）。"""
    base = {
        "ok": ok,
        "code": "600000",
        "name": "测试股",
        "price": 11.0,
        "last_close": 11.0,
        "profit_ratio": profit_ratio,
        "avg_cost": avg_cost,
        "cost_90": list(cost_90),
        "cost_70": [9.0, 11.0],
        "concentration_90": concentration_90,
        "concentration_70": 0.15,
        "peaks": [{"price": 10.0, "pct": 30.0}],
        "bands": [{"low": 9.0, "high": 11.0, "peak": 10.0, "pct": 30.0}],
        "chip_support": {"low": 9.0, "high": 10.0, "peak": 9.5, "pct": 20.0},
        "chip_resistance": {"low": 12.0, "high": 13.0, "peak": 12.5, "pct": 10.0},
        "curve": [],
        "data": {"from": date_str(250), "to": date_str(0), "bars": 250},
        "method": "三角分布 + 换手率衰减（自算）",
        "caveats": ["模型 caveat"],
        "warnings": [],
    }
    if not ok:
        base["error"] = "样本不足：只有 10 根日 K"
    return base


def mk_holders(inst_ratio=6.0, extra_rows=None):
    """造一份十大流通股东明细。

    默认三行：同一个"基金A"跨两个报告期（检验只取最新一期）+ 一个机构 +
    一个个人（检验个人不算机构）。
    """
    rows = [
        {"period": period(180), "holder": "基金A", "htype": "基金",
         "shares": 1000000, "ratio": inst_ratio + 1.0},
        {"period": period(90), "holder": "基金A", "htype": "基金",
         "shares": 1200000, "ratio": inst_ratio},
        {"period": period(90), "holder": "证金公司", "htype": "证金",
         "shares": 900000, "ratio": 3.5},
        {"period": period(90), "holder": "个人甲", "htype": "个人",
         "shares": 500000, "ratio": 2.0},
    ]
    if extra_rows:
        rows.extend(extra_rows)
    return rows


def mk_counts(latest=8000, prev=10000):
    return [{"date": date_str(180), "count": prev},
            {"date": date_str(90), "count": latest}]


def has_note(out, key):
    """notes 里是否出现含 key 的那条。"""
    return any(key in n for n in out.get("notes") or [])


# ---------------- 缺数据的路径 ----------------

def test_no_holders():
    out = cc.correct_chip_distribution(mk_base(), holders=None,
                                       holder_counts=mk_counts())
    ck(out.get("ok") is True, "缺 holders 仍返回 ok=True")
    ck(out["institutional_lock_pct"] is None, "缺 holders → 机构锁仓比例为空")
    ck(out["corrected_cost_90"] is None, "缺 holders → 不给修正后的成本区间")
    ck(out["corrected_avg_cost"] is None, "缺 holders → 不给修正后的平均成本")
    ck(has_note(out, "无十大流通股东数据，未做机构修正"),
       "缺 holders → notes 说明未做机构修正")
    ck(has_note(out, "无股东户数数据") is False, "有户数数据时不说缺户数")


def test_no_holder_counts():
    out = cc.correct_chip_distribution(mk_base(), holders=mk_holders(),
                                       holder_counts=None)
    ck(out.get("ok") is True, "缺 holder_counts 仍返回 ok=True")
    ck(out["count_change_pct"] is None, "缺 holder_counts → 户数变化率为空")
    ck(out["concentration_hint"] is None, "缺 holder_counts → 无集中度提示")
    ck(has_note(out, "无股东户数数据，未做集中度修正"),
       "缺 holder_counts → notes 说明未做集中度修正")
    ck(out["institutional_lock_pct"] is not None, "有 holders 时机构比例照常算")


# ---------------- 机构锁仓比例 ----------------

def test_institutional_pct():
    base = mk_base()
    out = cc.correct_chip_distribution(base, holders=mk_holders())
    # 基金A 只取最新一期 6.0（旧一期 7.0 被丢掉）+ 证金 3.5 = 9.5
    ck(abs(out["institutional_lock_pct"] - 9.5) < 1e-6,
       "机构锁仓比例 = 最新一期机构持股之和（同一 holder 多期只取最新）")
    ck(abs(out["institutional_lock_pct"] - (6.0 + 3.5 + 2.0)) > 1e-6,
       "个人股东不算机构持仓")
    ck(len(out["institutional_holders"]) == 2, "机构明细只有 2 家")
    ck(any(h["holder"] == "基金A" and abs(h["ratio"] - 6.0) < 1e-6
           for h in out["institutional_holders"]),
       "机构明细里基金A 取的是最新一期")
    ck(has_note(out, "机构锁仓比例"), "notes 写明机构锁仓比例怎么来的")
    # 全是个人 → 真实结论 0%（不是缺数据）
    rows = [{"period": period(90), "holder": "个人甲", "htype": "个人", "ratio": 2.0}]
    out2 = cc.correct_chip_distribution(mk_base(), holders=rows)
    ck(out2["institutional_lock_pct"] == 0.0,
       "前十名无机构 → 比例 0.0（真实结论，不是缺数据）")
    ck(out2["corrected_cost_90"] is not None, "比例 0.0 仍给对照用的成本区间")


def test_pressure_direction_and_formula():
    base = mk_base(avg_cost=10.0, cost_90=(8.0, 12.0))
    out = cc.correct_chip_distribution(base, holders=mk_holders())
    pct = out["institutional_lock_pct"]
    shift = (12.0 - 10.0) * pct / 100.0
    ck(abs(out["corrected_cost_90"][0] - 8.0) < 1e-6, "成本区间下沿不变")
    ck(abs(out["corrected_cost_90"][1] - (12.0 - shift)) < 1e-3,
       "成本区间上沿按 upper_shift 公式下移")
    ck(abs(out["corrected_avg_cost"] - (10.0 - shift / 2.0)) < 1e-3,
       "平均成本下移一半偏移")
    ck(abs(out["pressure_shift_pct"] - shift / 10.0 * 100.0) < 1e-2,
       "pressure_shift_pct 相对 avg_cost 的百分比")
    ck(out["corrected_cost_90"][1] < base["cost_90"][1], "修正后上沿低于模型上沿")
    ck(has_note(out, "upper_shift = (cost_90上沿"),
       "notes 里写出修正公式")
    # 比例越高 → 上沿越低
    low = cc.correct_chip_distribution(base, holders=mk_holders(inst_ratio=2.0))
    high = cc.correct_chip_distribution(base, holders=mk_holders(inst_ratio=20.0))
    ck(high["corrected_cost_90"][1] < low["corrected_cost_90"][1],
       "机构锁仓比例越高 → 成本区间上沿越低（方向正确）")
    ck(high["corrected_avg_cost"] < low["corrected_avg_cost"],
       "机构锁仓比例越高 → 修正后平均成本越低")


# ---------------- 股东户数 ----------------

def test_holder_counts():
    out = cc.correct_chip_distribution(mk_base(), holders=mk_holders(),
                                       holder_counts=mk_counts(latest=8000, prev=10000))
    ck(abs(out["count_change_pct"] - (-20.0)) < 1e-6, "户数骤降 20% 算得对")
    ck(has_note(out, "骤降"), "户数骤降 → 出现「骤降」note")
    ck(has_note(out, "筹码集中"), "骤降 note 说明筹码集中")
    ck(out["concentration_hint"] is not None and isinstance(out["concentration_hint"], str),
       "骤降给出 concentration_hint 字符串")
    ck(out["comparison"]["corrected"]["concentration_hint"] ==
       out["concentration_hint"], "对照口径里也带集中度提示")

    up = cc.correct_chip_distribution(mk_base(), holders=mk_holders(),
                                      holder_counts=mk_counts(latest=11000, prev=10000))
    ck(abs(up["count_change_pct"] - 10.0) < 1e-6, "户数上升 10% 算得对")
    ck(has_note(up, "上升"), "户数上升 → 出现「上升」note")
    ck(has_note(up, "筹码分散"), "上升 note 说明筹码分散")

    # 中性变化：给提示但不改方向
    mid = cc.correct_chip_distribution(mk_base(), holders=mk_holders(),
                                       holder_counts=mk_counts(latest=10100, prev=10000))
    ck(abs(mid["count_change_pct"] - 1.0) < 1e-6, "中性变化算得对")
    ck(has_note(mid, "常态区间"), "中性变化记为常态区间")

    # 样本不足 2 期 → 不算
    one = cc.correct_chip_distribution(mk_base(), holders=mk_holders(),
                                       holder_counts=[{"date": date_str(90), "count": 10000}])
    ck(one["count_change_pct"] is None, "户数样本不足 2 期 → 不给变化率")
    ck(has_note(one, "样本不足"), "户数样本不足 → notes 说明")


# ---------------- 脏数据 ----------------

def test_dirty_data():
    dirty = [
        "不是字典",
        {"period": period(90), "holder": "甲", "htype": "基金", "ratio": None},
        {"period": period(90), "holder": "乙", "htype": "基金", "ratio": "不是数字"},
        {"period": period(90), "holder": "丙", "htype": "基金", "ratio": 150.0},
        {"period": period(90), "holder": "丁", "htype": "基金", "ratio": -1.0},
        {"holder": "戊", "htype": "基金", "ratio": 4.0},          # 缺报告期
        {"period": period(90), "htype": "基金", "ratio": 2.0},     # 缺 holder 名
        {"period": period(90), "holder": "己", "htype": "基金", "ratio": "5.5%"},
    ]
    out = cc.correct_chip_distribution(mk_base(), holders=dirty)
    ck(out.get("ok") is True, "脏数据不炸，仍返回 ok=True")
    ck(len(out["warnings"]) > 0, "脏数据记 warning")
    ck(any("ratio" in w for w in out["warnings"]), "warning 点名 ratio 问题")
    ck(any("越界" in w for w in out["warnings"]), "越界 ratio 有 warning")
    # 有效行只剩：己 5.5（字符串百分号）、戊 4.0（缺报告期）、缺名 2.0
    ck(abs(out["institutional_lock_pct"] - (5.5 + 4.0 + 2.0)) < 1e-6,
       "脏行被剔除，有效行照常求和")
    # 字符串数字能转 float
    only_str = cc.correct_chip_distribution(
        mk_base(), holders=[{"period": period(90), "holder": "A", "htype": "基金",
                             "ratio": "6.11"}])
    ck(abs(only_str["institutional_lock_pct"] - 6.11) < 1e-6,
       "字符串 ratio 能安全转 float")
    # 同一 holder 同一报告期重复行要去重
    dup = cc.correct_chip_distribution(mk_base(), holders=[
        {"period": period(90), "holder": "A", "htype": "基金", "ratio": 5.0},
        {"period": period(90), "holder": "A", "htype": "基金", "ratio": 5.0},
    ])
    ck(abs(dup["institutional_lock_pct"] - 5.0) < 1e-6,
       "同一 holder 同期重复行只算一次")
    ck(any("去重" in w for w in dup["warnings"]), "重复行记 warning")


# ---------------- 模型输出不可用 ----------------

def test_bad_base():
    out = cc.correct_chip_distribution({})
    ck(out.get("ok") is False, "base 为空 → ok=False")
    ck(bool(out.get("error")), "base 为空 → 给出 error")
    out2 = cc.correct_chip_distribution({"ok": False, "error": "样本不足"})
    ck(out2.get("ok") is False, "base ok=False → ok=False")
    ck("样本不足" in (out2.get("error") or ""), "base ok=False → error 带原因")
    out3 = cc.correct_chip_distribution(None)
    ck(out3.get("ok") is False, "base 为 None → ok=False")
    ck(out3.get("institutional_lock_pct") is None, "失败路径字段仍是 None")
    ck(isinstance(out3.get("notes"), list), "失败路径也有 notes")


# ---------------- 对照口径 ----------------

def test_comparison():
    base = mk_base()
    out = cc.correct_chip_distribution(base, holders=mk_holders(),
                                       holder_counts=mk_counts())
    comp = out["comparison"]
    ck("model" in comp and "corrected" in comp and "diff" in comp,
       "对照口径 model/corrected/diff 同时存在")
    ck(comp["model"]["profit_ratio"] == base["profit_ratio"],
       "对照口径 model 侧带模型的获利比例")
    ck(comp["model"]["avg_cost"] == base["avg_cost"], "对照口径 model 侧带平均成本")
    ck(comp["model"]["cost_90"] == base["cost_90"], "对照口径 model 侧带成本区间")
    ck(comp["model"]["concentration_90"] == base["concentration_90"],
       "对照口径 model 侧带集中度")
    ck(comp["corrected"]["avg_cost"] is not None, "对照口径 corrected 侧带平均成本")
    ck(comp["corrected"]["cost_90"] is not None, "对照口径 corrected 侧带成本区间")
    ck(comp["corrected"]["institutional_lock_pct"] is not None,
       "对照口径 corrected 侧带机构锁仓比例")
    ck(comp["diff"]["avg_cost"] is not None, "对照口径 diff 侧带平均成本差")
    ck(abs(comp["diff"]["cost_90_high"]) > 1e-9, "diff 侧上沿确实动了")


# ---------------- 入参不被修改 ----------------

def test_base_not_modified():
    base = mk_base()
    before = deepcopy(base)
    holders = mk_holders()
    holders_before = deepcopy(holders)
    counts = mk_counts()
    counts_before = deepcopy(counts)
    out = cc.correct_chip_distribution(base, holders=holders, holder_counts=counts)
    ck(base == before, "调用后 base 字典内容不变")
    ck(holders == holders_before, "调用后 holders 列表内容不变")
    ck(counts == counts_before, "调用后 holder_counts 列表内容不变")
    ck(out["ok"] is True, "不改入参也能正常出结果")


# ---------------- 源码契约 ----------------

def test_source_contract():
    """模块不得依赖 app / 数据库 / 网络：源码级断言。"""
    src = (Path(__file__).resolve().parent / "chip_correction.py").read_text(
        encoding="utf-8")
    for bad in ("import app", "psycopg2", "requests", "socket", "urlopen"):
        ck(bad not in src, "不出现 %s（纯计算层）" % bad)


def main():
    print("== chip_correction 离线测试 ==")
    for fn in (test_no_holders, test_no_holder_counts, test_institutional_pct,
               test_pressure_direction_and_formula, test_holder_counts,
               test_dirty_data, test_bad_base, test_comparison,
               test_base_not_modified, test_source_contract):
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
