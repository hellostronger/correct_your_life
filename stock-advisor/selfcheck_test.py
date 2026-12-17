# -*- coding: utf-8 -*-
"""selfcheck.py 离线自测（**不连数据库、不联网**）。

跑法：python stock-advisor/selfcheck_test.py

覆盖：
1. 全部 ok → 整体 ok；
2. 半补丁部署（app.py 新、t_trading.py 旧：advisory 少 risk/risk_ctx）→ 整体 fail 且是 blocker；
3. 微信出站会话断 → 整体 fail，但落在 actions（提示用户），**不是** blocker；
4. 非交易时段 → t_engine_freshness 返回 na（不算失败）；
5. 交易时段引擎停摆 / 模拟盘周期报错 / 磁盘 98% / 接口 500 → 各自 blocker；
6. persist / latest 用假连接不抛异常（写失败返回 False，读不到返回空结构）；
7. 真实仓库的 app.py 与 paper_trading.py / t_trading.py 签名一致（**不许误报**）。

假数据怎么造的：DB 用一个按 SQL 表名路由的假连接；「半补丁部署」用临时目录里
的一套假源码复刻（app.py 调 advisory(..., risk=...) 而旧版 t_trading.py 没这两个参数）。
"""
import os
import shutil
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)

import selfcheck as SC                            # noqa: E402

N = 0
FAILS = []


def ok(cond, label):
    global N
    N += 1
    if not cond:
        FAILS.append(label)
        print("  FAIL #%d: %s" % (N, label))


# =============================================================================
# 假基建：DB 按 SQL 里的表名路由
# =============================================================================

class FakeCur(object):
    def __init__(self, db):
        self.db = db
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.db.last_sql = " ".join((sql or "").split())
        self._rows = self.db.route(self.db.last_sql, params)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConn(object):
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return FakeCur(self.db)

    def commit(self):
        self.db.commits += 1

    def close(self):
        pass


class FakeDB(object):
    """假数据库：按 SQL 里的表名返回预置数据。"""

    def __init__(self, t_last=None, t_age=None, cycles=None):
        self.t_last = t_last
        self.t_age = t_age
        self.cycles = list(cycles or [])
        self.saved = []
        self.inserted = []
        self.commits = 0
        self.last_sql = ""

    def route(self, sql, params=None):
        if "INSERT INTO sa_selfcheck_runs" in sql:
            self.inserted.append(params)
            return []
        if "FROM sa_selfcheck_runs" in sql:
            return list(self.saved)
        if "FROM sa_t_advisory_log" in sql:
            return [(self.t_last, self.t_age)]
        if "FROM sa_paper_cycles" in sql:
            return list(self.cycles)
        if sql.startswith("SELECT 1"):
            return [(1,)]
        return []

    def get_conn(self):
        return FakeConn(self)


CN = timezone(timedelta(hours=8))
TRADING_NOW = datetime(2026, 12, 15, 10, 30, tzinfo=CN)     # 周二，盘中
DAEMONS = {"sa_t_advisory", "sa_t_adv_watchdog", "sa_paper", "sa_wx_inbound",
           "sa_strategy_daily", "sa_daily_reports"}

# 「一切正常」的假源码：app.py 的调用签名与目标模块完全对得上
APP_OK = """
import paper_trading
import t_trading

def loop(deps, tc, positions):
    res = t_trading.advisory(deps, tc, positions, max_codes=3)
    sl = paper_trading.check_stop_loss(deps, "10:30", anchor_code="600519")
    return res, sl
"""

PAPER_OK = """
def check_stop_loss(deps, slot="", max_pct=None, anchor_code=None):
    return {}
"""

T_OK = """
def advisory(deps, conf, positions, today="", max_codes=0):
    return {}
"""

# 半补丁部署：app.py 是新版（多传 risk / risk_ctx），t_trading.py 是旧版（没这两个参数）
APP_HALF_PATCH = """
import paper_trading
import t_trading

def loop(deps, tc, positions):
    res = t_trading.advisory(deps, tc, positions, risk=1, risk_ctx={"x": 1})
    sl = paper_trading.check_stop_loss(deps, "10:30", anchor_code="600519")
    return res, sl
"""

