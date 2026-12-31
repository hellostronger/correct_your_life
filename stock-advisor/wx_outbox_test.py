"""wx_outbox 离线测试：纯逻辑 + 假 DB，不连库、不 import app。

跑法：python wx_outbox_test.py

要钉住的行为（每条都对应一个线上踩过的坑）：
  1. 发不出去的消息**必须进队列**（以前直接丢 → 用户体感「老丢消息」）；
  2. 同一条消息不重复入队（守护线程会反复推同一条）；
  3. 补发成功后出队；失败留在队列里等下一轮；
  4. 超期（默认 12 小时）的消息作废 —— 迟到的消息没有意义；
  5. **补发必须带「原定时间」**（用户 2026-12-26 明确要求）——
     晚到的价格提醒不带时间戳，用户会以为刚刚才触发；
  6. 接线静态断言：notifier 走官方 prepare 序列、入站时补发（防「半补丁部署」）。

DB 访问一律走 exec_sql(sql, params, fetch)（= notifier._db_exec 签名），
**不 import app**（闸门纪律：单测不许 import app）。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import wx_outbox as OB  # noqa: E402

N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError("#%d %s" % (N, label))


# ---------------- 假 DB（按 SQL 里的 OB:xxx 标记分派） ----------------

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


# ---------------- 1. 归一与去重键 ----------------
print("1. 归一与去重键")
ck(OB.normalize_uid("  u1  ") == "u1", "收件人 id 去空白")
ck(OB.normalize_uid(None) == "", "空收件人 → 空串")
ck(OB.dedupe_key("u1", "t", "c") == OB.dedupe_key(" u1 ", "t", "c"),
   "去重键忽略首尾空白")
ck(OB.dedupe_key("u1", "t", "c") != OB.dedupe_key("u2", "t", "c"),
   "不同收件人 → 不同的键")
ck(OB.dedupe_key("u1", "t1", "c") != OB.dedupe_key("u1", "t2", "c"),
   "不同标题 → 不同的键")

# ---------------- 2. 入队 ----------------
print("2. 入队")
db = FakeDB()
# 时刻一律带时区（与生产一致：入队/标记都存绝对时刻）
now = datetime(2026, 12, 26, 9, 0, tzinfo=timezone(timedelta(hours=8)))
r = OB.enqueue(db.exec, uid="u1", title="📰 公众号新文章",
               content="正文", event="mp_article", now=now)
ck(r["ok"] and r["id"], "入队成功并拿到 id")
ck(not r["already"], "首次不是重复")
r2 = OB.enqueue(db.exec, uid="u1", title="📰 公众号新文章",
                content="正文", event="mp_article", now=now)
ck(r2["ok"] and r2["already"] and r2["id"] == r["id"],
   "同一条重复入队 → already（不刷屏）")
r3 = OB.enqueue(db.exec, uid="u1", title="📰 别的文章",
                content="别的正文", now=now)
ck(r3["ok"] and not r3["already"] and r3["id"] != r["id"],
   "不同内容 → 独立一条")
bad = OB.enqueue(db.exec, uid="", title="x")
ck(not bad["ok"], "空收件人 → 报错")

# 🔴 入队时刻必须带时区（绝对时刻，AGENTS.md 红线）：
# naive 的本地墙钟被 PG 按会话时区（生产 Etc/UTC）解读 ⇒ 存成**未来 8 小时**
# ⇒ age 算成负数 ⇒ 补发前缀永不显示、过期也永不触发（2026-12-26 生产实测抓到）。
db_tz = FakeDB()
r_tz = OB.enqueue(db_tz.exec, uid="u2", title="tz", content="c")
row_tz = db_tz.store["rows"][0]
ck(row_tz["created_at"].tzinfo is not None,
   "入队时刻必须带时区（naive → PG 按 UTC 解读 → 存成未来 8 小时）")
ck(row_tz["expires_at"].tzinfo is not None, "过期时刻也必须带时区")

# ---------------- 3. 待发列表与补发标记 ----------------
print("3. 待发列表与补发标记")
pend = OB.pending(db.exec)
ck(len(pend) == 2, "待发 2 条（重复的那条没多出来）")
ck(all(x["uid"] == "u1" for x in pend) and
   {x["event"] for x in pend} == {"mp_article", ""},
   "待发列表带收件人与事件")
# 优先级：交易动作类最高，资讯类最低，未登记按默认
ck(OB.priority_of({"event": "t_advisory"}) == 0,
   "交易类（做T/止损/价格监控）优先级最高")
ck(OB.priority_of({"event": "mp_article"}) == 2, "资讯类优先级最低")
ck(OB.priority_of({"event": ""}) == OB.DEFAULT_PRIORITY,
   "未登记的事件按默认优先级")

# 🔴 2026-12-30 生产事故回归：补发排序必须是**优先级**而不是入队时间。
# 当天 40 条积压里 20+ 条「板块异动」噪音排在前面，把 2 条「🛑 止损 00136」
# 压到第 20 位之后 ⇒ 用户收到一堆板块提醒、没收到止损。
_pdb = FakeDB()
_t0 = datetime(2026, 12, 30, 14, 47, tzinfo=timezone(timedelta(hours=8)))
OB.enqueue(_pdb.exec, uid="u1", title="⚡ 板块盘中异动", content="噪音",
           event="sector_intraday", now=_t0)
OB.enqueue(_pdb.exec, uid="u1", title="🛑 止损 00136", content="卖 10 万股",
           event="t_advisory", now=_t0 + timedelta(minutes=1))
_pp = OB.pending(_pdb.exec)
ck(_pp[0]["event"] == "t_advisory",
   "🔴 止损建议排在板块异动噪音之前（噪音不能把止损压到第 20 位）")
ck(_pp[1]["event"] == "sector_intraday", "资讯/噪音排在其后")
ck(OB.mark_failed(db.exec, pend[0]["id"], "prepare failed") is True,
   "补发失败 → 标记成功")
row = [x for x in OB.pending(db.exec) if x["id"] == pend[0]["id"]][0]
ck(int(row["attempts"]) == 1 and "prepare" in row["last_error"],
   "失败计数 +1 且记下原因")
ck(OB.mark_sent(db.exec, pend[0]["id"]) is True, "补发成功 → 标记成功")
ck(all(x["id"] != pend[0]["id"] for x in OB.pending(db.exec)),
   "补发成功后不再待发")
ck(OB.mark_sent(db.exec, pend[0]["id"]) is False, "重复标记已发的 → 不生效")

# ---------------- 4. 过期 ----------------
print("4. 过期")
ck(not OB.is_expired({"expires_at": now + timedelta(hours=1)}, now=now),
   "没到期的不过期")
ck(OB.is_expired({"expires_at": now - timedelta(seconds=1)}, now=now),
   "过期的算过期")
ck(not OB.is_expired({}, now=now), "没有 expires_at → 永不过期")
# 时区混用（真实场景：库里的 expires_at 是 aware，调用方传的 now 常是 naive）
# 旧写法直接相减 → TypeError 被吞成「永不过期」⇒ 过期消息会被反复补发。
ck(OB.is_expired({"expires_at": datetime(2026, 12, 25, 14, 0,
                                        tzinfo=timezone(timedelta(hours=8)))},
                  now=datetime(2026, 12, 26, 15, 0)) is True,
   "aware expires_at + naive now → 仍判过期（不被时区 TypeError 吞掉）")
ck(OB.is_expired({"expires_at": datetime(2026, 12, 27, 14, 0,
                                        tzinfo=timezone(timedelta(hours=8)))},
                  now=datetime(2026, 12, 26, 15, 0)) is False,
   "没到期 + 时区混用 → 不误判过期")
n = OB.expire_due(db.exec, now=now + timedelta(hours=13))
ck(n >= 1, "超期（默认 12 小时）被置为 expired")
ck(all(x["status"] != "pending"
       for x in OB.pending(db.exec) if x["id"] == pend[1]["id"]),
   "过期的不再待发")

# ---------------- 5. 上限 ----------------
print("5. 队列上限")
db2 = FakeDB()
for i in range(OB.MAX_PENDING + 5):
    OB.enqueue(db2.exec, uid="u1", title="t%d" % i, content="c", now=now)
ck(len(OB.pending(db2.exec, limit=999)) <= OB.MAX_PENDING,
   "超过上限后只留 %d 条（旧的让位）" % OB.MAX_PENDING)

# ---------------- 6. 补发带「原定时间」（用户 2026-12-26 明确要求） ----------------
print("6. 补发带原定时间")
tz8 = timezone(timedelta(hours=8))
base = datetime(2026, 12, 26, 14, 30, tzinfo=tz8)
fresh = OB.delivery_prefix({"created_at": base},
                            now=base + timedelta(seconds=30))
ck(fresh == "", "刚入队不到 2 分钟 → 不加前缀（本来就不算补发）")
late = OB.delivery_prefix({"created_at": base},
                           now=base + timedelta(minutes=9))
ck(late.startswith("【补发 · 原定 "), "晚到 > 2 分钟 → 加「补发」前缀")
# ⚠️ 这里**不能写死** "12-26 14:30"：补发前缀按**本机时区**渲染
# （wx_outbox.delivery_prefix 用 created.astimezone().strftime）。
# 生产服务器是 +08:00，但 **GitHub CI runner 是 UTC** ⇒ 同一时刻在 CI 上
# 显示成 06:30，写死就必然红 —— 2026-12-27 main 上连续 5 个提交 CI 全红，
# 根因就是这一条（测试环境依赖，不是代码 bug）。
# 正确写法：期望值也用**同一个时区**算出来。这样既与时区无关，
# 又仍然钉住「显示的是原定时刻、不是发送时刻」—— 若代码错用 now，
# 两者会差 9 分钟，断言照样会红。
expect_stamp = base.astimezone().strftime("%m-%d %H:%M")
ck(expect_stamp in late,
   "前缀里带**原定**时刻（不是发送时刻，按本地时区显示）")
ck(late.endswith("\n"), "前缀单独一行")
ck(OB.delivery_prefix({}, now=base) == "", "没有 created_at → 不加前缀")
ck(OB.delivery_prefix({"created_at": base},
                      now=base + timedelta(minutes=9, seconds=-1)).startswith("【补发"),
   "刚过 2 分钟阈值就算补发")
# 时区：UTC 入库 → 前缀按本地时间显示（服务器 +08:00）
utc_base = datetime(2026, 12, 26, 6, 30, tzinfo=timezone.utc)
utc_late = OB.delivery_prefix({"created_at": utc_base},
                              now=utc_base + timedelta(minutes=9))
ck("原定" in utc_late, "UTC 存的 created_at 也能算出补发前缀")
# 时区混用：库里的 created_at 是 aware，调用方传的 now 常是 naive。
# 旧写法相减抛 TypeError → 被 except 吞掉 → **前缀静默消失**（用户要的时间戳没了）。
mixed = OB.delivery_prefix(
    {"created_at": datetime(2026, 12, 25, 6, 30, tzinfo=timezone.utc)},
    now=datetime(2026, 12, 26, 15, 0))
ck(mixed.startswith("【补发 · 原定 "),
   "aware created_at + naive now → 前缀照样生成（不再静默消失）")
ck(OB.delivery_prefix({"created_at": datetime(2026, 12, 25, 6, 30)},
                      now=datetime(2026, 12, 26, 15, 0)).startswith("【补发"),
   "naive created_at + naive now → 也能算出来")

# 🔴 生产真实往返：PG 回读 created_at（UTC aware） + 调用方 now（naive 本地墙钟）。
# 这一条正是 2026-12-26 生产实测踩到的：入库时传了 naive ⇒ 存成未来 8 小时
# ⇒ age = -28751s（负）⇒ 前缀永不显示。这里用**正确的绝对时刻**模拟一遍。
stored = datetime(2026, 12, 25, 17, 13, 53, tzinfo=timezone.utc)
local_now = (stored.astimezone() + timedelta(minutes=5)).replace(tzinfo=None)
late_ok = OB.delivery_prefix({"created_at": stored}, now=local_now)
ck(late_ok.startswith("【补发 · 原定 "),
   "生产往返：PG 回读的 UTC 时刻 + naive 本地 now → 5 分钟后能算出补发前缀")
ck(stored.astimezone().strftime("%m-%d %H:%M") in late_ok,
   "前缀里的原定时刻 = 入队时刻的本地显示")
fresh_ok = OB.delivery_prefix(
    {"created_at": stored},
    now=(stored.astimezone() + timedelta(seconds=30)).replace(tzinfo=None))
ck(fresh_ok == "", "生产往返：不到 2 分钟 → 不算补发（无前缀）")

# ---------------- 7. 历史积压丢弃（2026-12-31 用户拍板） ----------------
# 用户原话：「改成历史积压消息丢弃发送吧，不然一直新消息发不出来」。
# 微信出站额度约 10 条/次用户消息；历史噪音补发出去就把额度吃光 ⇒
# 当下最该收的新消息反而发不出去。
print("7. 历史积压丢弃")
_tz8 = timezone(timedelta(hours=8))
_old_at = datetime(2026, 12, 31, 9, 48, tzinfo=_tz8)      # 41 分钟前
_new_at = datetime(2026, 12, 31, 10, 20, tzinfo=_tz8)     # 9 分钟前
_now = datetime(2026, 12, 31, 10, 29, tzinfo=_tz8)
ck(OB.is_stale({"created_at": _old_at}, now=_now) is True,
   "41 分钟前的消息算历史积压（默认 15 分钟阈值）")
ck(OB.is_stale({"created_at": _new_at}, now=_now) is False,
   "9 分钟前的消息不算历史积压（还要发）")
ck(OB.is_stale({"created_at": _now - timedelta(minutes=15)}, now=_now) is False,
   "正好 15 分钟 = 阈值边界 → 不算积压（> 才是积压）")
ck(OB.is_stale({"created_at": _old_at}, now=_now, max_age_min=0) is False,
   "max_age_min=0 → 不丢弃（回到旧行为）")
ck(OB.is_stale({}, now=_now) is False, "没有 created_at → 不误杀")
# 时区混用不能把年龄算没（2026-12-26「前缀静默消失」同类坑）：
# 库里 created_at 是 aware，调用方传的 now 常是 naive。
ck(OB.is_stale({"created_at": _old_at.astimezone(timezone.utc)},
               now=_now.replace(tzinfo=None)) is True,
   "aware created_at + naive now → 照样判出历史积压")
ck(OB.age_seconds({"created_at": _old_at}, now=_now) == 41 * 60,
   "年龄算得出来（秒）")
_ddb = FakeDB()
OB.enqueue(_ddb.exec, uid="u1", title="趋势减仓 002009", content="卖 100 股",
           event="t_advisory", now=_old_at)
OB.enqueue(_ddb.exec, uid="u1", title="接回 600737", content="买 600 股",
           event="t_advisory", now=_new_at)
ck(OB.drop_stale(_ddb.exec, now=_now) == 1,
   "历史那条被丢弃（1 条），新鲜那条留着")
_pend = OB.pending(_ddb.exec, limit=99)
ck(len(_pend) == 1 and _pend[0]["title"] == "接回 600737",
   "队列里只剩新鲜的消息")
ck(any(r["status"] == "dropped" and "历史积压" in r["last_error"]
       for r in _ddb.store["rows"]),
   "丢弃原因写进 last_error（事后能查为什么没收到）")
ck(OB.mark_dropped(_ddb.exec, 999) is False, "标记不存在的行 → 不生效")
ck(OB.mark_dropped(_ddb.exec, _pend[0]["id"]) is True,
   "单条丢弃可用")
ck(OB.mark_dropped(_ddb.exec, _pend[0]["id"]) is False,
   "重复丢弃同一条 → 不生效（幂等）")

# ---------------- 8. 接线静态断言（防「半补丁部署」） ----------------
print("8. 接线静态断言")
here = Path(__file__).resolve().parent
notifier_src = (here / "notifier.py").read_text(encoding="utf-8")
inbound_src = (here / "wx_inbound.py").read_text(encoding="utf-8")
client_src = (here / "ilink_client.py").read_text(encoding="utf-8")
app_src = (here / "app.py").read_text(encoding="utf-8")
ck("ilink/bot/sendtyping" in client_src,
   "ilink_client 必须有 sendtyping（端点不能写成 .../msg/sendtyping）")
ck("ilink/bot/getconfig" in client_src, "ilink_client 必须有 getconfig")
ck("_wx_prepare" in notifier_src and "send_typing" in notifier_src,
   "notifier 必须在发送前走官方 prepare 序列")
ck("_outbox_enqueue" in notifier_src, "notifier 必须在失败时入队")
ck("flush_wx_outbox" in notifier_src, "notifier 必须有补发函数")
ck("delivery_prefix" in notifier_src,
   "补发必须接上 delivery_prefix（带原定时间）")
ck("from app import get_conn" not in notifier_src.split("def flush_wx_outbox")[1].split("def ")[0],
   "flush_wx_outbox 不许直接 import app（单测不许 import app）")
ck("flush_wx_outbox" in inbound_src,
   "入站收到消息后必须补发（官方 _retry_deferred_messages）")
ck("wx_outbox.DDL" in app_src, "app 建表必须并入 wx_outbox.DDL")
ck("import wx_outbox" in notifier_src, "notifier 必须 import wx_outbox")
ck("sa_wx_outbox" in (here / "wx_outbox.py").read_text(encoding="utf-8"),
   "表名由 wx_outbox.py 的 DDL 统一维护")

print()
print("wx_outbox_test: %d/%d 全过" % (N, N))
