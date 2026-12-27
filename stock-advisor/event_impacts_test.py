"""事件影响面（sa_event_impacts）离线测试（2026-12-27 用户「字段长度有问题就调字段设计」）。

不联网、不连库：
- `econ_calendar` 是纯逻辑模块，可以直接 import；
- `app.py` **绝不能 import**（import 会连库、起后台线程），只能按源码边界断言。

覆盖：
- _impacts_by_event：按 event_key 分组 + 「利空优先」排序
- load_manual 新库路径：读 event_key/market/level 并挂上 impacts
- load_manual 老库回退：列不存在时按旧行为返回 cn/mid、无 impacts
- IMPACTS_DDL：唯一约束 + 索引（幂等 upsert 的前提）
- app.py 源码：长度上限已放宽、event_key/market/level 字段已加、端点已开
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


class FakeCursor:
    """按 SQL 内容分派的假游标。fail_first=True 时第一次 execute 抛错（模拟老库）。"""

    def __init__(self, main_rows=None, impact_rows=None, fail_first=False,
                 fail_impacts=False):
        self.main_rows = main_rows or []
        self.impact_rows = impact_rows or []
        self.fail_first = fail_first
        self.fail_impacts = fail_impacts
        self.n = 0
        self.rows = []
        self.queries = []

    def execute(self, sql, params=None):
        self.n += 1
        self.queries.append(sql)
        if self.fail_first and self.n == 1:
            raise RuntimeError('column "event_key" does not exist')
        if self.fail_impacts and "sa_event_impacts" in sql:
            raise RuntimeError("no such table: sa_event_impacts")
        self.rows = self.impact_rows if "sa_event_impacts" in sql else self.main_rows

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, cursor):
        self._c = cursor

    def cursor(self, **kw):
        return self._c


def main_row(**kw):
    base = {"id": 4, "event_date": date(2026, 12, 28), "time_hint": "随时待签",
            "title": "美国S.6088《2026年出口管制现代化法案》待总统签署",
            "note": "池内利空:智谱…", "event_key": "S.6088",
            "market": "us", "level": "high"}
    base.update(kw)
    return base


def impact_row(code, direction, horizon="short"):
    return {"event_key": "S.6088", "code": code, "name": code + "名",
            "direction": direction, "horizon": horizon, "reason": "依据"}


# ---------------- 1. _impacts_by_event 分组与排序 ----------------
cur = FakeCursor(impact_rows=[
    impact_row("588000", "pos", "mid"),
    impact_row("02513", "neg"),
    impact_row("01888", "neutral"),
])
cur.execute("SELECT * FROM sa_event_impacts")
got = EC._impacts_by_event(cur, ["S.6088", "", None])
ck(list(got.keys()) == ["S.6088"], "影响面按 event_key 分组")
seq = [x["code"] for x in got.get("S.6088", [])]
ck(seq == ["02513", "01888", "588000"], "影响面利空优先排序（neg→neutral→pos），实际=%s" % seq)
ck(len(got.get("S.6088", [])) == 3, "影响面条数正确")
ck(got["S.6088"][0].get("reason") == "依据", "影响面带判定依据字段")
ck(EC._impacts_by_event(cur, []) == {}, "空 key 列表返回空，不查库")
ck(EC._impacts_by_event(cur, [None, ""]) == {}, "None/空串 key 过滤掉")


# ---------------- 2. load_manual 新库路径 ----------------
cur2 = FakeCursor(
    main_rows=[main_row()],
    impact_rows=[impact_row("02513", "neg"), impact_row("588000", "pos", "mid")])
evs = EC.load_manual(FakeConn(cur2), "2026-12-01")
ck(len(evs) == 1, "load_manual 返回 1 条手动事件")
if evs:
    e = evs[0]
    ck(e["market"] == "us", "手动事件 market 从库里读，不再硬编码 cn，实际=%s" % e["market"])
    ck(e["level"] == "high", "手动事件 level 从库里读，不再硬编码 mid，实际=%s" % e["level"])
    ck(e["event_key"] == "S.6088", "手动事件带 event_key")
    ck(len(e["impacts"]) == 2, "手动事件挂上影响面 2 条")
    ck([x["code"] for x in e["impacts"]] == ["02513", "588000"], "影响面利空优先")
    ck(e["source"] == "manual", "source 仍是 manual")


# ---------------- 3. load_manual 老库回退 ----------------
cur3 = FakeCursor(main_rows=[main_row(event_key="", market="cn", level="mid")],
                  fail_first=True)
evs3 = EC.load_manual(FakeConn(cur3), "2026-12-01")
ck(len(evs3) == 1, "老库回退仍返回事件")
if evs3:
    e3 = evs3[0]
    ck(e3["market"] == "cn", "老库回退 market=cn")
    ck(e3["level"] == "mid", "老库回退 level=mid")
    ck(e3["impacts"] == [], "老库回退 impacts 为空，不炸")
    ck(e3["event_key"] == "", "老库回退 event_key 为空串")


# ---------------- 4. 影响面读取失败不拖垮日历 ----------------
# 只让影响面那条查询失败（主查询正常）—— 老库没建 sa_event_impacts 时的真实情形。
cur4 = FakeCursor(main_rows=[main_row()], fail_impacts=True)
evs4 = EC.load_manual(FakeConn(cur4), "2026-12-01")
ck(len(evs4) == 1, "影响面表缺失时手动事件仍返回")
ck(evs4[0]["impacts"] == [], "影响面表缺失时 impacts 为空，不炸")
ck(evs4[0]["market"] == "us", "影响面表缺失不影响 market/level 读取")


# ---------------- 5. DDL ----------------
ddl = EC.IMPACTS_DDL
ck("CREATE TABLE IF NOT EXISTS sa_event_impacts" in ddl, "DDL 建 sa_event_impacts")
ck("UNIQUE (event_key, code)" in ddl, "DDL 有 (event_key, code) 唯一约束（幂等 upsert 前提）")
ck("idx_sa_event_impacts_code" in ddl, "DDL 有 code 索引")
ck("idx_sa_event_impacts_event" in ddl, "DDL 有 event_key 索引")
ck("reason" in ddl and "TEXT" in ddl, "reason 用 TEXT（判定依据不设长度上限）")
ck("horizon" in ddl, "DDL 有 horizon 期限字段")


# ---------------- 6. _iso：date / datetime 归一（生产 500 的根因） ----------------
import datetime as _dt
ck(EC._iso(date(2026, 12, 28)) == "2026-12-28", "_iso 处理纯 date")
ck(EC._iso(_dt.datetime(2026, 12, 28, 18, 30, 5)) == "2026-12-28T18:30:05",
   "_iso 处理 datetime（带 timespec）")
ck(EC._iso(None) is None, "_iso 处理 None")
try:
    EC._iso(date(2026, 12, 28)).__class__
    bad = False
except Exception:
    bad = True
ck(not bad, "_iso 不抛异常")
ck("date.isoformat" not in open(BASE / "app.py", encoding="utf-8").read(),
   "app.py 不再直接用带 timespec 的 isoformat（date 会 TypeError）")


# ---------------- 7. app.py 源码级断言（不 import app） ----------------
src = (BASE / "app.py").read_text(encoding="utf-8")
ck(src.count("max_length=2000") >= 4, "app.py 长度上限已放宽到 2000（3 个关键词字段 + note）")
ck('max_length=255' not in src.split("class StockIn")[1].split("def _split_keywords")[0],
   "StockIn 里不再有 255 上限")
ck("/api/event-impacts" in src, "app.py 开了 /api/event-impacts 端点")
ck("ON CONFLICT (event_key, code) DO UPDATE" in src, "影响面写入走幂等 upsert")
ck("event_key: str = Field(default=\"\", max_length=64" in src, "CalendarEventIn 有 event_key 字段")
ck('market: str = Field(default="", max_length=8' in src, "CalendarEventIn 有 market 字段")
ck('level: str = Field(default="", max_length=8' in src, "CalendarEventIn 有 level 字段")
ck("_ec_mod.IMPACTS_DDL" in src, "init_db 带上影响面 DDL")


print()
print("=" * 60)
print("event_impacts_test: PASS %d / FAIL %d" % (PASS, FAIL))
print("=" * 60)
raise SystemExit(1 if FAIL else 0)