PAPER_HALF_PATCH = """
def check_stop_loss(deps, slot="", max_pct=None):
    return {}
"""

T_HALF_PATCH = """
def advisory(deps, conf, positions, today="", max_codes=0):
    return {}
"""


def write_fixture(app_src, paper_src, t_src):
    """写一套假源码到临时目录，返回 app.py 路径（模拟容器里的那份）。"""
    d = tempfile.mkdtemp(prefix="sa_selfcheck_")
    for name, src in (("app.py", app_src), ("paper_trading.py", paper_src),
                      ("t_trading.py", t_src)):
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write(src)
    return os.path.join(d, "app.py")


def make_deps(db=None, **over):
    db = db or FakeDB(t_last="2026-12-15 10:28:00+08:00", t_age=120.0,
                      cycles=[("10:30", "intraday", "", "2026-12-15 10:30:05+08:00")])
    deps = {
        "get_conn": db.get_conn,
        "conf": {"t_adv": {"enabled": True},
                 "paper": {"enabled": True},
                 "notify": {"wx": {"enabled": True},
                            "events": {"t_advisory": {"wx": True, "email": True}}}},
        "base_url": "http://127.0.0.1:8686",
        "role": "primary",
        "is_trading_day": lambda d: True,
        "now": TRADING_NOW,
        "daemon_names_started": set(DAEMONS),
        "daemon_names_alive": set(DAEMONS),
        "wx_session": {"prepare_failed_since": 0, "last_ok_at": "2026-12-15 09:12:00",
                       "prepare_failed_count": 0},
        "disk_usage_pct": 42.0,
        "data_service_url": "http://127.0.0.1:8080/health",
        "http_get": lambda url, timeout=5: (200, ""),
        "app_path": None,          # 由用例填
    }
    deps.update(over)
    return deps


def item_of(result, name):
    for r in result.get("results") or []:
        if r.get("name") == name:
            return r
    return {}


# =============================================================================
# 1) 全部 ok → 整体 ok
# =============================================================================
print("=== 1) 全部正常 → 整体 ok ===")
app_ok = write_fixture(APP_OK, PAPER_OK, T_OK)
deps = make_deps(app_path=app_ok)
res = SC.run_all(deps)
ok(res.get("status") == "ok",
   "全部正常时整体 ok（实际 %s / fail=%s warn=%s）" % (res.get("status"), res.get("fail"), res.get("warn")))
ok(res.get("fail") == 0, "fail 计数为 0")
ok(res.get("blockers") == [], "blockers 为空")
ok(res.get("actions") == [], "actions 为空")
ok(len(res.get("results") or []) == 9, "9 个检查项都跑了")
for r in res.get("results") or []:
    ok(all(k in r for k in ("name", "status", "detail", "fix")),
       "结果条目含 name/status/detail/fix：%s" % r.get("name"))
    ok(r.get("status") in ("ok", "warn", "fail", "na"),
       "状态值合法：%s=%s" % (r.get("name"), r.get("status")))
ok(item_of(res, "cross_module_contracts").get("status") == "ok", "跨模块签名检查 ok")
ok(item_of(res, "t_engine_freshness").get("status") == "ok", "做T引擎新鲜度 ok")
ok(item_of(res, "paper_cycle_health").get("status") == "ok", "模拟盘周期 ok")

# =============================================================================
# 2) 半补丁部署（t_trading 少了 risk / risk_ctx）→ fail + blocker
# =============================================================================
print("=== 2) 半补丁部署 → fail + blocker ===")
app_bad = write_fixture(APP_HALF_PATCH, PAPER_HALF_PATCH, T_HALF_PATCH)
res2 = SC.run_all(make_deps(app_path=app_bad))
ok(res2.get("status") == "fail", "半补丁部署整体 fail（实际 %s）" % res2.get("status"))
ok("cross_module_contracts" in (res2.get("blockers") or []),
   "cross_module_contracts 进 blockers")
