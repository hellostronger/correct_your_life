"""国内外重大事件白名单离线测试（2026-12-14 用户「国内外重大事情都要记录」）。

不联网：用 2026-12-14 实测到的百度日历真实事件名当样本，验证
- 国内数据（社零/工业增加值/M2/社融/PMI/CPI/进出口）能进日历
- 国外数据（美国 CPI/零售/ISM/PCE/GDP，欧元区/日本 CPI）能进日历
- 噪音（上期所仓单、黄金持仓、API 库存、国债竞拍、用电量）一条都不进
- 同一系列的年率/月率分项合并成 1 条，不刷屏
- FOMC 议息会议按年生成，战略会议单独标注
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import econ_calendar as EC  # noqa: E402

PASS = 0
FAIL = 0


def ck(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL:", label)


def rows(*names):
    """把事件名包成百度日历的行（地区从事件名前缀取）。"""
    out = []
    for n in names:
        region = "中国" if n.startswith("中国") else (
            "美国" if n.startswith("美国") else (
                "欧元区" if n.startswith("欧元区") else (
                    "日本" if n.startswith("日本") else "其他")))
        out.append({"地区": region, "事件": n, "时间": "10:00", "重要性": 2})
    return out


D = date(2026, 12, 15)

# ---------------- 1. 国内数据 ----------------
ev = EC._major_events_for_day(D, rows(
    "中国11月社会消费品零售总额年率(%)",
    "中国11月社会消费品零售总额月率(%)",
    "中国11月规模以上工业增加值年率-单月(%)",
    "中国11月城镇固定资产投资年率-年初至今(%)",
    "中国11月城镇调查失业率(%)",
))
codes = sorted(e["code"] for e in ev)
ck(codes == ["cn_fai", "cn_iva", "cn_retail", "cn_unemp"], "国内四条主要数据都进来了: %s" % codes)
ck(len([e for e in ev if e["code"] == "cn_retail"]) == 1, "社零年率+月率合并成 1 条")
ck(any("社会消费品零售" in e["title"] for e in ev), "标题是「中国11月社会消费品零售总额」")
ck(all(e["date"] == "2026-12-15" for e in ev), "日期正确")

# ---------------- 2. 金融数据 + PMI + 进出口 ----------------
ev = EC._major_events_for_day(D, rows(
    "中国11月M2货币供应年率(%)",
    "中国11月社会融资规模-年初至今(亿元)",
    "中国11月新增人民币贷款-年初至今(亿元)",
    "中国12月官方制造业PMI",
    "中国12月官方非制造业PMI",
    "中国12月官方综合PMI",
    "中国12月出口年率-美元计价(%)",
    "中国12月进口年率-美元计价(%)",
))
codes = {e["code"] for e in ev}
ck({"cn_m2", "cn_tsf", "cn_loan", "cn_pmi_official", "cn_trade"} <= codes,
   "金融数据/PMI/进出口都覆盖: %s" % sorted(codes))
ck(len([e for e in ev if e["code"] == "cn_pmi_official"]) == 1, "PMI 三个分项合并成 1 条")

# ---------------- 3. 国外数据 ----------------
ev = EC._major_events_for_day(D, rows(
    "美国11月CPI年率-未季调(%)",
    "美国11月CPI月率-季调后(%)",
    "美国11月零售销售年率(%)",
    "美国11月ISM制造业PMI",
    "美国11月PCE物价指数年率(%)",
    "美国第三季度GDP",
))
codes = {e["code"] for e in ev}
ck({"cpi_us", "us_retail", "us_ism", "us_pce", "us_gdp"} <= codes,
   "美国主要数据都覆盖: %s" % sorted(codes))
ck(len([e for e in ev if e["code"] == "cpi_us"]) == 1, "美国 CPI 年率+月率合并成 1 条")
ck(any(e["market"] == "us" for e in ev), "美国事件 market=us")
ck(any("第三季度" in e["title"] for e in ev), "GDP 季度标题正确")

ev = EC._major_events_for_day(D, rows(
    "欧元区11月CPI年率初值(%)",
    "日本11月全国CPI年率(%)",
))
ck({e["code"] for e in ev} == {"eu_cpi", "jp_cpi"}, "欧元区/日本 CPI 覆盖")

# ---------------- 4. 噪音必须一条不剩 ----------------
ev = EC._major_events_for_day(D, rows(
    "中国12月15日上期所每日仓单变动-原油(桶)",
    "中国12月15日上期所每日仓单变动-铜(吨)",
    "美国12月14日SPDR黄金持仓-每日更新(吨)",
    "美国截至12月11日当周API原油库存变动(万桶)",
    "美国12月14日3个月期国债竞拍-中标利率(%)",
    "中国11月全社会用电量年率-每月(%)",
    "中国1-11月全国发电装机容量-年初至今(万千瓦)",
    "中国11月商业银行结售汇-银行代客(亿元人民币)",
    "美国11月工业产能利用率:季调(%)",
))
ck(ev == [], "噪音全部被挡掉（实际 %d 条: %s）" % (len(ev), [e["code"] for e in ev]))

# ---------------- 5. 中国 CPI 仍产出 cpi_cn（兼容旧 code） ----------------
ev = EC._major_events_for_day(D, rows("中国12月CPI年率(%)", "中国12月CPI月率(%)"))
ck([e["code"] for e in ev] == ["cpi_cn"], "中国 CPI 仍是 cpi_cn 单个 code")

# ---------------- 6. FOMC ----------------
auto27 = EC.yearly_events(2027)
fomc = [e for e in auto27 if e["code"] == "fomc"]
ck(len(fomc) == 8, "2027 年 FOMC 生成 8 场（实际 %d）" % len(fomc))
ck(all(e["level"] == "high" and e["market"] == "us" for e in fomc), "FOMC 都是 high/us")
strat = [e for e in fomc if "战略会议" in e["title"]]
ck(len(strat) == 1 and strat[0]["date"] == "2027-10-27", "10/27 战略会议单独标注")
ck(all(e["date"] >= date.today().isoformat() for e in fomc), "已过去的 FOMC 不再出现在日历里")

# ---------------- 7. 白名单自检 ----------------
ck(all(len(r) == 6 for r in EC.MAJOR_EVENT_RULES), "每条规则都是 6 元组")
ck(len({r[1] for r in EC.MAJOR_EVENT_RULES}) == len(EC.MAJOR_EVENT_RULES), "code 无重复")

print("econ_calendar_major_test: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
