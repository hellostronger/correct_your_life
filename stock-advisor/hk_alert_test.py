# -*- coding: utf-8 -*-
"""港股解禁并入首页告警的回归测试（2026-11-24）。

红线：只并 ipo_lockup（股东锁定期满 = 真解禁），
     绝不并 issuer_pledge（发行人承诺不发新股）——用户 2026-10-12 明确要求。
"""
import json
import tempfile
from datetime import date, timedelta
from pathlib import Path

import app

N = 0
FAILS = []


def ck(cond, msg):
    global N
    N += 1
    if not cond:
        FAILS.append(msg)


TODAY = date.today()
FUTURE = (TODAY + timedelta(days=30)).isoformat()
PAST = (TODAY - timedelta(days=1)).isoformat()
FAR = (TODAY + timedelta(days=400)).isoformat()


def lockup(day, shares=100000000, pct=30.0, amount=1.04e9, party="所有現有股東"):
    return {"unlock_date": day, "amount_shares": shares, "amount_pct": pct,
            "amount": amount, "party": party, "type": "ipo_lockup",
            "quote": "測試引用", "_title": "測試公告"}


# ---- A. 转换规则 ----
items = [{
    "code": "00100", "name": "MINIMAX",
    "ipo_lockup": [lockup(FUTURE)],
    # 发行人承诺也要有 unlock_date，专门验证它不会被误并进来
    "issuer_pledge": [dict(lockup(FUTURE), type="issuer_pledge", party="本公司")],
}]
r = app.hk_lockup_to_events(items, 183)
ck(len(r) == 1, f"A1 只取1条ipo_lockup，实际{len(r)}")
ck(r and r[0]["type"] == "lift" and r[0]["market"] == "hk", "A2 事件字段映射")
ck(r and r[0]["source"] == "hk_scan", "A3 来源标记")
ck(r and "2.06%" not in (r[0].get("shares_txt") or ""), "A4 股数格式走fmt_shares")
ck(r and "10.4亿港元" in (r[0].get("cap_txt") or ""), "A5 金额标港元")
ck(r and "按现价估算" in (r[0].get("cap_txt") or ""), "A6 金额标估算")
ck(r and "港交所公告解析" in r[0]["detail"], "A7 detail标来源")
ck(r and r[0].get("quote") == "測試引用", "A8 公告引用透出供title核对")

# ---- B. 日期窗口与缺字段 ----
edge = [
    {"code": "00001", "ipo_lockup": [lockup(PAST)]},
    {"code": "00002", "ipo_lockup": [lockup(FAR)]},
    {"code": "00003", "ipo_lockup": [lockup("")]},                       # 缺日期
    {"code": "00004", "ipo_lockup": [lockup(FUTURE, shares=None, pct=None, amount=None)]},
    {"code": "00005", "ipo_lockup": []},                                 # 空
]
r2 = app.hk_lockup_to_events(edge, 183)
ck(len(r2) == 1, f"B1 仅窗口内且有日期的1条，实际{len(r2)}")
ck(r2 and r2[0]["code"] == "00004", "B2 缺股数/金额的条款仍可显示（不编0）")
ck(r2 and r2[0]["shares_txt"] == "" and r2[0]["cap_txt"] == "", "B3 缺值不编造")

# ---- C. 多条款排序 ----
multi = [{"code": "00006", "ipo_lockup": [
    lockup((TODAY + timedelta(days=60)).isoformat()),
    lockup((TODAY + timedelta(days=10)).isoformat()),
]}]
r3 = app.hk_lockup_to_events(multi, 183)
ck(len(r3) == 2 and r3[0]["event_date"] < r3[1]["event_date"], "C1 同票多条款按日期升序")

# ---- D. 真实文件：人工补录 + 自动镜像合并 ----
ev, err = app._load_hk_alert_events(183)
ck(err is None, f"D1 读真实文件无错误：{err}")
codes = {(e["code"], e["source"]) for e in ev}
ck(("02513", "hk_scan") in codes, f"D2 智谱自动扫描并入：{codes}")
ck(("00100", "manual_hkex") in codes, f"D3 MiniMax人工补录并入：{codes}")
ck(all(e["event_date"] == "2027-01-08" for e in ev), "D4 两条都是2027-01-08")
mm = next((e for e in ev if e["code"] == "00100"), None)
ck(mm and "0.91亿股" in mm["shares_txt"], "D5 MiniMax股数显示")
ck(mm and "港交所" in mm["detail"], "D6 MiniMax标注公告来源")
ck(all(e["market"] == "hk" for e in ev), "D7 全部标港股，前端可打标")

# ---- E. 去重与临时文件异常兜底 ----
with tempfile.TemporaryDirectory() as td:
    p = Path(td)
    manual = p / "manual.json"
    mirror = p / "mirror.json"
    manual.write_text(json.dumps({"events": [
        {"code": "00100", "event_date": FUTURE, "type": "lift", "market": "hk",
         "source": "manual_hkex", "detail": "人工"},
        {"code": "00100", "event_date": FUTURE, "type": "lift", "market": "hk",
         "source": "manual_hkex", "detail": "重复"},
    ]}, ensure_ascii=False), encoding="utf-8")
    mirror.write_text(json.dumps({"items": [
        {"code": "00100", "ipo_lockup": [lockup(FUTURE)]},
        {"code": "00100", "ipo_lockup": [lockup(FUTURE)]},   # 同日同票重复
    ]}, ensure_ascii=False), encoding="utf-8")
    old_m, old_r = app.HK_MANUAL_EVENTS, app.HK_ALERT_MIRROR
    app.HK_MANUAL_EVENTS, app.HK_ALERT_MIRROR = manual, mirror
    try:
        ded, e2 = app._load_hk_alert_events(183)
        ck(len(ded) == 1, f"E1 同票同日同类型去重后1条，实际{len(ded)}")
        ck(ded and ded[0]["source"] == "manual_hkex", "E2 人工补录优先于扫描")
        # 一个文件坏掉不影响另一个
        mirror.write_text("{bad json", encoding="utf-8")
        partial, e3 = app._load_hk_alert_events(183)
        ck(len(partial) == 1 and "mirror.json" in (e3 or ""), "E3 镜像坏不影响人工事件")
    finally:
        app.HK_MANUAL_EVENTS, app.HK_ALERT_MIRROR = old_m, old_r

print(f"\n===== hk_alert_test: {N - len(FAILS)}/{N} =====")
for f in FAILS:
    print("FAIL:", f)
sys_exit = 1 if FAILS else 0
raise SystemExit(sys_exit)
