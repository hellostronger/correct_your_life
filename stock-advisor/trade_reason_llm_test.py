"""trade_reason 蒸馏链路的 LLM 调用回归测试（离线，不连真库、不调真 LLM）。

为什么单独一个文件：上一版 `distil_now` 把 prompt 当第一个位置参数传给
`llm_advisor.ask(system, user, ...)`，同时又用关键字传了 `system=` ——
运行时才炸 `TypeError: ask() got multiple values for argument 'system'`。
纯逻辑测试注入的是 `ask_fn(prompt)`，**根本走不到这行**，所以离线全绿、生产才炸。

这个文件的做法：注入一个**签名与真 llm_advisor.ask 完全一致**的桩模块，
再走 `distil_now(ask_fn=None)` 的默认分支 —— 参数绑错会当场 TypeError。

跑法：python trade_reason_llm_test.py
"""
from __future__ import annotations

import sys
import types
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trade_reason as TR  # noqa: E402

N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError(f"#{N} {label}")


# ---------------- 假连接（够用即可：只回答蒸馏要用的几条 SQL） ----------------
TRADE_ROWS = [
    (1, "600737", datetime(2026, 12, 11, 14, 11), "sell", 100, 12.74, "",
     "高抛到12.74，先落袋一部分利润", ""),
    (2, "600737", datetime(2026, 12, 11, 15, 12), "buy", 100, 12.56, "",
     "等回调到均线附近接回", ""),
]


class _Cur:
    def __init__(self, store):
        self.store = store
        self.rowcount = 0
        self._out = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=()):
        s = " ".join(str(sql).split())
        self.store["sqls"].append(s)
        if "FROM sa_trades" in s and "img_name" in s:
            self._out = list(TRADE_ROWS)
        else:
            self._out = []

    def executemany(self, sql, rows):
        self.store["sqls"].append(" ".join(str(sql).split()))
        self.store["inserts"].extend([tuple(r) for r in rows])
        self.rowcount = len(rows)

    def fetchall(self):
        return self._out

    def fetchone(self):
        return self._out[0] if self._out else None


class _Conn:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cur(self.store)

    def commit(self):
        self.store["commits"] += 1


# ---------------- 桩 llm_advisor：签名必须与真的一模一样 ----------------
CALLS = []

LESSONS_JSON = """[
  {"title": "回调接回要等均线", "scope": "general", "code": "", "side": "",
   "pattern": "卖出后当天回调再接回", "rule": "等回调到均线附近再接回",
   "evidence": "#1 #2", "sample_count": 2, "win_count": 1}
]"""


def _fake_ask(system, user, conf=None, max_tokens=0, thinking=True, task=""):
    """签名照抄 llm_advisor.ask(system, user, conf=None, max_tokens=0,
    thinking=True, task="") —— 少一个参数或顺序不同都会在这里炸。
    """
    CALLS.append({"system": system, "user": user, "conf": conf,
                  "max_tokens": max_tokens, "thinking": thinking, "task": task})
    return LESSONS_JSON


def _install_stubs(store):
    la = types.ModuleType("llm_advisor")
    la.ask = _fake_ask
    la.load_llm_conf = lambda: {"model": "stub-model", "api_key": "stub"}
    sys.modules["llm_advisor"] = la
    ap = types.ModuleType("app")
    ap.get_conn = lambda: _Conn(store)
    sys.modules["app"] = ap


def main():
    print("1. 蒸馏默认分支：llm_advisor.ask 参数绑定")
    store = {"sqls": [], "inserts": [], "commits": 0}
    _install_stubs(store)
    CALLS.clear()
    res = TR.distil_now(ask_fn=None)
    ck(res.get("ok") is True, "蒸馏走通（没被 TypeError 打断）：%s" % res.get("error"))
    ck(len(CALLS) == 1, "恰好调了一次 LLM")
    call = CALLS[0]
    ck(call["system"] == TR.DISTILL_SYSTEM,
       "system 位传的是蒸馏系统提示词（不是 prompt）")
    ck(call["user"] and "#1" in call["user"] and "高抛到12.74" in call["user"],
       "user 位传的是含样本的 prompt")
    ck(call["conf"] is not None and call["conf"].get("model") == "stub-model",
       "conf 传进去了")
    ck(call["task"] == "standard", "用了 standard 档位")
    ck(res.get("lessons") == 1, "解析出 1 条教训")
    ck(len(store["inserts"]) == 1, "教训落库 1 行")
    ck(store["commits"] >= 1, "落库后 commit 过")
    ck(any("INSERT INTO sa_trade_lessons" in s for s in store["sqls"]),
       "写的是 sa_trade_lessons 表")

    print("2. 样本为空时如实跳过（不调 LLM）")
    global TRADE_ROWS
    saved = TRADE_ROWS
    TRADE_ROWS = []
    store2 = {"sqls": [], "inserts": [], "commits": 0}
    _install_stubs(store2)
    CALLS.clear()
    res2 = TR.distil_now(ask_fn=None)
    ck(res2.get("skipped") is True, "没有理由 → skipped")
    ck(not CALLS, "没有理由就不该调 LLM")
    TRADE_ROWS = saved

    print("3. 模型返回不可解析时如实报错，不写库")
    global LESSONS_JSON
    saved2 = LESSONS_JSON
    LESSONS_JSON = "今天天气不错，我们随便聊聊。"
    store3 = {"sqls": [], "inserts": [], "commits": 0}
    _install_stubs(store3)
    res3 = TR.distil_now(ask_fn=None)
    ck(res3.get("ok") is False and res3.get("lessons") == 0, "如实报错")
    ck(not store3["inserts"], "没写库")
    LESSONS_JSON = saved2

    print("\n全部通过：%d 项" % N)


if __name__ == "__main__":
    main()
