# -*- coding: utf-8 -*-
"""交易记录「矫正」离线测试（2026-12-13 用户「除了记账，还要包含矫正」）。

红线：
- **不连库**：app.py 一 import 就 init_db() 建表连 PG（AGENTS.md 老坑），所以端点
  用 AST 从 app.py 里抽出来跑（沿用 trade_evidence_test.py 的路子），绝不 import app。
- **不烧钱**：不发任何网络请求。
- **不碰生产台账**：留痕文件指到临时目录，跑完还原。

假表语义提醒（2026-12-13 真机自检踩过）：
`UPDATE ... RETURNING x` 返回的是**改完之后的新值**，不是旧值；
UPDATE 的 SET 子句要真按「第几个占位符对应哪一列」赋值，不能「手写返回值」喂答案。
"""
from __future__ import annotations

import ast
import importlib.util
import pathlib
import tempfile
import threading
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import BaseModel, Field

import trade_amend

ROOT = pathlib.Path(__file__).resolve().parent
PASS = [0]
FAIL = []


def ck(cond, label):
    if not cond:
        FAIL.append(label)
        print("  FAIL " + label)
        return False
    PASS[0] += 1
    print("  ok  " + label)
    return True


def raises(fn, exc=HTTPException, status=None):
    try:
        fn()
    except exc as e:
        if status is not None:
            got = getattr(e, "status_code", None)
            if got != status:
                print("  FAIL 期望 %s，实际 %s" % (status, got))
                FAIL.append("状态码不符")
                return None
        return e
    except Exception as e:  # noqa: BLE001
        print("  FAIL 抛了 %s: %s" % (type(e).__name__, e))
        FAIL.append("异常类型不符")
        return None
    return None


# ---------------- 迷你假表（语义对齐真 PG，别喂答案） ----------------
class FakeDB:
    """只实现 sa_trades 里跟矫正有关的几条语句。"""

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
        if sql1.startswith("SELECT id, code, trade_date, side, shares, price, note, img_name"):
            row = self.rows.get(int(p[0]))
            if row is not None:
                self._res = (row["id"], row["code"], row["trade_date"], row["side"],
                             row["shares"], row["price"], row["note"], row["img_name"])
            self.rowcount = 1 if row is not None else 0
        elif sql1.startswith("UPDATE sa_trades SET"):
            sets, where = sql1[len("UPDATE sa_trades SET "):].split(" WHERE ")
            cols = [seg.split("=")[0].strip() for seg in sets.split(",")]
            row = self.rows.get(int(p[-1]))
            if row is not None:
                for i, col in enumerate(cols):
                    row[col] = p[i]          # 真 PG：SET 按占位符顺序赋值
                self.rowcount = 1
        elif sql1.startswith("DELETE FROM sa_trades WHERE id"):
            tid = int(p[0])
            existed = self.rows.pop(tid, None) is not None
            self.rowcount = 1 if existed else 0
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
def load_endpoints(holder):
    """holder: {'db': FakeDB}，get_conn / _query_trades 都从这里取数据。"""
    src = (ROOT / "app.py").read_text(encoding="utf-8-sig")
    tree = ast.parse(src)
    want_f = {"calc_position", "amend_trade"}
    want_c = {"TradeAmendIn"}
    body = []
    for n in tree.body:
        if isinstance(n, ast.ClassDef) and n.name in want_c:
            body.append(n)
        if isinstance(n, ast.FunctionDef) and n.name in want_f:
            body.append(ast.FunctionDef(name=n.name, args=n.args, body=n.body,
                                         decorator_list=[], returns=n.returns,
                                         type_comment=n.type_comment))

    def _get_conn():
        return FakeConn(holder["db"])

    def _query_trades(code=None, start=None, end=None):
        rows = [dict(r) for r in holder["db"].rows.values()
                if not code or r.get("code") == code]
        rows.sort(key=lambda r: (r["trade_date"], r["id"]))
        for r in rows:
            r["price"] = float(r["price"])
        return rows

    invalidated = []
    ns = {
        "HTTPException": HTTPException,
        "BaseModel": BaseModel,
        "Field": Field,
        "trade_amend": trade_amend,
        "LOCK": threading.Lock(),
        "daily_pnl": SimpleNamespace(invalidate=lambda *a, **k: invalidated.append(1)),
        "get_conn": _get_conn,
        "_query_trades": _query_trades,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])),
                 "<app.py extracted>", "exec"), ns)
    ns["_invalidated"] = invalidated
    return ns


