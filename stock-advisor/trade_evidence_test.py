"""交易记录截图存证（2026-12-13 需求 id 8）离线测试。

红线：
- **不连库**：get_conn 全 mock。app.py 一 import 就会 init_db() 建表连 PG（AGENTS.md 老坑），
  所以端点用 AST 从 app.py 里抽出来跑，绝不 import 整个 app。
- **不烧钱**：不发任何网络请求。
- **不碰生产台账**：存证目录指向临时目录，跑完还原。

假表语义提醒（2026-12-13 真机自检踩过）：
`UPDATE ... RETURNING x` 返回的是**改完之后的新值**，不是旧值。
第一版假游标是「手写返回值」的，把这个坑完全掩盖了 —— 摘掉截图时按新值（空串）
去删文件，文件永远删不掉。所以假表必须按真 PG 语义跑，不能喂答案。
"""
from __future__ import annotations

import ast
import pathlib
import tempfile
import threading
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import BaseModel, Field

import trade_evidence

ROOT = pathlib.Path(__file__).resolve().parent
PASS = [0]
FAIL = []

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def ck(cond, label):
    if not cond:
        FAIL.append(label)
        print("  FAIL " + label)
        return False
    PASS[0] += 1
    print("  ok  " + label)
    return True


# ---------------- 迷你假表（语义对齐真 PG，别喂答案） ----------------
class FakeDB:
    """只实现 sa_trades 里 img_name 相关的几条语句。"""

    def __init__(self, rows=None):
        self.rows = {int(r["id"]): dict(r) for r in (rows or [])}
        self.next_id = (max(self.rows) + 1) if self.rows else 1000
        self.calls = []
        self._res = None
        self.rowcount = 0

    def execute(self, sql, params=None):
        sql1 = " ".join(str(sql).split())
        self.calls.append((sql1, params))
        p = list(params or [])
        self._res = None
        self.rowcount = 0
        if sql1.startswith("SELECT COUNT(*) FROM sa_trades WHERE img_name"):
            n = sum(1 for r in self.rows.values() if r.get("img_name") == p[0])
            self._res = (n,)
            self.rowcount = 1
        elif sql1.startswith("SELECT img_name FROM sa_trades WHERE id"):
            row = self.rows.get(int(p[0]))
            self._res = (row["img_name"],) if row else None
            self.rowcount = 1 if row else 0
        elif sql1.startswith("SELECT img_name FROM sa_trades WHERE code"):
            got = [(r["img_name"],) for r in self.rows.values() if r.get("code") == p[0]]
            self._res = got
            self.rowcount = len(got)
        elif sql1.startswith("UPDATE sa_trades SET img_name = %s WHERE id"):
            row = self.rows.get(int(p[1]))
            if row is not None:
                row["img_name"] = p[0]
                self.rowcount = 1
        elif sql1.startswith("UPDATE sa_trades SET img_name = '' WHERE id"):
            row = self.rows.get(int(p[0]))
            if row is not None:
                row["img_name"] = ""
                self._res = ("",)      # 真 PG：RETURNING 给的是**新值**
                self.rowcount = 1
        elif sql1.startswith("DELETE FROM sa_trades WHERE id"):
            tid = int(p[0])
            existed = self.rows.pop(tid, None) is not None
            self.rowcount = 1 if existed else 0
        elif sql1.startswith("DELETE FROM sa_trades WHERE code"):
            gone = [k for k, r in self.rows.items() if r.get("code") == p[0]]
            for k in gone:
                del self.rows[k]
            self.rowcount = len(gone)
        elif sql1.startswith("INSERT INTO sa_trades"):
            tid = self.next_id
            self.next_id += 1
            self.rows[tid] = {"id": tid, "code": p[0], "side": p[2], "shares": p[3],
                              "price": p[4], "note": p[5], "strategy_id": p[6],
                              "img_name": p[7]}
            self._res = (tid,)
            self.rowcount = 1
        else:
            raise AssertionError("假表不认识这条 SQL: " + sql1)