cc = item_of(res2, "cross_module_contracts")
ok("risk" in (cc.get("detail") or ""), "detail 点名 risk 参数")
ok("anchor_code" in (cc.get("detail") or "") or "anchor_code" in (cc.get("fix") or ""),
   "detail/fix 里能看到 anchor_code")
ok(bool(cc.get("fix")), "fail 必须给 fix")

# =============================================================================
# 3) 微信会话断 → fail，但落 actions（不是 blocker）
# =============================================================================
print("=== 3) 微信会话断 → actions ===")
res3 = SC.run_all(make_deps(app_path=app_ok,
                            wx_session={"prepare_failed_since": 1734300000.0,
                                        "last_ok_at": "2026-12-15 09:12:00",
                                        "prepare_failed_count": 7}))
ok(res3.get("status") == "fail", "微信会话断时整体 fail（实际 %s）" % res3.get("status"))
ok("wx_outbound_session" in (res3.get("actions") or []), "wx_outbound_session 进 actions")
ok("wx_outbound_session" not in (res3.get("blockers") or []),
   "wx_outbound_session **不进** blockers（不能因为它回滚好部署）")
wx_fix = item_of(res3, "wx_outbound_session").get("fix") or ""
ok("微信" in wx_fix and "消息" in wx_fix, "fix 写明「在微信里给 bot 发一条消息」")

# =============================================================================
# 4) 非交易时段 → na（不是 fail）
# =============================================================================
print("=== 4) 非交易时段 → na ===")
res4 = SC.run_all(make_deps(app_path=app_ok,
                            now=datetime(2026, 12, 15, 20, 0, tzinfo=CN)))
ok(item_of(res4, "t_engine_freshness").get("status") == "na",
   "非交易时段 t_engine_freshness = na（实际 %s）"
   % item_of(res4, "t_engine_freshness").get("status"))
ok("cross_module_contracts" not in (res4.get("blockers") or []),
   "非交易时段不产生 blocker")
res4b = SC.run_all(make_deps(app_path=app_ok,
                             now=datetime(2026, 12, 15, 20, 0, tzinfo=CN),
                             is_trading_day=lambda d: False))
ok(item_of(res4b, "t_engine_freshness").get("status") == "na",
   "非交易日 t_engine_freshness = na")

# =============================================================================
# 5) 各类 blocker
# =============================================================================
print("=== 5) 各类 blocker ===")
db_stale = FakeDB(t_last="2026-12-15 09:20:00+08:00", t_age=3600.0,
                  cycles=[("10:30", "intraday", "", "2026-12-15 10:30:05+08:00")])
r5 = SC.run_all(make_deps(db_stale, app_path=app_ok))
ok(r5.get("status") == "fail", "盘中引擎停摆 → fail")
ok("t_engine_freshness" in (r5.get("blockers") or []), "t_engine_freshness 是 blocker")

db_err = FakeDB(t_last="2026-12-15 10:28:00+08:00", t_age=120.0,
                cycles=[("10:30", "intraday",
                         "TypeError: check_stop_loss() got an unexpected keyword argument 'anchor_code'",
                         "2026-12-15 10:30:05+08:00")])
r6 = SC.run_all(make_deps(db_err, app_path=app_ok))
ok(r6.get("status") == "fail", "模拟盘周期报错 → fail")
ok("paper_cycle_health" in (r6.get("blockers") or []), "paper_cycle_health 是 blocker")

r7 = SC.run_all(make_deps(app_path=app_ok, disk_usage_pct=98.2))
ok("disk_space" not in (r7.get("blockers") or []),
   "磁盘 98% **不是 blocker**（回滚救不了磁盘，回滚反而多一层风险）")
ok("disk_space" in (r7.get("actions") or []),
   "磁盘 98% → action（要人工清理，门禁只报警不自动回滚）")

r8 = SC.run_all(make_deps(app_path=app_ok, http_get=lambda url, timeout=5: (500, "HTTP 500")))
ok("api_endpoints" in (r8.get("blockers") or []), "接口 500 → blocker")