def row(tid, code, ts, side, shares, price, note="", img=""):
    return {"id": tid, "code": code, "trade_date": ts, "side": side,
            "shares": shares, "price": price, "note": note, "img_name": img}


# ---------------- ① 纯逻辑 ----------------
def test_module():
    print("\n[1] trade_amend 纯逻辑")

    ck(trade_amend.ts_str("2026-12-11 13:05:25") == "2026-12-11 13:05:25",
       "ts_str 认得全串")
    ck(trade_amend.ts_str("") == "", "ts_str 空串返回空")
    ck(trade_amend.ts_str("2026-12-11") == "2026-12-11 00:00:00",
       "ts_str 纯日期补 00:00:00（与台账同一套归一）")

    ck(trade_amend.split_ts("2026-12-11 13:05:25") == ("2026-12-11", "13:05:25"),
       "split_ts 拆整串")
    ck(trade_amend.split_ts("2026-12-11") == ("2026-12-11", ""), "split_ts 纯日期")
    ck(trade_amend.split_ts("13:05") == ("", "13:05"), "split_ts 纯时刻")
    ck(trade_amend.split_ts("abc") == ("", ""), "split_ts 认不出返回空")

    ck(trade_amend.merge_ts("2026-12-11 13:05:25", "13:07:00")
       == ("2026-12-11 13:07:00", ""), "merge_ts 只换时刻、日期沿用")
    ck(trade_amend.merge_ts("2026-12-11 13:05:25", "2026-12-12")
       == ("2026-12-12 13:05:25", ""), "merge_ts 只换日期、时刻沿用")
    ck(trade_amend.merge_ts("2026-12-11 13:05:25", "2026-12-12 09:30:00")
       == ("2026-12-12 09:30:00", ""), "merge_ts 整串替换")
    ck(trade_amend.merge_ts("2026-12-11 13:05:25", "")[1] != "", "merge_ts 空值报错")
    ck(trade_amend.merge_ts("2026-12-11 13:05:25", "乱写")[1] != "", "merge_ts 乱格式报错")
    ck(trade_amend.merge_ts("2026-12-11 13:05:25", "25:00:00")[1] != "",
       "merge_ts 小时越界报错")

    ck(trade_amend.shift_ts("2026-12-11 13:05:25", 90) == ("2026-12-11 13:06:55", ""),
       "shift_ts 正偏移")
    ck(trade_amend.shift_ts("2026-12-11 13:05:25", -90) == ("2026-12-11 13:03:55", ""),
       "shift_ts 负偏移")

    base = {"trade_date": "2026-12-11 13:05:25", "price": 215.0, "shares": 20,
            "side": "sell", "note": "微信发图录入（成交明细截图）"}

    ch, err = trade_amend.normalize_patch(base, {"trade_date": "13:05:40"})
    ck(err == "" and ch == {"trade_date": "2026-12-11 13:05:40"},
       "normalize_patch 只给时刻 → 改时刻、其余不动")
    ch, err = trade_amend.normalize_patch(base, {"delta_seconds": 15})
    ck(err == "" and ch == {"trade_date": "2026-12-11 13:05:40"},
       "normalize_patch 偏移秒数")
    ch, err = trade_amend.normalize_patch(base, {"trade_date": "13:05:40", "delta_seconds": 15})
    ck(err != "" and ch == {}, "normalize_patch 时刻与偏移二选一")
    ch, err = trade_amend.normalize_patch(base, {"price": 215.3})
    ck(err == "" and ch == {"price": 215.3}, "normalize_patch 改价")
    ch, err = trade_amend.normalize_patch(base, {"price": 0})
    ck(err != "" and ch == {}, "normalize_patch 价必须 > 0")
    ch, err = trade_amend.normalize_patch(base, {"shares": 0})
    ck(err != "" and ch == {}, "normalize_patch 股数必须 > 0")
    ch, err = trade_amend.normalize_patch(base, {"side": "乱写"})
    ck(err != "" and ch == {}, "normalize_patch 方向只认 buy/sell")
    ch, err = trade_amend.normalize_patch(base, {"side": "SELL"})
    ck(err != "" and ch == {}, "normalize_patch 同值不算改动（大小写归一后相同）→ 报『没东西可改』")
    ch, err = trade_amend.normalize_patch(base, {"note": "x" * 256})
    ck(err != "" and ch == {}, "normalize_patch 备注超 255 报错")
    ch, err = trade_amend.normalize_patch(base, {"price": 215.0})
    ck(err != "" and "一样" in err, "normalize_patch 没真改动要报错")
    ch, err = trade_amend.normalize_patch(base, {"price": 215.3, "shares": 30,
                                                 "trade_date": "13:07:00"})
    ck(err == "" and len(ch) == 3, "normalize_patch 可同时改多个字段")

    s = trade_amend.describe_changes(base, {"trade_date": "2026-12-11 13:07:00",
                                            "side": "buy"})
    ck("→" in s and "买入" in s and "卖出" in s, "describe_changes 复述改了什么")

    rows = [
        row(1, "00100", "2026-12-11 13:05:25", "sell", 20, 215.0),
        row(2, "00100", "2026-12-12 10:00:00", "sell", 20, 215.0),
        row(3, "00100", "2026-12-11 10:00:00", "buy", 20, 216.0),
    ]
    tgt = {"code": "00100", "day": "2026-12-11", "side": "sell", "shares": 20, "price": 215.0}
    dup = trade_amend.find_duplicate(rows, 99, tgt)
    ck(dup is not None and dup["id"] == 1, "find_duplicate 认得出撞车")
    ck(trade_amend.find_duplicate(rows, 1, tgt) is None, "find_duplicate 排除自己")
    tgt2 = dict(tgt, day="2026-12-13")
    ck(trade_amend.find_duplicate(rows, 99, tgt2) is None, "find_duplicate 不同日不算撞")
    tgt3 = dict(tgt, side="buy")
    ck(trade_amend.find_duplicate(rows, 99, tgt3) is None, "find_duplicate 不同向不算撞")

    # 留痕文件（append-only）
    with tempfile.TemporaryDirectory() as td:
        old = trade_amend.AUDIT_PATH
        trade_amend.AUDIT_PATH = pathlib.Path(td) / "trade_amends.jsonl"
        try:
            trade_amend.append_audit({"trade_id": 1, "summary": "a"})
            trade_amend.append_audit({"trade_id": 2, "summary": "b"})
            got = trade_amend.read_audit(10)
            ck(len(got) == 2 and got[-1]["trade_id"] == 2, "append_audit/read_audit 往返")
            ck(bool(got[0].get("ts")), "留痕带时间戳")
            ck(trade_amend.read_audit(1) == got[-1:], "read_audit 支持条数限制")
        finally:
            trade_amend.AUDIT_PATH = old