class FakeCur:
    def __init__(self, db):
        self.db = db
        self._res = None
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.db.execute(sql, params)
        self._res = self.db._res
        self.rowcount = self.db.rowcount

    def fetchone(self):
        return self._res

    def fetchall(self):
        return self._res if isinstance(self._res, list) else []

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, db):
        self.db = db
        self.cur = FakeCur(db)

    def cursor(self, *a, **k):
        return self.cur

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---------------- 从 app.py 抽出真实端点（不 import app） ----------------
def load_endpoints():
    src = (ROOT / "app.py").read_text(encoding="utf-8-sig")
    tree = ast.parse(src)
    want_f = {"trade_evidence_attach", "trade_evidence_detach",
              "trade_evidence_delete_unused",
              "remove_trade", "remove_holding", "add_trade"}
    want_c = {"EvidenceRefIn", "EvidenceUploadIn", "TradeIn"}
    body = []
    for n in tree.body:
        if isinstance(n, ast.ClassDef) and n.name in want_c:
            body.append(n)
        if isinstance(n, ast.FunctionDef) and n.name in want_f:
            body.append(ast.FunctionDef(name=n.name, args=n.args, body=n.body,
                                         decorator_list=[], returns=n.returns,
                                         type_comment=n.type_comment))
    ns = {
        "HTTPException": HTTPException,
        "BaseModel": BaseModel,
        "Field": Field,
        "trade_evidence": trade_evidence,
        "LOCK": threading.Lock(),
        "daily_pnl": SimpleNamespace(invalidate=lambda *a, **k: None),
        "broker_cash": SimpleNamespace(norm_ts=lambda s: s),
        "_normalize_code": lambda s: s,
        "_stock_names": lambda codes: {},
        "_query_trades": lambda code=None, start=None, end=None: [],
        "calc_position": lambda trades: {},
        "datetime": __import__("datetime").datetime,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])),
                 "<app.py extracted>", "exec"), ns)
    return ns


def with_tmp_evidence(fn):
    """把存证目录指到临时目录，跑完还原。"""
    old = trade_evidence.EVIDENCE_DIR
    with tempfile.TemporaryDirectory() as td:
        trade_evidence.EVIDENCE_DIR = pathlib.Path(td)
        try:
            return fn(pathlib.Path(td))
        finally:
            trade_evidence.EVIDENCE_DIR = old


# ---------------- ① 模块本体 ----------------
def test_module():
    print("\n[1] trade_evidence 模块")
    with_tmp_evidence(lambda td: _module_body(td))


def _module_body(td):
    name = trade_evidence.save_image(PNG, "png")
    ck(name.endswith(".png"), "save_image 返回 .png 文件名")
    ck(trade_evidence.image_path(name) is not None, "image_path 能找到刚存的图")
    ck(trade_evidence.media_type(name) == "image/png", "media_type 认得 png")
    ck(trade_evidence.media_type("x.bin") == "application/octet-stream",
       "认不出的扩展名不猜成 html")

    for bad, label in [("exe", "拒绝 exe"), ("", "拒绝空扩展名"), ("txt", "拒绝 txt")]:
        try:
            trade_evidence.save_image(PNG, bad)
            ck(False, label)
        except ValueError:
            ck(True, label)

    try:
        trade_evidence.save_image(b"", "png")
        ck(False, "拒绝空文件")
    except ValueError:
        ck(True, "拒绝空文件")

    try:
        trade_evidence.save_image(b"0" * (trade_evidence.MAX_BYTES + 1), "png")
        ck(False, "拒绝超大文件")
    except ValueError:
        ck(True, "拒绝超大文件")

    try:
        trade_evidence.save_image(b"not an image at all", "png")
        ck(False, "拒绝非图片内容（魔数不符）")
    except ValueError:
        ck(True, "拒绝非图片内容（魔数不符）")

    ck(trade_evidence.image_path("../app.py") is None, "挡掉 ../ 路径穿越")
    ck(trade_evidence.image_path("a/b.png") is None, "挡掉子目录穿越")
    ck(trade_evidence.image_path("") is None, "空文件名返回 None")
    ck(trade_evidence.image_path("nope.png") is None, "不存在的文件返回 None")

    ck(trade_evidence.delete_image(name) is True, "delete_image 删掉文件")
    ck(trade_evidence.delete_image(name) is False, "delete_image 幂等（已删返回 False）")

    src = td / "chat-upload.png"
    src.write_bytes(PNG)
    n2 = trade_evidence.copy_in(src)
    ck(trade_evidence.image_path(n2) is not None, "copy_in 复制出可访问的存证文件")
    ck(src.exists(), "copy_in 不动源文件（聊天附件还在）")
    ck(n2 != src.name, "copy_in 换了自己的文件名")


