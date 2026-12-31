"""wx_flush_test.py —— 补发口径（2026-12-28 生产实测后改）离线测试。

要钉住的行为（每条都对应今天线上实测到的问题）：
  1. 每轮最多补发 FLUSH_MAX_PER_ROUND 条 —— 出站额度只在用户刚发消息后存在，
     补发一次灌 10 条会把额度吃光，机器人对那条消息的回复反而发不出去；
  2. 失败即停：第一条发不出去就整轮收手，不再把剩下的全试一遍
     （今天 1726 次失败调用就是这么来的，把通道锁在惩罚期里）；
  3. max_send 可覆盖上限；
  4. 接线静态断言：补发必须排在回复之后（wx_inbound.poll_once）。

不连库、不 import app：DB 走假 exec_sql，发送走打桩的 notifier._send_wx_once。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notifier          # noqa: E402
import wx_outbox as OB   # noqa: E402

N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError("#%d %s" % (N, label))


class FakeDB:
    """把 notifier._db_exec 的接口原样实现一份（不 import app）。"""

    def __init__(self):
        self.store = {"rows": [], "next_id": 1}
        self._rows = []

    def exec(self, sql, params=(), fetch=None):
        p = tuple(params or ())
        self._rows = []
        rows = self.store["rows"]
        if "OB:insert" in sql:
            wid = self.store["next_id"]
            self.store["next_id"] += 1
            row = {"id": wid, "uid": p[0], "title": p[1], "content": p[2],
                   "event": p[3], "status": "pending", "attempts": 0,
                   "last_error": "", "created_at": p[4], "expires_at": p[5],
                   "sent_at": None}
            rows.append(row)
            self._rows = [row]
        elif "OB:same" in sql:
            hit = [r for r in rows
                   if r["uid"] == p[0] and r["title"] == p[1]
                   and r["content"] == p[2] and r["status"] == "pending"]
            self._rows = hit[:1]
        elif "OB:pending" in sql:
            sel = [r for r in rows if r["status"] == "pending"]
            sel = sorted(sel, key=lambda r: (r["created_at"] or 0))
            self._rows = sel[: int(p[0])]
        elif "OB:mark_sent" in sql:
            hit = [r for r in rows if r["id"] == p[1] and r["status"] == "pending"]
            for r in hit:
                r["status"] = "sent"
                r["sent_at"] = p[0]
            self._rows = hit
        elif "OB:mark_failed" in sql:
            hit = [r for r in rows if r["id"] == p[1] and r["status"] == "pending"]
            for r in hit:
                r["attempts"] = int(r["attempts"]) + 1
                r["last_error"] = p[0]
            self._rows = hit
        elif "OB:expire" in sql:
            hit = [r for r in rows
                   if r["status"] == "pending" and r["expires_at"]
                   and r["expires_at"] <= p[0]]
            for r in hit:
                r["status"] = "expired"
            self._rows = hit
        elif "OB:trim" in sql:
            pend = [r for r in rows if r["status"] == "pending"]
            pend = sorted(pend, key=lambda r: (r["created_at"] or 0), reverse=True)
            drop = pend[int(p[0]):]
            for r in drop:
                rows.remove(r)
            self._rows = drop
        elif "OB:drop_stale" in sql:
            cutoff = p[1]
            hit = [r for r in rows
                   if r["status"] == "pending" and r["created_at"] <= cutoff]
            for r in hit:
                r["status"] = "dropped"
                r["last_error"] = p[0]
            self._rows = hit
        elif "OB:mark_dropped" in sql:
            hit = [r for r in rows if r["id"] == p[1] and r["status"] == "pending"]
            for r in hit:
                r["status"] = "dropped"
                r["last_error"] = p[0]
            self._rows = hit
        else:
            raise AssertionError("未知 SQL: %s" % (sql[:60],))
        if fetch == "one":
            return self._rows[0] if self._rows else None
        if fetch == "all":
            return list(self._rows)
        return None


def _mk_db(n):
    """造一个 n 条待发消息的假库（用当前时刻，12 小时内不会过期）。"""
    db = FakeDB()
    base = datetime.now(OB._local_tz())
    for i in range(n):
        OB.enqueue(db.exec, uid="u1", title="t%d" % i, content="c%d" % i,
                   event="mp_article", now=base + timedelta(seconds=i))
    return db


_orig_creds = notifier.ilink_creds_ex
_orig_ctx = notifier._context_token_for
_orig_once = notifier._send_wx_once

notifier.ilink_creds_ex = lambda: ({"bot_token": "t", "baseurl": "https://b",
                                    "ilink_user_id": "u1"}, "")
notifier._context_token_for = lambda uid: "ctx-1"

calls = []


def _send_ok(creds, uid, text, ctx):
    calls.append(text)
    return True, ""


def _send_fail(creds, uid, text, ctx):
    calls.append(text)
    return False, "IlinkError: sendmessage ret=-2 errmsg=prepare failed"


# ---------------- 1. 每轮上限 ----------------
print("1. 每轮上限")
db = _mk_db(5)
calls.clear()
notifier._send_wx_once = _send_ok
res = notifier.flush_wx_outbox(limit=20, exec_sql=db.exec)
ck(res["ok"], "补发正常返回")
# 🔴 2026-12-30 用户拍板：默认一次把待发的**全发完**（12-30 积压 45 条、
# 其中 2 条是止损建议，用户整天没收到 ⇒ 不能「每轮 2 条」慢慢磨）。
ck(res["sent"] == 5, "默认一次发完全部待发（5 条）")
ck(len(calls) == 5, "真的全发了（不是先全发再丢弃）")
ck(res["skipped"] == 0, "没有「本轮未试」的残留")
# 上限**仍然可覆盖**（万一将来要保守，把额度留给回复）
db2 = _mk_db(5)
calls.clear()
notifier._send_wx_once = _send_ok
res = notifier.flush_wx_outbox(limit=20, exec_sql=db2.exec, max_send=2)
ck(res["sent"] == 2, "max_send=2 时仍只发 2 条（上限可覆盖）")
ck(len(calls) == 2, "真的只发了 2 条（不是先全发再丢弃）")
ck(res["skipped"] == 3, "剩下 3 条本轮未试")
ck(len(OB.pending(db2.exec, limit=99)) == 3, "未试的仍留在队列里等下一轮")

# ---------------- 2. 失败即停 ----------------
print("2. 失败即停")
db = _mk_db(5)
calls.clear()
notifier._send_wx_once = _send_fail
res = notifier.flush_wx_outbox(limit=20, exec_sql=db.exec)
ck(len(calls) == 1, "第一条失败就收手：只试 1 条（旧的会试满 20 条）")
ck(res["sent"] == 0 and res["failed"] == 1, "成功 0 / 失败 1")
ck(res["skipped"] == 4, "其余 4 条本轮未试")
pend = OB.pending(db.exec, limit=99)
ck(len(pend) == 5, "失败不丢消息：5 条都还在队列里")
ck(int(pend[0]["attempts"]) == 1, "只给试过的那条记失败次数")
ck(all(int(r["attempts"]) == 0 for r in pend[1:]), "没试过的不记失败次数")

# ---------------- 3. max_send 可覆盖 ----------------
print("3. max_send 可覆盖")
db = _mk_db(5)
calls.clear()
notifier._send_wx_once = _send_ok
res = notifier.flush_wx_outbox(limit=20, exec_sql=db.exec, max_send=5)
ck(res["sent"] == 5 and len(calls) == 5, "max_send=5 → 5 条全发")
ck(len(OB.pending(db.exec, limit=99)) == 0, "队列清空")

# ---------------- 4. 队列只有 1 条 ----------------
print("4. 队列只有 1 条")
db = _mk_db(1)
calls.clear()
notifier._send_wx_once = _send_ok
res = notifier.flush_wx_outbox(limit=20, exec_sql=db.exec)
ck(res["sent"] == 1 and res["skipped"] == 0, "1 条就发 1 条，不算未试")

# ---------------- 5. 历史积压直接丢弃（2026-12-31 用户拍板） ----------------
# 用户原话：「改成历史积压消息丢弃发送吧，不然一直新消息发不出来」。
# 微信出站额度约 10 条/次用户消息 —— 历史噪音补发出去就把额度吃光，
# 当下最该收的新消息反而发不出去。
print("5. 历史积压直接丢弃")
db6 = FakeDB()
_now6 = datetime.now(OB._local_tz())
OB.enqueue(db6.exec, uid="u1", title="趋势减仓 002009", content="卖 100 股",
           event="t_advisory", now=_now6 - timedelta(minutes=41))
OB.enqueue(db6.exec, uid="u1", title="接回 600737", content="买 600 股",
           event="t_advisory", now=_now6 - timedelta(seconds=30))
calls.clear()
notifier._send_wx_once = _send_ok
res = notifier.flush_wx_outbox(limit=20, exec_sql=db6.exec, max_age_min=15)
ck(res["dropped"] == 1, "41 分钟前的历史积压被丢弃（1 条）")
ck(res["sent"] == 1, "新鲜的 1 条照常补发")
ck(len(calls) == 1 and "接回 600737" in calls[0], "只发了新鲜的那条")
ck(not any("002009" in c for c in calls),
   "历史噪音没有占用出站额度（新消息才有额度可发）")
ck(len(OB.pending(db6.exec, limit=99)) == 0, "队列清空（旧的丢弃、新的已发）")

# 阈值 0 = 关掉丢弃（回到 12-30 的「全量补发」旧行为）
db7 = FakeDB()
OB.enqueue(db7.exec, uid="u1", title="120 分钟前的旧消息", content="c",
           event="t_advisory", now=datetime.now(OB._local_tz()) - timedelta(minutes=120))
calls.clear()
notifier._send_wx_once = _send_ok
res = notifier.flush_wx_outbox(limit=20, exec_sql=db7.exec, max_age_min=0)
ck(res["dropped"] == 0 and res["sent"] == 1,
   "max_age_min=0 → 不丢弃，照发（旧行为随时可回退）")

# ---------------- 6. 接线静态断言 ----------------
print("5. 接线静态断言")
here = Path(__file__).resolve().parent
inbound_src = (here / "wx_inbound.py").read_text(encoding="utf-8")
notifier_src = (here / "notifier.py").read_text(encoding="utf-8")
body = inbound_src.split("def poll_once")[1].split("def _wait_token_cooldown")[0]
ck("flush_wx_outbox" in body, "入站仍然要补发（不能因为限速就不补）")
ck(body.index("send_text(") < body.index("flush_wx_outbox"),
   "必须先回复、后补发（补发抢额度会让回复发不出去）")
flush_body = notifier_src.split("def flush_wx_outbox")[1].split("def _send_wx_impl")[0]
ck("FLUSH_MAX_PER_ROUND" in notifier_src, "notifier 必须有每轮上限常量")
ck("break" in flush_body, "补发失败必须整轮收手（break）")
ck("skipped" in flush_body, "未试条数要能看出来（否则不知道积压了多少）")
ck("drop_stale" in flush_body,
   "补发前必须先丢历史积压（2026-12-31 用户拍板：不然新消息发不出去）")
ck("dropped" in flush_body, "丢弃条数要能看出来（否则不知道丢了多少历史消息）")

notifier.ilink_creds_ex = _orig_creds
notifier._context_token_for = _orig_ctx
notifier._send_wx_once = _orig_once

print()
print("wx_flush_test: %d/%d 全过" % (N, N))