"""财报排期 DB 后端离线测试（2026-12-14「应该落数据库，不要只是缓存」）。

不联网、不连真库、不写生产侧车：用 fake psycopg2 连接验证存储分流、
整份覆盖语义、migrate 只插不覆盖、replica 抑制写库、显式 path 始终走文件后端。
与 app.py 的接线断言一起验证（init_db DDL 拼接 + bootstrap 注入）。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
import earnings_sync as ES  # noqa: E402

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
        if s.startswith("SELECT payload FROM sa_earnings_events"):
            self._rows = [(self.db["events"][k]["payload"],)
                          for k in sorted(self.db["events"])]
        elif s.startswith("SELECT code, payload FROM sa_earnings_map"):
            self._rows = [(c, self.db["map"][c]["payload"])
                          for c in sorted(self.db["map"])]
        elif s.startswith("SELECT map_built_at, map_warn, map_warnings"):
            st = self.db["state"]
            self._rows = [(st.get("map_built_at"), st.get("map_warn"),
                           st.get("map_warnings"))] if st else []
        elif s.startswith("SELECT synced_at, window_start, window_end"):
            st = self.db["state"]
            self._rows = [(st.get("synced_at"), st.get("window_start"),
                           st.get("window_end"), st.get("stats"), st.get("warn"),
                           st.get("warnings"), st.get("unmatched"))] if st else []
        elif s.startswith("SELECT count(*) FROM sa_earnings_events"):
            self._rows = [(len(self.db["events"]),)]
        elif s.startswith("SELECT count(*) FROM sa_earnings_map"):
            self._rows = [(len(self.db["map"]),)]
        elif s.startswith("DELETE FROM sa_earnings_events"):
            self.db["events"] = {}
            self.rowcount = 0
        elif s.startswith("DELETE FROM sa_earnings_map"):
            self.db["map"] = {}
            self.rowcount = 0
        elif s.startswith("INSERT INTO sa_earnings_events"):
            key = (str(args[0]), str(args[1]))
            payload = json.loads(args[9]) if isinstance(args[9], str) else args[9]
            self.db["events"][key] = {"payload": payload}
            self.rowcount = 1
        elif s.startswith("INSERT INTO sa_earnings_map"):
            code = str(args[0])
            payload = json.loads(args[5]) if isinstance(args[5], str) else args[5]
            self.db["map"][code] = {"payload": payload}
            self.rowcount = 1
        elif s.startswith("INSERT INTO sa_earnings_state"):
            st = self.db["state"]
            if "map_built_at" in s:
                st["map_built_at"] = args[0]
                st["map_warn"] = args[1]
                st["map_warnings"] = json.loads(args[2])
            else:
                st["synced_at"] = args[0]
                st["window_start"] = args[1]
                st["window_end"] = args[2]
                st["stats"] = json.loads(args[3])
                st["warn"] = args[4]
                st["warnings"] = json.loads(args[5])
                st["unmatched"] = json.loads(args[6])
            self.rowcount = 1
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


def new_db():
    return {"events": {}, "map": {}, "state": {}}


def sample_event(day="2026-12-17", code="earn:us:MU", title="美光 财报"):
    return {"date": day, "code": code, "title": title, "time": "",
            "market": "us", "level": "mid", "note": "盘后公布",
            "source": "earnings_sync"}


# ---------------- 1. 未注入 = 文件后端（离线测试既有约定） ----------------
ES.configure_db(None)
ES.SUPPRESS = False
tmpdir = Path(tempfile.mkdtemp(prefix="earn_db_"))
sf = tmpdir / "earnings_sync.json"
mf = tmpdir / "earnings_map.json"
ck(not ES.db_enabled(), "未注入 DB 工厂时 db_enabled=False")
ck(not ES.db_enabled(sf), "显式传 path 时 db_enabled=False（永远走文件）")
ck(ES.store_status()["backend"] == "file", "未注入时报文件后端")

# ---------------- 2. 文件后端读写（既有行为不回归） ----------------
ES._write_sync({"synced_at": "2026-12-14T02:07:45",
                "window": ["2026-12-14", "2027-02-12"],
                "events": [sample_event()], "stats": {"us": 1},
                "warn": "", "warnings": [], "unmatched": []}, path=sf)
ck(len(ES.load_events(path=sf)) == 1, "文件后端可写可读事件")
ck(ES.sync_meta(path=sf)["last_synced_at"] == "2026-12-14T02:07:45", "文件后端 sync_meta 正确")
ES._write_map({"built_at": "2026-12-14T02:00:30", "items": {"301308": {
    "name": "江波龙", "sector": "存储/半导体存储",
    "cn_leader": {"code": "301308", "name": "江波龙"},
    "us_leader": {"ticker": "MU", "name": "美光科技"}}},
    "warnings": [], "warn": ""}, path=mf)
ck(ES.mapping_meta(path=mf)["leaders_us"] == 1, "文件后端映射可读")

# ---------------- 3. DB 后端：整份覆盖语义 ----------------
db = new_db()
ES.configure_db(lambda: FakeConn(db))
ck(ES.db_enabled(), "注入工厂后 db_enabled=True")
ck(ES.store_status()["backend"] == "postgres", "注入后报 postgres 后端")

ES._write_sync({"synced_at": "2026-12-14T02:07:45",
                "window": ["2026-12-14", "2027-02-12"],
                "events": [sample_event(), sample_event("2027-01-27",
                                                   "earn:us:META", "Meta 财报")],
                "stats": {"us": 2}, "warn": "", "warnings": [],
                "unmatched": []})
ck(len(ES.load_events()) == 2, "DB 后端事件写入可读")
ck(ES.sync_meta()["event_count"] == 2, "DB 后端 sync_meta 计数正确")
ck(ES.sync_meta()["window_end"] == "2027-02-12", "DB 后端窗口正确")
ck(ES.sync_meta()["backend"] == "postgres", "sync_meta 报 backend")

# 再写一次更小的集合 → 旧事件应消失（整份覆盖，不是增量累加）
ES._write_sync({"synced_at": "2026-12-14T03:00:00",
                "window": ["2026-12-14", "2027-02-12"],
                "events": [sample_event()], "stats": {"us": 1},
                "warn": "", "warnings": [], "unmatched": []})
ck(len(ES.load_events()) == 1, "重写后过期事件被清掉（整份覆盖）")

# ---------------- 4. DB 后端：映射 ----------------
ES._write_map({"built_at": "2026-12-14T02:00:30", "items": {"301308": {
    "name": "江波龙", "sector": "存储/半导体存储",
    "cn_leader": {"code": "301308", "name": "江波龙"},
    "us_leader": {"ticker": "MU", "name": "美光科技"}},
    "00100": {"name": "MINIMAX-W", "sector": "人工智能/大模型",
    "cn_leader": {"code": "002230", "name": "科大讯飞"},
    "us_leader": {"ticker": "NVDA", "name": "英伟达"}}},
    "warnings": [], "warn": ""})
mm = ES.mapping_meta()
ck(mm["items"] == 2, "DB 后端映射条数正确")
ck(mm["leaders_us"] == 2 and mm["leaders_cn"] == 2, "DB 后端龙头计数正确")
ck(mm["backend"] == "postgres", "mapping_meta 报 backend")
ck(ES._load_map()["items"]["301308"]["us_leader"]["ticker"] == "MU", "DB 后端映射可回读")

# ---------------- 5. replica 抑制写库 ----------------
n_before = len(db["events"])
ES.SUPPRESS = True
ES._write_sync({"synced_at": "2026-12-14T04:00:00",
                "window": ["2026-12-14", "2027-02-12"],
                "events": [sample_event("2026-12-18", "earn:us:XXX", "x")],
                "stats": {}, "warn": "", "warnings": [], "unmatched": []})
ck(len(db["events"]) == n_before, "SUPPRESS 时事件表不被写（replica 只读）")
ES.SUPPRESS = False

# ---------------- 6. migrate：只在库空时导入（防复活） ----------------
db2 = new_db()
ES.configure_db(lambda: FakeConn(db2))
ES._write_sync({"synced_at": "2026-12-14T02:07:45",
                "window": ["2026-12-14", "2027-02-12"],
                "events": [sample_event()], "stats": {"us": 1},
                "warn": "", "warnings": [], "unmatched": []})
added, skipped = ES.migrate_file_to_db()
ck(added == 0 and skipped == 1, "库非空时 migrate 不导入（不复活旧数据）")

db3 = new_db()
ES.configure_db(lambda: FakeConn(db3))
ES._write_sync({"synced_at": "2026-12-14T02:07:45",
                "window": ["2026-12-14", "2027-02-12"],
                "events": [sample_event()], "stats": {"us": 1},
                "warn": "", "warnings": [], "unmatched": []})
ck(len(db3["events"]) == 1, "空库时写入成功")

# ---------------- 7. app.py 接线断言 ----------------
app_src = (BASE / "app.py").read_text(encoding="utf-8")
ck("earnings_sync.DDL" in app_src, "app.py init_db 拼接 earnings_sync.DDL")
ck("earnings_sync.configure_db(get_conn)" in app_src, "app.py bootstrap 注入 DB 工厂")
ck("earnings_sync.migrate_file_to_db()" in app_src, "app.py bootstrap 调用迁移")
ck("earnings_sync.SUPPRESS = True" in app_src, "app.py replica 抑制写库")

ES.configure_db(None)

print(f"earnings_sync_db_test: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