# ---------------- ② app.py 接线（源码断言） ----------------
def test_wiring():
    print("\n[2] app.py 接线")
    src = (ROOT / "app.py").read_text(encoding="utf-8-sig")
    ck("ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS img_name VARCHAR(160)" in src,
       "DDL 有 img_name 的幂等迁移")
    ck('"t.img_name, "' in src, "_query_trades 查了 img_name")
    ck('img_name: str = Field(default="", max_length=160' in src,
       "TradeIn 有 img_name 字段")
    ck("strategy_id, img_name)" in src, "INSERT 语句带上了 img_name")
    ck('r["img_url"]' in src, "列表返回 img_url（前端直接拼 URL）")
    ck("trade_evidence.image_path(trade.img_name) is None" in src,
       "记一笔会校验截图真实存在")

    i_up = src.index('@app.post("/api/trades/evidence/upload")')
    i_ad = src.index('@app.post("/api/trades/evidence/adopt")')
    i_at = src.index('@app.post("/api/trades/{trade_id}/evidence")')
    ck(i_up < i_at, "静态 evidence 路由声明在 {trade_id} 路由之前（否则 evidence 被当 int 解析 → 422）")
    ck(i_ad < i_at, "adopt 路由也在 {trade_id} 路由之前")
    i_del_unused = src.index('@app.delete("/api/trades/evidence/{name}")')
    i_del_trade = src.index('@app.delete("/api/trades/{trade_id}/evidence")')
    ck(i_del_unused < i_del_trade,
       "删未引用存证的 DELETE 路由也要排在 {trade_id} 路由之前（段数一样）")

    seg_trade = src[src.index("def remove_trade"):src.index("def remove_holding")]
    ck("trade_evidence.delete_image" in seg_trade, "删交易会连带删掉存证文件")
    seg_hold = src[src.index("def remove_holding"):src.index("def remove_holding") + 1400]
    ck("trade_evidence.delete_image" in seg_hold, "清账会连带删掉这批流水的存证文件")

    seg_detach = src[src.index("def trade_evidence_detach"):
                     src.index("def trade_evidence_detach") + 1200]
    ck("RETURNING img_name" not in seg_detach,
       "摘掉不能再用 UPDATE...RETURNING 取旧文件名（返回的是新值，文件删不掉）")


# ---------------- ③ 端点行为（AST 抽取 + 迷你假表） ----------------
def test_endpoints():
    print("\n[3] 端点行为")
    with_tmp_evidence(lambda td: _endpoint_body(td))