# ---------------- ② app.py 端点 ----------------
def _tmp_audit(fn):
    """把留痕文件指到临时目录，跑完还原（别往仓库 data/ 里写测试垃圾）。"""
    def wrapper():
        old = trade_amend.AUDIT_PATH
        with tempfile.TemporaryDirectory() as td:
            trade_amend.AUDIT_PATH = pathlib.Path(td) / "trade_amends.jsonl"
            try:
                fn()
            finally:
                trade_amend.AUDIT_PATH = old
    return wrapper


@_tmp_audit
def test_endpoint():
    print("\n[2] app.py 矫正端点")
    db = FakeDB([
        row(10, "00100", "2026-12-10 10:00:00", "buy", 100, 100.0, "建仓"),
        row(11, "00100", "2026-12-11 13:05:25", "sell", 20, 215.0,
            "微信发图录入（成交明细截图）", "t1.jpg"),
    ])
    holder = {"db": db}
    ns = load_endpoints(holder)
    amend = ns["amend_trade"]
    Model = ns["TradeAmendIn"]

    # 2.1 改成交时刻（只给时刻）
    out = amend(11, Model(trade_date="13:07:00", reason="截图看错分钟"))
    ck(out["ok"] is True, "改时刻成功")
    ck(db.rows[11]["trade_date"] == "2026-12-11 13:07:00", "库里那行时刻真的改了")
    ck(db.rows[11]["img_name"] == "t1.jpg", "**截图存证没被改动**（改不是删了重记）")
    ck(db.rows[10]["trade_date"] == "2026-12-10 10:00:00", "别的行没被动")
    ck("13:07:00" in out["summary"], "返回里有中文摘要")
    ck(len(ns["_invalidated"]) == 1, "改完让盈亏日历失效")

    # 2.2 留痕
    audit = trade_amend.read_audit(5)
    ck(len(audit) == 1 and audit[0]["trade_id"] == 11, "改完写了留痕")
    ck(audit[0].get("reason") == "截图看错分钟", "留痕带改的理由")
    ck(audit[0]["before"]["trade_date"] == "2026-12-11 13:05:25", "留痕存改前值")
    ck(audit[0]["after"]["trade_date"] == "2026-12-11 13:07:00", "留痕存改后值")

    # 2.3 偏移秒数
    out = amend(11, Model(delta_seconds=30))
    ck(out["ok"] is True and db.rows[11]["trade_date"] == "2026-12-11 13:07:30",
       "delta_seconds 能改时刻")

    # 2.4 没改到东西 → 400
    e = raises(lambda: amend(11, Model(price=215.0)), status=400)
    ck(e is not None and "一样" in str(e.detail), "同值改 → 400 且说清原因")

    # 2.5 非法值 → 400
    e = raises(lambda: amend(11, Model(price=-1)), status=400)
    ck(e is not None, "负价 → 400")
    e = raises(lambda: amend(11, Model(side="买入")), status=400)
    ck(e is not None, "方向不认中文 → 400")

    # 2.6 不存在的 id → 404
    e = raises(lambda: amend(999, Model(price=1.0)), status=404)
    ck(e is not None, "不存在的 id → 404")

    # 2.7 改完账本不合法：把买入改成卖出 200 股（只有 100 股）
    e = raises(lambda: amend(10, Model(side="sell", shares=200)), status=400)
    ck(e is not None and "账本不合法" in str(e.detail), "改成超卖的卖出 → 400")
    ck(db.rows[10]["side"] == "buy", "被拒的改动没写进库")

    # 2.8 撞成重复 → 409
    db2 = FakeDB([
        row(20, "00100", "2026-12-10 10:00:00", "buy", 100, 100.0),
        row(21, "00100", "2026-12-11 13:05:25", "sell", 20, 215.0),
        row(22, "00100", "2026-12-11 13:05:25", "sell", 20, 216.0),
    ])
    ns2 = load_endpoints({"db": db2})
    e = raises(lambda: ns2["amend_trade"](22, ns2["TradeAmendIn"](price=215.0)),
               status=409)
    ck(e is not None and "撞成重复" in str(e.detail), "改成和另一笔一样 → 409")
    ck(db2.rows[22]["price"] == 216.0, "被拒的撞车改动没写进库")

    # 2.9 改备注 / 改价 / 改方向（合法方向）
    out = amend(11, Model(note="微信发图录入（成交明细截图，13:07）", price=216.0))
    ck(out["ok"] is True and db.rows[11]["price"] == 216.0, "改价+改备注")
    ck(db.rows[11]["note"].endswith("13:07）"), "备注真改了")

    # 2.10 股票代码不可改：模型里根本没有 code 字段
    ck("code" not in Model.model_fields, "矫正模型里**没有** code 字段（代码不可改）")
    ck("code" not in Model(trade_date="13:07:00").model_dump(), "载荷里也没有 code")


