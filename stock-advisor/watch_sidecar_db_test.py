"""侧车落库（2026-11-30）DB 后端离线测试：持仓锚点 / 银证转账 / 锚定配置。

不联网、不连真库、不写生产侧车：FakeCur 模拟 psycopg2 连接，验证
存储分流（显式 path → 文件）、upsert 幂等、级联删除、迁移只插不覆盖、
空表预填种子。与三个模块各自的文件后端测试互补。

跑法：cd stock-advisor && python watch_sidecar_db_test.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

import account_anchors as AA   # noqa: E402
import broker_cash as BC       # noqa: E402
import watch_anchor as WA      # noqa: E402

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
    """够用的 psycopg2 游标：按 SQL 前缀分流，db 是 memory dict。"""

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
        self.rowcount = 0
        if s.startswith("SELECT count(*) FROM"):
            tbl = s.split("FROM")[1].split()[0]
            self._rows = [(len(self.db.get(tbl, {})),)]
        elif s.startswith("SELECT payload FROM"):
            tbl = s.split("FROM")[1].split()[0]
            self._rows = [(json.loads(v),) for v in self.db.get(tbl, {}).values()]
        elif s.startswith("SELECT cash_cny"):
            row = self.db.get("sa_account_anchors", {}).get(1)
            self._rows = [row] if row else []
        elif s.startswith("SELECT id, flow_date"):
            self._rows = [tuple(v) for v in self.db.get("sa_broker_cash_flows", {}).values()]
        elif s.startswith("INSERT INTO sa_account_anchors"):
            self.db.setdefault("sa_account_anchors", {})[1] = (*args, datetime.now())
            self.rowcount = 1
        elif s.startswith("INSERT INTO sa_broker_cash_flows"):
            # 9 列：id, flow_date, side, amount, currency, account, note,
            #       created_at, updated_at（args 只有 8 个：created_at 由 DB 默认）
            self.db.setdefault("sa_broker_cash_flows", {})[args[0]] = (
                args[0], datetime.strptime(args[1], "%Y-%m-%d %H:%M:%S"),
                args[2], args[3], args[4], args[5], args[6],
                datetime.now(), datetime.now() if args[7] else None)
            self.rowcount = 1
        elif s.startswith("INSERT INTO sa_watch_anchor_targets"):
            self.db.setdefault("sa_watch_anchor_targets", {})[args[0]] = args[3]
            self.rowcount = 1
        elif s.startswith("INSERT INTO sa_watch_anchor_bindings"):
            self.db.setdefault("sa_watch_anchor_bindings", {})[args[0]] = args[2]
            self.rowcount = 1
        elif s.startswith("DELETE FROM sa_watch_anchor_bindings WHERE target_id"):
            tbl = self.db.get("sa_watch_anchor_bindings", {})
            keep = {k: v for k, v in tbl.items() if json.loads(v).get("target_id") != args[0]}
            self.rowcount = len(tbl) - len(keep)
            self.db["sa_watch_anchor_bindings"] = keep
        elif s.startswith("DELETE FROM"):
            parts = s.split()
            tbl = parts[2]
            key = args[0]
            if key in self.db.get(tbl, {}):
                del self.db[tbl][key]
                self.rowcount = 1
        else:
            raise AssertionError("unhandled SQL: " + s[:80])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self, db):
        self.db = db

    def cursor(self, *a, **kw):
        return FakeCur(self.db)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def tmpdir():
    return Path(tempfile.mkdtemp())


# ---------------- A. 持仓锚点（单行） ----------------
print("A. account_anchors")
db = {}
AA.configure_db(lambda: FakeConn(db))
ck(AA.db_enabled() is True, "注入后默认走 DB")
ck(AA.status()["backend"] == "postgres", "status 报 postgres")
ck(AA.load_store()["cash_cny"] is None, "空库 → 未录入（None 不编造）")
AA.save(12345.67, -8900.5, note="t", asof_date="2026-11-30",
        system_pnl_snapshot_cny=-100.0)
loaded = AA.load_store()
ck(loaded["cash_cny"] == 12345.67 and loaded["reference_pnl_cny"] == -8900.5, "DB upsert 读回")
ck(loaded["asof_date"] == "2026-11-30", "asof_date 按日回读")
ck(loaded["system_pnl_snapshot_cny"] == -100.0, "快照值回读")
AA.save(None, None)                          # 清空 = 双 None
ck(AA.load_store()["cash_cny"] is None, "清空后回 None")
ck(AA.status()["set"] is False, "status.set=False")
# 显式 path 始终走文件
p_file = tmpdir() / "aa.json"
AA.save(1.0, 2.0, path=p_file)
ck(p_file.exists() and json.loads(p_file.read_text(encoding="utf-8"))["cash_cny"] == 1.0,
   "显式 path → 文件后端（不污染库）")
ck(AA.db_enabled(p_file) is False, "db_enabled(path) = False")
# 迁移：库空才导入
db.clear()
AA.configure_db(lambda: FakeConn(db))
ck(AA.migrate_file_to_db(p_file) == (1, 0), "空库迁移 1 条")
ck(AA.migrate_file_to_db(p_file) == (0, 1), "非空库不覆盖（防复活）")

# ---------------- B. 银证转账（每笔一行） ----------------
print("B. broker_cash")
db2 = {}
BC.configure_db(lambda: FakeConn(db2))
ck(BC.db_enabled() is True, "注入后走 DB")
f1 = BC.add_flow("2026-11-30 10:20:30", "in", 50000, "CNY", note="测试入金")
ck(len(BC.list_flows()) == 1, "add_flow 落库")
ck(f1["date"] == "2026-11-30 10:20:30", "时刻逐字保留")
BC.update_flow(f1["id"], {"amount": 60000})
ck(BC.list_flows()[0]["amount"] == 60000.0, "update_flow 生效")
ck(BC.list_flows()[0]["updated_at"], "update 写 updated_at")
ck(BC.delete_flow(f1["id"]) is True, "delete_flow 生效")
ck(BC.delete_flow("nope") is False, "删不存在返回 False")
ck(BC.list_flows() == [], "删空")
# 迁移只在空库
p_cf = tmpdir() / "cf.json"
BC.add_flow("2026-11-01 09:00:00", "in", 1000, "CNY", path=p_cf)
db2.clear()
ck(BC.migrate_file_to_db(p_cf) == (1, 0), "空库迁移流水 1 笔")
ck(BC.migrate_file_to_db(p_cf) == (0, 1), "非空库跳过（防复活）")
ck(BC.store_status()["backend"] == "postgres", "status 报 postgres")

# ---------------- C. 锚定配置（两表） ----------------
print("C. watch_anchor")
db3 = {}
WA.configure_db(lambda: FakeConn(db3))
ck(WA.db_enabled() is True, "注入后走 DB")
ck(WA.ensure_defaults() is True, "空表写预填种子")
st = WA.load_store()
ck(len(st["targets"]) == 1 and st["targets"][0]["id"] == "anthropic", "预填 target 落库")
ck([b["code"] for b in st["bindings"]] == ["02513", "00100"], "预填 bindings 落库")
ck(WA.ensure_defaults() is False, "二次 ensure_defaults 幂等")
WA.save_target(tid="t2", name="目标B", ticker="msft", arr=100)
ck(any(t["id"] == "t2" and t["ticker"] == "MSFT" for t in WA.load_store()["targets"]),
   "save_target upsert")
WA.save_binding("01024", "t2", arr=5, arr_ccy="USD", primary="p_arr")
ck(any(b["code"] == "01024" for b in WA.load_store()["bindings"]), "save_binding upsert")
try:
    WA.save_binding("600519", "ghost", path=None)
    ck(False, "未知目标应拒绝")
except ValueError:
    ck(True, "未知目标拒绝（DB 分支校验）")
res = WA.delete_target("t2")
ck(res["unbound"] == ["01024"], "删目标级联解绑并返回 unbound")
ck(not any(b["code"] == "01024" for b in WA.load_store()["bindings"]), "级联后 binding 已删")
ck(WA.delete_binding("02513")["removed"] == "02513", "delete_binding 生效")
try:
    WA.delete_binding("02513")
    ck(False, "重复删应拒绝")
except ValueError:
    ck(True, "重复删拒绝")
ck(WA.status()["backend"] == "postgres", "status 报 postgres")
# 显式 path 走文件
p_wa = tmpdir() / "wa.json"
WA.configure_db(lambda: FakeConn(db3))
WA.save_target(tid="tf", name="文件版", path=p_wa)
ck(p_wa.exists(), "显式 path → 文件后端")
# 迁移：空库导入侧车
db4 = {}
WA.configure_db(lambda: FakeConn(db4))
_a, _ = WA.migrate_file_to_db(p_wa)
ck(_a >= 1, "空库迁移配置")
ck(WA.migrate_file_to_db(p_wa)[0] == 0, "非空库跳过（防复活）")

# ---------------- D. 约束与红线 ----------------
print("D. 约束")
src_aa = Path("account_anchors.py").read_text(encoding="utf-8")
src_bc = Path("broker_cash.py").read_text(encoding="utf-8")
src_wa = Path("watch_anchor.py").read_text(encoding="utf-8")
for src, name in ((src_aa, "account_anchors"), (src_bc, "broker_cash"), (src_wa, "watch_anchor")):
    ck("def configure_db" in src, f"{name}: configure_db")
    ck("def migrate_file_to_db" in src, f"{name}: migrate_file_to_db")
    ck("DEFAULT_STORE" in src, f"{name}: 文件后端保留（备份/离线）")
app_src = Path("app.py").read_text(encoding="utf-8-sig")
ck("account_anchors, \"sa_account_anchors\"" in app_src.replace("'", '"')
   or "sa_account_anchors" in app_src, "app: 锚点表接线")
ck("sa_broker_cash_flows" in app_src, "app: 转账表接线")
ck("sa_watch_anchor_targets/bindings" in app_src, "app: 锚定配置表接线")
ck("_mod.configure_db(get_conn)" in app_src, "app: 启动注入 DB 工厂")
ck("_mod.configure_db(None)" in app_src, "app: DB 失败回退文件后端")
ck("[init_db]" in app_src and "落库 DDL 跳过" in app_src, "app: DDL 拼接容错")

print(f"\n===== watch_sidecar_db_test: {PASS}/{PASS + FAIL} =====")
if FAIL:
    sys.exit(1)
print("ALL PASS")