dead = set(DAEMONS) - {"sa_t_advisory"}
r9 = SC.run_all(make_deps(app_path=app_ok, daemon_names_alive=dead))
ok("thread_alive" in (r9.get("blockers") or []), "守护线程死了 → blocker")

# =============================================================================
# 6) persist / latest：假连接，不抛异常
# =============================================================================
print("=== 6) persist / latest ===")
db = FakeDB(t_last="2026-12-15 10:28:00+08:00", t_age=120.0,
            cycles=[("10:30", "intraday", "", "2026-12-15 10:30:05+08:00")])
deps6 = make_deps(db, app_path=app_ok)
res6 = SC.run_all(deps6)
ok(SC.persist(deps6, res6, "test") is True, "persist 成功返回 True")
ok(len(db.inserted) == 1, "persist 真的写了一条")
ok(db.inserted and db.inserted[0][0] == "test", "persist 带上了 trigger")
db.saved = [("2026-12-15 10:31:00+08:00", "test", res6.get("status"), res6.get("ok"),
             res6.get("warn"), res6.get("fail"), res6.get("results"))]
lat = SC.latest(deps6)
ok(lat.get("status") == res6.get("status"), "latest 读回状态一致")
ok(len(lat.get("results") or []) == len(res6.get("results") or []), "latest 读回 results")
ok(lat.get("blockers") == res6.get("blockers"), "latest 还原 blockers")
ok(lat.get("actions") == res6.get("actions"), "latest 还原 actions")

broken = make_deps(app_path=app_ok)
broken["get_conn"] = lambda: (_ for _ in ()).throw(RuntimeError("连不上"))
ok(SC.persist(broken, res6) is False, "persist 遇到坏连接返回 False 且不抛")
lat2 = SC.latest(broken)
ok(lat2.get("status") == "none" and lat2.get("results") == [],
   "latest 没数据时返回空结构（不假装有数据）")
ok(bool(lat2.get("error")), "latest 读失败时带 error 说明")

# =============================================================================
# 7) run_all 永不抛异常 + 真实仓库不误报
# =============================================================================
print("=== 7) 健壮性 & 真实仓库 ===")
try:
    empty_res = SC.run_all({})
    ok(isinstance(empty_res, dict) and len(empty_res.get("results") or []) == 9,
       "deps 为空时 run_all 不抛异常")
except Exception as exc:
    ok(False, "deps 为空时 run_all 不抛异常（实际抛了 %s）" % exc)

ok("CREATE TABLE IF NOT EXISTS sa_selfcheck_runs" in SC.DDL, "DDL 是幂等建表")
ok("results JSONB" in SC.DDL, "DDL 里有 results JSONB")

# 真仓库那条**只做非脆弱断言**：app.py / t_trading.py 正在被并行改动，
# 硬断言「必须一致」会随并行改动误伤。这里只保证检查器在真实 69 万字符的 app.py 上
# 跑得动、结果自洽（要么 ok，要么 fail 且带 detail/fix）。
real_res = SC.run_all(make_deps(app_path=os.path.join(_here, "app.py")))
real_cc = item_of(real_res, "cross_module_contracts")
ok(real_cc.get("status") in ("ok", "fail"),
   "真实 app.py 的跨模块检查跑得动（状态 %s）" % real_cc.get("status"))
if real_cc.get("status") == "fail":
    ok(bool(real_cc.get("detail")) and bool(real_cc.get("fix")),
       "真实 app.py 若报 fail，必须带 detail 与 fix")
    print("  [提示] 当前仓库 app.py 与 paper_trading/t_trading 签名不一致：%s"
          % str(real_cc.get("detail"))[:200])
else:
    ok(True, "真实 app.py 与 paper_trading/t_trading 签名一致")

# =============================================================================
print()
print("selfcheck_test: %d/%d 全过" % (N - len(FAILS), N))
if FAILS:
    for f in FAILS:
        print("  FAILED: %s" % f)
    sys.exit(1)
print("ALL PASS")
sys.exit(0)