# ---------------- ③ 接线断言（源码级） ----------------
def test_wiring():
    print("\n[3] 接线断言")
    src = (ROOT / "app.py").read_text(encoding="utf-8-sig")
    ck('@app.patch("/api/trades/{trade_id}")' in src, "app.py 有 PATCH /api/trades/{id}")
    ck("import trade_amend" in src, "app.py import 了 trade_amend")
    seg = src[src.index("def amend_trade"):src.index('@app.delete("/api/holdings/{code}")')]
    ck("trade_amend.normalize_patch" in seg, "端点走了 normalize_patch 校验")
    ck("calc_position(replay)" in seg, "端点重放账本（卖出不能超过持股）")
    ck("trade_amend.find_duplicate" in seg, "端点查撞重复")
    ck("trade_amend.append_audit" in seg, "端点写留痕")
    ck("daily_pnl.invalidate" in seg, "端点让盈亏日历失效")
    ck('for k in ("trade_date", "price", "shares", "side", "note"):' in seg,
       "端点只允许改这 5 个字段（**代码与截图存证不可改**）")
    ck("SET " in seg and "img_name" not in seg.split("UPDATE sa_trades SET")[1].split("WHERE")[0],
       "UPDATE 不碰 img_name（存证原样保留）")

    msrc = (ROOT / "trade_amend.py").read_text(encoding="utf-8-sig")
    mtree = ast.parse(msrc)
    imports = set()
    for n in ast.walk(mtree):
        if isinstance(n, ast.Import):
            imports |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            imports.add((n.module or "").split(".")[0])
    ck("app" not in imports, "trade_amend 不 import app（能离线单测）")
    ck("broker_cash" in imports, "trade_amend 复用台账的时间归一")
    ck(mtree.body and isinstance(mtree.body[0], ast.Expr), "模块有说明性 docstring")
    ck('open(AUDIT_PATH, "a"' in msrc, "留痕是 append-only")
    ck("threading.Lock()" in msrc, "留痕写有锁")


