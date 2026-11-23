"""快照 DB 后端离线测试（2026-11-23「所有快照都落库」）。

不联网、不连真库、不写生产侧车：用 fake psycopg2 连接验证存储分流、
upsert/delete 幂等、migrate 只插不覆盖、显式 path 始终走文件后端。
与 trade_snapshot_test.py 的 133 项（纯计算 + 文件后端）互补。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import trade_snapshot as TS  # noqa: E402

PASS = 0
FAIL = 0


def ck(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL:", label)


class FakeCur:
    def __init__(self, db):
        self.db = db
        self._rows = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        s = " ".join(str(sql).split())
        if s.startswith("SELECT payload FROM sa_trade_snapshots"):
            self._rows = [(self.db[d]["payload"],) for d in sorted(self.db)]
        elif s.startswith("SELECT count(*) FROM sa_trade_snapshots"):
            self._rows = [(len(self.db),)]
        elif s.startswith("INSERT INTO sa_trade_snapshots"):
            d = str(args[0])
            payload = json.loads(args[5]) if isinstance(args[5], str) else args[5]
            if "DO NOTHING" in s:
                if d in self.db:
                    self.rowcount = 0
                else:
                    self.db[d] = {"payload": payload}
                    self.rowcount = 1
            else:
                self.db[d] = {"payload": payload}
                self.rowcount = 1
        elif s.startswith("DELETE FROM sa_trade_snapshots"):
            d = str(args[0])
            self.rowcount = 1 if self.db.pop(d, None) is not None else 0
        else:
            raise AssertionError("unexpected SQL: " + s[:90])

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return FakeCur(self.db)


# ---------------- 1. 未注入 = 文件后端（离线测试的既有约定） ----------------
TS.configure_db(None)
tmpdir = Path(tempfile.mkdtemp(prefix="snap_db_"))
f = tmpdir / "snap.json"
ck(not TS.db_enabled(), "未注入 DB 工厂时 db_enabled=False")
ck(TS.store_status(f)["backend"] == "file", "显式 path 报文件后端")
TS.build_snapshot("2026-03-01", {"600406": 10}, {"600406": 20}, 0.85, path=f)
ck(len(TS.list_snapshots(f)) == 1, "文件后端可写")

# ---------------- 2. 注入后：CRUD 全走 DB ----------------
db = {}
TS.configure_db(lambda: FakeConn(db))
ck(TS.db_enabled() and not TS.db_enabled(f), "生产走 DB；显式 path 仍走文件")
s1 = TS.build_snapshot("2026-10-30", {"600406": 100, "02513": 10},
                       {"600406": 20, "02513": 500}, 0.85, label="十月底")
ck(len(db) == 1 and "2026-10-30" in db, "build_snapshot 落 DB")
ck(TS.list_snapshots() == [s1], "list_snapshots 从 DB 读回")
ck(TS.store_status()["backend"] == "postgres" and TS.store_status()["count"] == 1,
   "store_status 报 postgres/count")
s2 = TS.build_snapshot("2026-10-30", {"600406": 100}, {"600406": 21}, 0.85, label="覆盖")
snaps = TS.list_snapshots()
ck(len(snaps) == 1 and len(db) == 1, "同日 upsert 覆盖不堆行")
ck(abs(snaps[0]["baseline_value_cny"] - 2100) < 1e-6, "覆盖后基准值更新")
TS.build_snapshot("2026-11-01", {"600406": 100}, {"600406": 22}, 0.85)
ck([s["date"] for s in TS.list_snapshots()] == ["2026-11-01", "2026-10-30"], "列表按日期倒序")
ck(TS.delete_snapshot("2026-10-30") and not TS.delete_snapshot("2026-10-30"), "删除幂等")
ck(len(db) == 1, "删除真的删了 DB 行")

# 显式 path 即使注入了 DB 也不碰库
TS.build_snapshot("2026-04-01", {"600406": 5}, {"600406": 10}, 0.85, path=f)
ck("2026-04-01" not in db and len(TS.list_snapshots(f)) == 2,
   "显式 path 不污染 DB，写进文件")

# ---------------- 3. 迁移：只插不覆盖，DB 为准 ----------------
src = tmpdir / "legacy.json"
old = TS.build_snapshot("2026-11-01", {"600406": 1}, {"600406": 1}, 0.85,
                        label="侧车旧值", path=src)
new = TS.build_snapshot("2026-02-02", {"600406": 2}, {"600406": 2}, 0.85,
                        label="只此一份需迁移", path=src)
ck(TS.migrate_file_to_db(src) == (0, 1), "DB 非空时默认不迁移（防删除复活）")
added, skipped = TS.migrate_file_to_db(src, force=True)
ck((added, skipped) == (1, 1), "force 迁移 1 新增 1 跳过")
_keep = next(s for s in TS.list_snapshots() if s["date"] == "2026-11-01")
ck(_keep["label"] != "侧车旧值" and abs(_keep["baseline_value_cny"] - 2200) < 1e-6,
   "DB 已有日期不被侧车旧值覆盖")
ck(any(s["date"] == "2026-02-02" for s in TS.list_snapshots()), "侧车独有日期补进库")
ck(TS.delete_snapshot("2026-02-02")
   and not any(s["date"] == "2026-02-02" for s in TS.list_snapshots()), "删除 DB 行")
ck(TS.migrate_file_to_db(src) == (0, 1), "删除后重启迁移不会把快照复活")

# 未注入时 migrate 是 no-op
TS.configure_db(None)
ck(TS.migrate_file_to_db(src) == (0, 0), "未注入 DB 时迁移不发生")

# ---------------- 4. DB 故障：读失败要抛，绝不静默当空库 ----------------
db2 = {}
def broken():
    raise RuntimeError("db down")
TS.configure_db(broken)
raised = False
try:
    TS.load_store()
except RuntimeError:
    raised = True
ck(raised, "DB 读取失败直接抛，不静默当没有快照")
TS.configure_db(None)

print(f"trade_snapshot_db_test: {PASS}/{PASS + FAIL} 全过" if not FAIL
      else f"trade_snapshot_db_test: {PASS}/{PASS + FAIL} 有 {FAIL} 项失败")
if FAIL:
    raise SystemExit(1)
