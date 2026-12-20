# -*- coding: utf-8 -*-
"""share_capital.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：F10 行归一化、总股本/流通股本提取、总市值÷现价反推股本、换手率反推
（对照口径）、目标市值→股价的两个口径与偏差、交叉校验、脏数据与缺数据路径。

跑法：cd stock-advisor && python share_capital_test.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import share_capital as sc

N = 0
FAILS = []

# 真实数据（2026-12-20 实测）：东财港股 F10 智谱 + 腾讯行情
F10_ROWS = [
    {"REPORT_DATE": "2026-06-30 00:00:00", "REPORT_TYPE": "2026年中报",
     "OPERATE_INCOME": 953892000, "OPERATE_INCOME_SQ": 190877000,
     "OPERATE_INCOME_YOY": 399.7417184889,
     "ISSUED_COMMON_SHARES": 487588090, "HK_COMMON_SHARES": 263059605,
     "CURRENCY": "HKD"},
    {"REPORT_DATE": "2025-12-31 00:00:00", "REPORT_TYPE": "2025年年报",
     "OPERATE_INCOME": 724334000, "OPERATE_INCOME_SQ": 312414000,
     "ISSUED_COMMON_SHARES": 487588090, "HK_COMMON_SHARES": 263059605,
     "CURRENCY": "HKD"},
]
QUOTE = {"price": 510.0, "market_cap": 2486.6993, "currency": "HKD",
         "updated_at": "2026-12-18 16:08:51"}


def ck(cond, label):
    global N
    N += 1
    if cond:
        print("  ok %d: %s" % (N, label))
    else:
        FAILS.append(label)
        print("  FAIL %d: %s" % (N, label))


# ---------------- 归一化 ----------------

def test_parse_f10():
    ps = sc.parse_f10(F10_ROWS)
    ck(len(ps) == 2, "两行都解析出来")
    ck(ps[0]["report_date"] == "2026-06-30", "按报告期倒序")
    ck(ps[0]["revenue"] == 953892000, "累计营收取到")
    ck(ps[0]["issued_shares"] == 487588090, "总股本取到")
    ck(ps[0]["hk_shares"] == 263059605, "流通股本取到")
    ck(ps[0]["currency"] == "HKD", "币种透传")
    dirty = sc.parse_f10([None, "x", {}, {"REPORT_DATE": "2026-01-01",
                                          "OPERATE_INCOME": "-"},
                          {"REPORT_DATE": "2026-01-01", "OPERATE_INCOME": "abc"}])
    ck(len(dirty) == 2, "坏行只留有日期的行：%s" % dirty)
    ck(dirty[0]["revenue"] is None, "'-' 不转成 0")
    ck(sc.parse_f10([]) == [], "空输入不炸")


def test_latest_with_field():
    ps = sc.parse_f10(F10_ROWS)
    r = sc.latest_with_field(ps, "issued_shares")
    ck(r["value"] == 487588090, "取最近一期的总股本")
    ck(r["report_date"] == "2026-06-30", "带报告期")
    miss = sc.latest_with_field(ps, "nonexistent")
    ck(miss["value"] is None, "没有该字段时返回 None")


# ---------------- 换算 ----------------

def test_implied_and_price():
    mcap = 2486.6993 * 1e8
    sh = sc.implied_shares(mcap, 510.0)
    ck(sh is not None and abs(sh - 487588090) < 1e3, "总市值÷现价=总股本")
    ck(sc.implied_shares(None, 510.0) is None, "缺市值返回 None")
    ck(sc.implied_shares(mcap, 0) is None, "现价 0 返回 None")
    ck(sc.implied_shares(mcap, None) is None, "缺现价返回 None")
    # 腾讯市值只保留到「亿」的小数 4 位，反推值与 510.0 有 ~1e-5 的舍入差
    p = sc.price_for_mcap(mcap, 487588090)
    ck(p is not None and abs(p - 510.0) < 1e-3, "目标市值÷股本=股价")
    ck(sc.price_for_mcap(mcap, 0) is None, "股本 0 返回 None")
    ck(sc.price_for_mcap(mcap, None) is None, "缺股本返回 None")


def test_float_backout():
    bars = [{"volume": 1000.0, "turnover_rate": 0.01},
            {"volume": 2000.0, "turnover_rate": 0.02},
            {"volume": 3000.0, "turnover_rate": 0.03}]
    r = sc.float_backout(bars)
    ck(abs(r["value"] - 100000.0) < 1e-6, "成交量/换手率=100000 股")
    ck(r["samples"] == 3, "样本数对")
    ck("不是交易所登记数" in r["note"], "标明是对照口径")
    ck(sc.float_backout([])["value"] is None, "空输入返回 None")
    ck(sc.float_backout([{"volume": 1.0}])["value"] is None, "缺换手率返回 None")
    ck(sc.float_backout([{"volume": 1.0, "turnover_rate": 0.0}])["value"] is None,
       "换手率 0 不参与")


# ---------------- 报告 ----------------

def test_report_with_f10():
    r = sc.build_report(code="02513", name="智谱", quote=QUOTE,
                        f10_rows=F10_ROWS, target_mcap=2486.6993 * 1e8)
    ck(r["ok"] is True, "有 F10 数据时算出结果")
    ck(r["total_shares"] == 487588090, "总股本取登记数")
    ck(r["total_shares_source"] == "em_f10_issued_shares", "标明来源")
    ck(r["free_float_shares"] == 263059605, "流通股本取登记数")
    ck(abs(r["float_ratio_pct"] - 53.95) < 0.1, "流通占比 54%%：%s"
       % r["float_ratio_pct"])
    ck(abs(r["total_market_cap"] - 2486.6993 * 1e8) < 1.0, "总市值单位换算成元")
    ck(r["caliber"] == "total", "主口径是总股本")
    cc = [c for c in r["cross_check"] if c["field"] == "total_shares"]
    ck(cc and cc[0]["verdict"] == "一致",
       "登记总股本与总市值÷现价一致：%s" % (cc[0]["verdict"] if cc else None))


def test_target_price_two_calibers():
    mcap = 2486.6993 * 1e8
    r = sc.build_report(code="02513", quote=QUOTE, f10_rows=F10_ROWS,
                        target_mcap=mcap)
    t = r["target"]
    ck(t is not None, "给了目标市值就算出反推")
    ck(abs(t["price_by_total_shares"] - 510.0) < 1e-3,
       "总股本口径反推=510.0：%s" % t["price_by_total_shares"])
    ck(abs(t["price_by_float_shares"] - 945.30) < 0.05,
       "流通股本口径反推=945.30：%s" % t["price_by_float_shares"])
    ck(abs(t["gap_pct"] - 85.3) < 0.3, "两个口径差 85.3%%：%s" % t["gap_pct"])
    ck(t["caliber_used"] == "total", "明示用的是总股本口径")
    ck(any("别拿它当目标价" in w for w in r["warnings"]),
       "流通口径偏乐观必须告警：%s" % r["warnings"])


def test_report_without_f10():
    r = sc.build_report(code="02513", quote=QUOTE, f10_rows=[])
    ck(r["total_shares"] is None, "没有 F10 就没有登记总股本")
    ck(r["implied_total_shares_from_mcap"] is not None, "但仍能反推一个数")
    ck(any("拿不到登记总股本" in w for w in r["warnings"]), "缺数据要说")
    ck(r["caliber"] == "total", "主口径仍是总股本")


def test_report_with_valuation_row():
    row = {"total_shares": 1250081601.0, "free_shares": 1250081601.0,
           "total_market_cap": 1573377704650.62,
           "circulating_market_cap": 1573377704650.62}
    r = sc.build_report(code="600519", quote={"price": 1258.62, "market_cap": 15733.78,
                                              "currency": "CNY"},
                        valuation_row=row)
    ck(r["total_shares_source"] == "valuation_db_total_shares", "A股走估值库")
    ck(r["total_shares"] == 1250081601.0, "A股总股本透传")
    ck(any(c["field"] == "total_market_cap" for c in r["cross_check"]),
       "行情市值与估值库市值做交叉校验")


def test_dirty_inputs():
    r = sc.build_report(code="", quote=None, f10_rows=None, valuation_row=None,
                        bars=None, target_mcap=None)
    ck(r["ok"] is False, "什么都没有时 ok=False")
    ck(r["total_shares"] is None and r["price"] is None, "不编数")
    ck(sc.build_report(code="1", quote={"price": "abc"},
                       f10_rows=[{"REPORT_DATE": "2026-01-01"}])["price"] is None,
       "现价是字符串数字时不当真")


def test_source_contract():
    """模块不得依赖 app / 数据库：源码级断言（取数只允许 urllib）。"""
    src = (Path(__file__).resolve().parent / "share_capital.py").read_text(
        encoding="utf-8")
    for bad in ("import app", "psycopg2", "requests"):
        ck(bad not in src, "不出现 %s" % bad)


def main():
    print("== share_capital 离线测试 ==")
    for fn in (test_parse_f10, test_latest_with_field, test_implied_and_price,
               test_float_backout, test_report_with_f10,
               test_target_price_two_calibers, test_report_without_f10,
               test_report_with_valuation_row, test_dirty_inputs,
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
