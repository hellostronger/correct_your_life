# -*- coding: utf-8 -*-
"""事件日历的离线回归测试（不连库、不联网）。

守的是什么：
  1) 种子里每条事件都有**原链接**和**原发稿时刻原文**（用户要求「保留原链接」）；
  2) 四种口径只用白名单里的值（发布/开源/权重可下载/仓库上线/API上线/纳入指数/报道）；
  3) `event_time` 拿不准就必须是 None（不编时刻），且它不能落在 event_date 之外；
  4) 反应日的数字自洽：超额 = 当日 - 基准；
  5) 已更正的三个时刻不许被改回去（防回归）。

跑法：python event_calendar_test.py
"""
from __future__ import annotations

import io
import pathlib
import sys
from datetime import datetime

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import event_calendar as EC  # noqa: E402

FAILS: list[str] = []
OK = 0


def check(cond, msg):
    global OK
    if cond:
        OK += 1
    else:
        FAILS.append(msg)


def main() -> int:
    rows = EC.load_seed()
    check(len(rows) >= 10, "种子事件太少：%d" % len(rows))

    seen = set()
    for r in rows:
        key = (r.get("event_key"), r.get("code"))
        tag = "%s/%s" % key
        check(key not in seen, "重复的 (event_key, code)：%s" % tag)
        seen.add(key)
        check(bool(r.get("event_key")), "缺 event_key：%s" % tag)
        check(bool(r.get("code")), "缺 code：%s" % tag)
        check(r.get("event_type") in EC.EVENT_TYPES,
              "event_type 不在白名单：%s -> %r" % (tag, r.get("event_type")))
        check(r.get("impact") in EC.IMPACTS,
              "impact 不在白名单：%s -> %r" % (tag, r.get("impact")))
        check(bool(r.get("event_date")), "缺 event_date：%s" % tag)
        check(bool(r.get("source_url")), "**缺原链接**：%s" % tag)
        check(bool(r.get("publish_raw")), "缺原发稿时刻原文：%s" % tag)
        check(bool(r.get("time_source")), "缺时刻来源说明：%s" % tag)
        et = r.get("event_time")
        if et:
            dt = datetime.fromisoformat(str(et))
            check(dt.date().isoformat() == str(r.get("event_date")),
                  "event_time 与 event_date 不同日：%s -> %s" % (tag, et))
        chg = r.get("change_pct")
        exc = r.get("excess_pct")
        ben = r.get("benchmark_pct")
        if chg is not None and exc is not None and ben is not None:
            check(abs((float(chg) - float(ben)) - float(exc)) < 0.02,
                  "超额不自洽：%s 当日%s 基准%s 超额%s" % (tag, chg, ben, exc))

    by = {(r.get("event_key"), r.get("code")): r for r in rows}
    # 已更正的三个时刻（防回归）
    check(by[("M3.1_FLASH_OPEN", "00100")]["event_time"] == "2026-10-23T10:50:00+08:00",
          "M3.1 Flash 开源时刻应是中证网的 10:50")
    check(by[("GLM54_RELEASE", "02513")]["event_time"] == "2026-11-23T12:49:30+08:00",
          "GLM-5.4 发布时刻应是 IT之家的 12:49:30")
    check(by[("GLM54_WEIGHTS", "02513")]["event_time"] == "2026-12-23T19:21:22+08:00",
          "GLM-5.4 权重落地应是首个 commit 的 19:21:22")
    check(by[("H3IMAGE_RELEASE_NEWS", "00100")]["event_time"] == "2026-11-10T23:16:55+08:00",
          "界面新闻那篇应是 23:16:55")
    # 拿不到精确时刻的必须是 None（不编时刻）
    for k in (("NDX100_INCLUSION", "00100"), ("NDX100_INCLUSION", "02513"),
              ("M4_RELEASE", "00100"), ("GLM52_RELEASE_OPEN", "02513")):
        check(by[k]["event_time"] is None, "%s 的时刻未知，应为 None" % (k,))

    print("事件日历离线测试：%d 项通过 / %d 项失败" % (OK, len(FAILS)))
    for f in FAILS:
        print("  ✗ " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
