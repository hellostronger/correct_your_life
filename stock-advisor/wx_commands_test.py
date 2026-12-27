# -*- coding: utf-8 -*-
"""wx_commands 离线测试：指令归一化 + 只读指令分发（不联网、不连库、不 import app）。

跑法：python stock-advisor/wx_commands_test.py

重点盯四件事：
  1. 「超跌」「超跌 600839」「新鲜度」「数据」都能被 canonical 认出；
  2. 自由文本**不能**被误判成指令（识别刻意保守）；
  3. 只读指令出错时返回**错误文本**而不是抛异常
     （一条坏消息不能把微信链路打断）；
  4. 超跌文案在**缺数据**时必须说「判不了」——
     不能显示成「不成立（0 分）」（缺数据 ≠ 中性分）。
"""
from __future__ import annotations

import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import data_freshness      # noqa: E402
import oversold            # noqa: E402
import wx_commands         # noqa: E402

N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError("#%d %s" % (N, label))


class _FakeCur:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, sql, args=None):
        self.sql = sql

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, rows=()):
        self.rows = rows

    def cursor(self):
        return _FakeCur(self.rows)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeApp:
    """假装是 app 模块（只实现 wx_commands 真正碰到的成员）。"""

    def __init__(self, rows=(), boom=False):
        self.rows = rows
        self.boom = boom
        self.calls = []
        self.oversold = oversold
        self.data_freshness = data_freshness

    def get_conn(self):
        return _FakeConn(self.rows)

    def _oversold_result(self, code, as_of=""):
        if self.boom:
            raise RuntimeError("8686 炸了")
        self.calls.append(("oversold", code))
        return {"code": code, "ok": False, "score": 0, "dims": {},
                "why": "库里没有 %s 的价格序列（截止 2026-12-28）" % code,
                "data_missing": ["self_drop"], "peer_count": 0, "data_date": ""}

    def _data_freshness_result(self):
        if self.boom:
            raise RuntimeError("8686 炸了")
        self.calls.append(("freshness", ""))
        return {"markets": [{"market": "a", "last_trading_day": "2026-12-25",
                              "tables": [{"table": "sa_market_kline",
                                          "label": "日K", "ok": 48,
                                          "stale": [], "not_applicable": []}]}],
                "stale_total": 0}


def deps_of(app):
    return {"get_conn": app.get_conn, "app": app}


# ---------------- 1. 指令归一化 ----------------
print("1. 指令归一化")
ck(wx_commands.canonical("超跌") == "超跌", "「超跌」认得出")
ck(wx_commands.canonical("超跌 600839") == "超跌", "「超跌 600839」归一到超跌")
ck(wx_commands.canonical("新鲜度") == "新鲜度", "「新鲜度」认得出")
ck(wx_commands.canonical("数据") == "新鲜度", "「数据」是新鲜度的别名")
ck(wx_commands.canonical("") is None, "空消息不是指令")
ck(wx_commands.canonical("帮我看看超跌怎么样") is None, "自由文本不被误判成指令")
ck(wx_commands.canonical("超跌ABC") is None, "代码不合法不当指令")
ck("超跌" in wx_commands.ALIASES.values()
   and "新鲜度" in wx_commands.ALIASES.values(), "别名表登记了超跌/新鲜度")
ck("超跌" in wx_commands.HELP_TEXT and "新鲜度" in wx_commands.HELP_TEXT,
   "帮助里写了这两条")
ck("超跌" in wx_commands._READONLY and "新鲜度" in wx_commands._READONLY,
   "两条都是只读指令（不花钱、不写文件）")

# ---------------- 2. 只读指令分发 ----------------
print("2. 只读指令分发")
app = _FakeApp(rows=[("600839", "四川长虹", "成立", 75)])
out = wx_commands.handle(deps_of(app), "u1", "超跌 600839")
ck(out is not None and "600839" in out, "「超跌 600839」返回那只票的判定")
ck(app.calls and app.calls[0] == ("oversold", "600839"), "确实调了 _oversold_result")
ck("判不了" in out, "缺数据要说判不了，不能说成不成立")

out = wx_commands.handle(deps_of(app), "u1", "超跌")
ck(out is not None and "600839" in out and "四川长虹" in out,
   "「超跌」列接回监控里的票")
ck("成立" in out, "列出已落库的判定结论")

out = wx_commands.handle(deps_of(app), "u1", "新鲜度")
ck(out is not None and "数据新鲜度巡检" in out, "「新鲜度」返回巡检文案")
out = wx_commands.handle(deps_of(app), "u1", "数据")
ck(out is not None and "数据新鲜度巡检" in out, "「数据」同义")

# ---------------- 3. 出错要返回文本 ----------------
print("3. 出错不炸链路")
boom = _FakeApp(boom=True)
out = wx_commands.handle(deps_of(boom), "u1", "超跌 600839")
ck(out is not None and "出错" in out, "超跌出错返回错误文本")
out = wx_commands.handle(deps_of(boom), "u1", "新鲜度")
ck(out is not None and "出错" in out, "新鲜度出错返回错误文本")

# ---------------- 4. 文案口径 ----------------
print("4. 文案口径")
txt = oversold.format_oversold({"code": "999999", "dims": {},
                                 "why": "库里没有价格序列"})
ck("判不了" in txt, "无数据时写判不了")
ck("不成立（0 分）" not in txt, "缺数据不能显示成不成立（0 分）")

txt = oversold.format_oversold({
    "code": "600839", "ok": True, "score": 75,
    "dims": {"self_drop": {"ok": True, "data_ok": True, "why": "20 日回撤 -39%"},
             "peer_relative": {"ok": True, "data_ok": True, "why": "比同行多跌 10 点"},
             "valuation": {"ok": False, "data_ok": True, "why": "PE 在 96.8% 分位"}},
    "cycle_peak": {"ok": False, "data_ok": True, "why": "盈利分位 1.4%"},
    "data_date": "2026-12-25", "peer_count": 80})
ck("超跌成立（75 分）" in txt, "成立时给分数")
ck("自身跌幅：成立" in txt and "同行相对：成立" in txt, "维度结论写出来")
ck("自身估值：不成立" in txt, "估值维度不成立要写出来")
ck("周期顶部：不成立" in txt, "周期顶部结论写出来")
ck("数据截至 2026-12-25" in txt, "标出数据截至日")

txt = data_freshness.format_freshness({"markets": [], "stale_total": 0})
ck("数据新鲜度巡检" in txt and "合计数据停留 0 项" in txt, "新鲜度文案给合计")

print()
print("wx_commands_test: %d/%d 全过" % (N, N))