def _endpoint_body(td):
    ns = load_endpoints()
    attach = ns["trade_evidence_attach"]
    detach = ns["trade_evidence_detach"]
    delete_unused = ns["trade_evidence_delete_unused"]
    remove_trade = ns["remove_trade"]
    remove_holding = ns["remove_holding"]
    add_trade = ns["add_trade"]
    RefIn = ns["EvidenceRefIn"]
    TradeIn = ns["TradeIn"]

    # ---- 补挂：挂上 + 旧文件被清掉 ----
    new_name = trade_evidence.save_image(PNG, "png")
    old_name = trade_evidence.save_image(PNG, "png")
    db = FakeDB([{"id": 7, "code": "600519", "img_name": old_name}])
    ns["get_conn"] = lambda: FakeConn(db)
    r = attach(7, RefIn(name=new_name))
    ck(r["img_name"] == new_name and r["ok"], "补挂返回新文件名")
    ck(db.rows[7]["img_name"] == new_name, "补挂写进了 img_name 列")
    ck(trade_evidence.image_path(old_name) is None, "换挂后旧存证文件被删（不留孤儿）")
    ck(trade_evidence.image_path(new_name) is not None, "新存证文件还在")

    # ---- 补挂：交易不存在 / 图不存在 ----
    db2 = FakeDB()
    ns["get_conn"] = lambda: FakeConn(db2)
    try:
        attach(999, RefIn(name=new_name))
        ck(False, "交易不存在要报 404")
    except HTTPException as e:
        ck(e.status_code == 404, "交易不存在要报 404")

    try:
        attach(7, RefIn(name="t-nope.png"))
        ck(False, "图片不存在要报 404")
    except HTTPException as e:
        ck(e.status_code == 404, "图片不存在要报 404")

    # ---- 摘掉：清列 + 真把文件删掉 ----
    db3 = FakeDB([{"id": 7, "code": "600519", "img_name": new_name}])
    ns["get_conn"] = lambda: FakeConn(db3)
    r = detach(7)
    ck(r["ok"] and r["img_name"] == "", "摘掉后 img_name 清空")
    ck(db3.rows[7]["img_name"] == "", "摘掉后列确实被清空")
    ck(trade_evidence.image_path(new_name) is None,
       "摘掉时文件真的删了（UPDATE...RETURNING 那个坑的回归测试）")

    # ---- 删掉「还没被引用」的存证图（预览条上的移除） ----
    orphan = trade_evidence.save_image(PNG, "png")
    db_o = FakeDB()
    ns["get_conn"] = lambda: FakeConn(db_o)
    r = delete_unused(orphan)
    ck(r["deleted"] is True, "未被引用的存证图可以删")
    ck(trade_evidence.image_path(orphan) is None, "删完文件真没了")

    r = delete_unused(orphan)
    ck(r["ok"] and r["deleted"] is False, "删已经不在的图不报错（幂等）")

    used = trade_evidence.save_image(PNG, "png")
    db_u = FakeDB([{"id": 9, "code": "600519", "img_name": used}])
    ns["get_conn"] = lambda: FakeConn(db_u)
    try:
        delete_unused(used)
        ck(False, "已被交易引用的存证图不许直接删")
    except HTTPException as e:
        ck(e.status_code == 409, "已被交易引用的存证图不许直接删（409）")
    ck(trade_evidence.image_path(used) is not None, "被引用的图还在")

    # ---- 删交易：行 + 文件一起没 ----
    keep = trade_evidence.save_image(PNG, "png")
    db4 = FakeDB([{"id": 5, "code": "600519", "img_name": keep}])
    ns["get_conn"] = lambda: FakeConn(db4)
    r = remove_trade(5)
    ck(r["removed"] == 5, "删交易返回 removed")
    ck(5 not in db4.rows, "删交易把行删了")
    ck(trade_evidence.image_path(keep) is None, "删交易连带删掉存证文件")

    # ---- 清账：一批流水 + 一批文件 ----
    f1 = trade_evidence.save_image(PNG, "png")
    f2 = trade_evidence.save_image(PNG, "png")
    db5 = FakeDB([{"id": 1, "code": "600519", "img_name": f1},
                 {"id": 2, "code": "600519", "img_name": f2},
                 {"id": 3, "code": "000001", "img_name": ""}])
    ns["get_conn"] = lambda: FakeConn(db5)
    r = remove_holding("600519")
    ck(r["trades_deleted"] == 2 and r["evidence_deleted"] == 2, "清账报出删了几笔/几个文件")
    ck(list(db5.rows) == [3], "清账只删该股票的流水")
    ck(trade_evidence.image_path(f1) is None and trade_evidence.image_path(f2) is None,
       "清账把这批流水的存证文件都删了")

    # ---- 记一笔：带 img_name 落库 ----
    ev = trade_evidence.save_image(PNG, "png")
    db6 = FakeDB()
    ns["get_conn"] = lambda: FakeConn(db6)
    tr = TradeIn(code="600519", side="buy", shares=100, price=10.0,
                 trade_date="2026-12-13 10:00:00", note="", img_name=ev)
    r = add_trade(tr)
    ck(r["id"] == 1000 and r["img_name"] == ev, "记一笔返回 id 与 img_name")
    ck(db6.rows[1000]["img_name"] == ev, "img_name 真的落库了")

    # ---- 记一笔：截图不存在要拦下 ----
    try:
        add_trade(TradeIn(code="600519", side="buy", shares=100, price=10.0,
                          trade_date="2026-12-13 10:00:00", note="",
                          img_name="t-not-here.png"))
        ck(False, "截图不存在不许记账")
    except HTTPException as e:
        ck(e.status_code == 400, "截图不存在不许记账（400）")


def main():
    print("交易记录截图存证 离线测试")
    test_module()
    test_wiring()
    test_endpoints()
    print("\n%d passed, %d failed" % (PASS[0], len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  FAIL " + f)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
