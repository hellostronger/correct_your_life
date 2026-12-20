# -*- coding: utf-8 -*-
"""earnings_sync 常备龙头清单离线测试（2026-12-14）。

覆盖：不依赖持仓也出龙头排期 / 与持仓映射龙头同 ticker 时不重复 / 不多发请求 /
unmatched 不把常备清单算进去 / stats.leader 计数。全部用假 fetcher，不联网、不写文件。
"""
import copy
from datetime import date, datetime, timedelta

import earnings_sync as es

PASS = 0
FAIL = 0


def ck(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL {name} {extra}")


class Env:
    """替换文件后端 + 假 fetcher 的沙箱。"""

    def __init__(self, items=None, today=date(2026, 12, 14), days=4,
                 us_rows=None, cn_rows=None, us_boom=False):
        self.today = today
        self.days = days
        self.stored = {}
        self.us_calls = []
        self.cn_calls = []
        self._us_rows = us_rows if us_rows is not None else {
            "2026-12-14": [{"symbol": "ORCL", "time": "time-after-hours",
                            "fiscalQuarterEnding": "Nov/2026"}],
            "2026-12-17": [{"symbol": "MU", "time": "time-after-hours",
                            "fiscalQuarterEnding": "Nov/2026"}],
        }
        self._cn_rows = cn_rows if cn_rows is not None else [
            {"股票代码": "600519", "股票简称": "贵州茅台", "首次预约时间": "2026-12-20"},
        ]
        self._us_boom = us_boom
        self._orig = {}
        self.items = items or {}

    def __enter__(self):
        mod = es
        self._orig = {k: getattr(mod, k) for k in
                      ("_load_sync", "_write_sync", "_load_map", "_write_map")}
        mod._load_sync = lambda path=None: copy.deepcopy(self.stored)
        mod._write_sync = lambda payload, path=None: self.stored.update(copy.deepcopy(payload))
        mod._load_map = lambda path=None: {"built_at": datetime.now().isoformat(),
                                          "items": copy.deepcopy(self.items)}
        mod._write_map = lambda payload, path=None: None
        return self

    def __exit__(self, *a):
        for k, v in self._orig.items():
            setattr(es, k, v)

    def fetch_us(self, day, session=None):
        self.us_calls.append(day.isoformat())
        if self._us_boom:
            raise RuntimeError("nasdaq down")
        rows = copy.deepcopy(self._us_rows.get(day.isoformat()) or [])
        rows.append({"symbol": "ZZZZ", "time": "time-pre-market"})   # 非龙头，应被过滤
        return rows

    def fetch_cn(self, qe):
        self.cn_calls.append(qe.isoformat())
        return copy.deepcopy(self._cn_rows)

    def run(self, positions=None, **kw):
        return es._sync_impl(positions=positions, days=self.days,
                             cn_fetch_fn=self.fetch_cn, us_fetch_fn=self.fetch_us,
                             today=self.today, **kw)


def by_code(events):
    return {(e.get("code") or ""): e for e in events}


# ---- 1) 无持仓也记常备龙头（本次需求的核心） ----
with Env() as env:
    res = env.run(positions=[])
    ev = by_code(env.stored.get("events") or [])
    ck("无持仓同步成功", res.get("ok") is True, res)
    ck("ORCL 进日历", "earn:us:ORCL" in ev, list(ev))
    ck("MU 进日历", "earn:us:MU" in ev, list(ev))
    ck("MU 日期正确", (ev.get("earn:us:MU") or {}).get("date") == "2026-12-17", ev.get("earn:us:MU"))
    mu = ev.get("earn:us:MU") or {}
    ck("MU 标题带主题", "存储芯片龙头" in (mu.get("title") or ""), mu.get("title"))
    ck("MU 备注标常备清单", "常备龙头清单" in (mu.get("note") or ""), mu.get("note"))
    ck("MU 展示中文名", "美光" in (mu.get("title") or ""), mu.get("title"))
    ck("非龙头被过滤", not any("ZZZZ" in c for c in ev), list(ev))
    ck("A股常备龙头进日历", "earn:cn:600519" in ev, list(ev))
    ck("A股常备标题带主题", "白酒龙头" in ((ev.get("earn:cn:600519") or {}).get("title") or ""),
       (ev.get("earn:cn:600519") or {}).get("title"))
    ck("stats.leader 计数 > 0", (env.stored.get("stats") or {}).get("leader", 0) >= 3,
       env.stored.get("stats"))
    ck("unmatched 不报常备龙头", (env.stored.get("unmatched") or []) == [],
       (env.stored.get("unmatched") or [])[:5])

# ---- 2) 请求次数不因清单变大而增加 ----
with Env() as env:
    env.run(positions=[])
    weekdays = sum(1 for i in range(env.days + 1)
                   if (env.today + timedelta(days=i)).weekday() < 5)
    ck("美股请求数=窗口工作日数", len(env.us_calls) == weekdays,
       (len(env.us_calls), weekdays))
    ck("A股请求数=期次数", len(env.cn_calls) == 3, env.cn_calls)

# ---- 3) 持仓映射的龙头优先（同一 ticker 不重复、口径仍是「与持仓同板块」） ----
items = {"000001": {"sector": "银行", "cn_leader": {"code": "600036", "name": "招商银行"},
                    "us_leader": {"ticker": "JPM", "name": "摩根大通"}}}
cn_rows = [
    {"股票代码": "000001", "股票简称": "平安银行", "首次预约时间": "2026-12-18"},
    {"股票代码": "600036", "股票简称": "招商银行", "首次预约时间": "2026-12-19"},
]
with Env(items=items, cn_rows=cn_rows,
         us_rows={"2026-12-15": [{"symbol": "JPM", "time": "time-pre-market"}]}) as env:
    env.run(positions=[{"code": "000001", "name": "平安银行"}])
    ev = env.stored.get("events") or []
    jpm = [e for e in ev if e.get("code") == "earn:us:JPM"]
    ck("JPM 只有一条", len(jpm) == 1, jpm)
    ck("JPM 走持仓口径", "常备龙头清单" not in ((jpm[0].get("note") or "") if jpm else "x"),
       jpm[0].get("note") if jpm else "")
    ck("持仓龙头标题含板块", "银行龙头" in ((jpm[0].get("title") or "") if jpm else ""),
       jpm[0].get("title") if jpm else "")
    evd = by_code(ev)
    ck("持仓 A股仍记（own）", "earn:own:000001" in evd, [e.get("code") for e in ev])
    ck("板块 A股龙头仍记（cn）", "earn:cn:600036" in evd, [e.get("code") for e in ev])
    ck("板块龙头走持仓口径", "与你的持仓同板块" in ((evd.get("earn:cn:600036") or {}).get("note") or ""),
       (evd.get("earn:cn:600036") or {}).get("note"))

# ---- 4) 美股全失败仍沿用旧缓存、不当成 0 条 ----
with Env() as env:
    env.stored = {"synced_at": "2026-12-13T10:00:00", "events": [
        {"date": "2026-12-17", "code": "earn:us:MU", "title": "美光 财报（存储芯片龙头）",
         "time": "", "market": "us", "level": "mid", "note": "常备龙头清单", "source": "earnings_sync"}],
        "window": ["2026-12-13", "2027-02-11"], "stats": {}, "warn": "", "unmatched": []}
    env._us_boom = True
    env.run(positions=[])
    ck("全失败沿用旧缓存", any(e.get("code") == "earn:us:MU"
                              for e in (env.stored.get("events") or [])),
       env.stored.get("events"))
    ck("全失败有 warn", "美股财报日历全部抓取失败" in ((env.stored.get("warn") or "")),
       env.stored.get("warn"))

print(f"earnings_leader_test: {PASS} passed, {FAIL} failed")
raise SystemExit(1 if FAIL else 0)