# ---------------- ④ 与记账查重口径一致 ----------------
def test_same_rule_as_recorder():
    print("\n[4] 撞重口径与记账查重一致")
    spec = importlib.util.spec_from_file_location(
        "_sa_trade_recorder", str(ROOT / "mcp" / "trade_recorder.py"))
    tr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tr)
    rows = [
        {"id": 1, "code": "00100", "trade_date": "2026-12-11 13:05:25",
         "side": "sell", "shares": 20, "price": 215.0},
        {"id": 2, "code": "00100", "trade_date": "2026-12-11 09:30:00",
         "side": "sell", "shares": 20, "price": 215.0},
        {"id": 3, "code": "00100", "trade_date": "2026-12-11 13:05:25",
         "side": "sell", "shares": 20, "price": 215.5},
        {"id": 4, "code": "00100", "trade_date": "2026-12-11 13:05:25",
         "side": "buy", "shares": 20, "price": 215.0},
    ]
    for target in [
        {"code": "00100", "day": "2026-12-11", "side": "sell", "shares": 20, "price": 215.0},
        {"code": "00100", "day": "2026-12-11", "side": "sell", "shares": 20, "price": 215.5},
        {"code": "00100", "day": "2026-12-11", "side": "buy", "shares": 20, "price": 215.0},
        {"code": "00100", "day": "2026-12-10", "side": "sell", "shares": 20, "price": 215.0},
    ]:
        payload = {"code": target["code"], "trade_date": target["day"],
                   "side": target["side"], "shares": target["shares"],
                   "price": target["price"]}
        a = trade_amend.find_duplicate(rows, 999, target)
        b = tr.find_duplicate(rows, payload)
        ck((a is None) == (b is None),
           "两套查重口径一致：%s" % payload)


if __name__ == "__main__":
    test_module()
    test_endpoint()
    test_wiring()
    test_same_rule_as_recorder()
    print("\n%d/%d 全过" % (PASS[0], PASS[0] + len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  FAILED: " + f)
        raise SystemExit(1)
