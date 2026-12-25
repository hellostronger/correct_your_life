"""price_watch 离线测试：纯逻辑 + 假连接，不连库、不 import app。

跑法：python price_watch_test.py

为什么用假连接而不是真库：单测闸门**不许碰生产库**（AGENTS.md 纪律）。
price_watch 的 SQL 都带「-- PW:xxx」标记，这里按标记分派，
既不用连库，也不会因为 SQL 改写就误判。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import price_watch as PW  # noqa: E402

N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError("#%d %s" % (N, label))


# ---------------- 假连接（按 SQL 里的 PW:xxx 标记分派） ----------------

class FakeCursor:
    def __init__(self, store):
        self.store = store
        self._rows = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        p = tuple(params or ())
        self._rows = []
        self.rowcount = 0
        rows = self.store["rows"]
        if "PW:insert" in sql:
            wid = self.store["next_id"]
            self.store["next_id"] += 1
            row = {"id": wid, "code": p[0], "name": p[1], "condition": p[2],
                   "target": p[3], "ref_price": p[4], "note": p[5], "source": p[6],
                   "status": "active", "created_at": p[7], "expires_at": p[8],
                   "triggered_at": None, "last_checked_at": None,
                   "last_price": None, "trigger_price": None}
            rows.append(row)
            self._rows = [row]
            self.rowcount = 1
        elif "PW:select_by_key" in sql:
            # 去重键 = 代码 + 条件 + **目标价**（2026-12-25 修：原来漏了目标价）
            self._rows = [r for r in rows
                          if r["code"] == p[0] and r["condition"] == p[1]
                          and abs(float(r["target"]) - float(p[2])) < 1e-6
                          and r["status"] == "active"]
        elif "PW:select_one" in sql:
            self._rows = [r for r in rows if r["id"] == p[0]]
        elif "PW:select_list" in sql:
            st = p[0]
            sel = [r for r in rows if (not st) or r["status"] == st]
            sel = sorted(sel, key=lambda r: (r["created_at"] or 0), reverse=True)
            self._rows = sel[: p[2]]
        elif "PW:cancel" in sql:
            hit = [r for r in rows
                   if r["id"] == p[0] and r["status"] == "active"]
            for r in hit:
                r["status"] = "cancelled"
            self.rowcount = len(hit)
        elif "PW:trigger" in sql:
            hit = [r for r in rows
                   if r["id"] == p[4] and r["status"] == "active"]
            for r in hit:
                r["status"] = "triggered"
                r["triggered_at"] = p[0]
                r["trigger_price"] = p[1]
                r["last_price"] = p[2]
                r["last_checked_at"] = p[3]
            self.rowcount = len(hit)
        elif "PW:touch" in sql:
            for r in rows:
                if r["id"] == p[2]:
                    r["last_checked_at"] = p[0]
                    r["last_price"] = p[1]
            self.rowcount = 1
        elif "PW:expire" in sql:
            n = 0
            for r in rows:
                if (r["status"] == "active" and r["expires_at"]
                        and r["expires_at"] <= p[0]):
                    r["status"] = "expired"
                    n += 1
            self.rowcount = n
        else:
            raise AssertionError("未知 SQL: %s" % (sql[:80],))

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self):
        self.store = {"rows": [], "next_id": 1}

    def cursor(self, *a, **kw):
        return FakeCursor(self.store)


# ---------------- 1. 代码与理由归一 ----------------
print("1. 代码与理由归一")
ck(PW.normalize_code(" 600519 ") == "600519", "去空格")
ck(PW.normalize_code("sh600519") == "600519", "去市场前缀")
ck(PW.normalize_code("hk02513") == "02513", "港股去 hk 前缀")
ck(PW.normalize_code("") == "", "空代码仍是空")
ck(PW.normalize_note("  因为花旗下调目标价  ") == "因为花旗下调目标价", "去首尾空白")
ck("\x00" not in PW.normalize_note("a\x00b"), "控制字符被去掉")
ck(len(PW.normalize_note("x" * 900)) <= PW.MAX_NOTE_CHARS + 1, "超长截断")
ck(PW.normalize_note("我觉得这只票不错") == "我觉得这只票不错", "原话不改写")

# ---------------- 2. 条件归一 ----------------
print("2. 条件归一")
ck(PW.normalize_condition("lte", 12.5) == ("lte", 12.5, ""), "lte 原样")
ck(PW.normalize_condition("BELOW", 12.5)[0] == "lte", "别名 below → lte")
ck(PW.normalize_condition("跌到", 12.5)[0] == "lte", "别名「跌到」→ lte（价格条件）")
ck(PW.normalize_condition("跌", 5)[0] == "pct_drop", "别名「跌」→ pct_drop（百分比）")
ck(PW.normalize_condition("涨到", 30)[0] == "gte", "别名「涨到」→ gte")
ck(PW.normalize_condition("gte", 30)[0] == "gte", "gte 原样")
c, t, e = PW.normalize_condition("nope", 1)
ck(c == "" and e, "未知条件 → 报错（不猜）")
c, t, e = PW.normalize_condition("lte", "abc")
ck(c == "" and "不是数字" in e, "目标值不是数字 → 报错")
c, t, e = PW.normalize_condition("lte", 0)
ck(c == "" and e, "目标值 <= 0 → 报错")
c, t, e = PW.normalize_condition("pct_drop", 150)
ck(c == "" and e, "百分比 > 100 → 报错")

# ---------------- 3. 阈值换算 ----------------
print("3. 阈值换算")
row = {"condition": "lte", "target": 12.5, "ref_price": 0}
ck(PW.threshold_price(row) == 12.5, "lte 阈值 = 目标价")
row = {"condition": "gte", "target": 30.0, "ref_price": 0}
ck(PW.threshold_price(row) == 30.0, "gte 阈值 = 目标价")
row = {"condition": "pct_drop", "target": 5.0, "ref_price": 20.0}
ck(abs(PW.threshold_price(row) - 19.0) < 1e-9, "pct_drop 阈值 = 基准价×(1-N%)")
row = {"condition": "pct_rise", "target": 5.0, "ref_price": 20.0}
ck(abs(PW.threshold_price(row) - 21.0) < 1e-9, "pct_rise 阈值 = 基准价×(1+N%)")
row = {"condition": "pct_drop", "target": 5.0, "ref_price": 0}
ck(PW.threshold_price(row) is None, "百分比条件缺基准价 → 算不出阈值（不猜）")

# ---------------- 4. 判定 ----------------
print("4. 判定")
hit, why = PW.eval_condition({"condition": "lte", "target": 12.5}, 12.4)
ck(hit, "现价低于目标价 → 命中")
hit, why = PW.eval_condition({"condition": "lte", "target": 12.5}, 12.6)
ck(not hit, "现价高于目标价 → 不命中")
hit, why = PW.eval_condition({"condition": "lte", "target": 12.5}, 12.5)
ck(hit, "现价正好等于目标价 → 命中（≤ 是闭区间）")
hit, why = PW.eval_condition({"condition": "gte", "target": 30.0}, 30.1)
ck(hit, "gte 命中")
hit, why = PW.eval_condition({"condition": "gte", "target": 30.0}, 29.9)
ck(not hit, "gte 不命中")
hit, why = PW.eval_condition({"condition": "pct_drop", "target": 5.0,
                              "ref_price": 20.0}, 19.0)
ck(hit, "pct_drop：跌到 5% 命中")
hit, why = PW.eval_condition({"condition": "pct_rise", "target": 5.0,
                              "ref_price": 20.0}, 21.0)
ck(hit, "pct_rise：涨 5% 命中")
hit, why = PW.eval_condition({"condition": "lte", "target": 12.5}, 0)
ck(not hit and "拿不到现价" in why, "拿不到现价 → 不判定（不拿旧价硬判）")
hit, why = PW.eval_condition({"condition": "pct_drop", "target": 5.0,
                              "ref_price": 0}, 19.0)
ck(not hit and "基准价" in why, "缺基准价 → 不判定")
hit, why = PW.eval_condition({"condition": "xxx", "target": 1}, 1.0)
ck(not hit, "未知条件 → 不判定")

# ---------------- 5. 文案 ----------------
print("5. 文案")
txt = PW.condition_text({"condition": "lte", "target": 12.5, "ref_price": 0})
ck("12.5" in txt and "≤" in txt, "条件文案带目标价")
txt = PW.condition_text({"condition": "pct_drop", "target": 5.0, "ref_price": 20.0})
ck("19" in txt, "百分比条件文案带触发价")
msg = PW.build_message({"code": "600519", "name": "贵州茅台",
                        "condition": "lte", "target": 12.5, "ref_price": 0,
                        "note": "等回调到 12.5"},
                       price=12.3, change_pct=-1.5,
                       now=datetime(2026, 12, 24, 13, 5))
ck("贵州茅台" in msg and "600519" in msg, "消息带标的")
ck("12.3" in msg, "消息带现价")
ck("不是下单指令" in msg, "消息明写「不是下单指令」")
ck("等回调到 12.5" in msg, "消息带原话理由")
ck("**" not in msg, "消息里没有 markdown 加粗（微信不渲染）")
ck("\n" in msg, "消息用换行分段")
d = PW.describe_watch({"code": "sh600519", "name": "", "condition": "lte",
                       "target": 12.5, "status": "active"}, price=12.3)
ck("600519" in d and "12.5" in d, "一行状态带代码与条件")

# ---------------- 6. 有效期与行情新鲜度 ----------------
print("6. 有效期与行情新鲜度")
now = datetime(2026, 12, 24, 13, 0)
ck(PW.is_expired({"expires_at": now - timedelta(hours=1)}, now=now), "过期")
ck(not PW.is_expired({"expires_at": now + timedelta(hours=1)}, now=now), "没过期")
ck(not PW.is_expired({"expires_at": None}, now=now), "没设有效期 = 永不过期")
ck(not PW.is_expired({"expires_at": "2026-12-25 12:00:00"}, now=now),
   "字符串时间也认（未过期）")
ck(PW.is_expired({"expires_at": "2026-12-24 12:00:00"}, now=now),
   "字符串时间也认（已过期）")
ck(PW.parse_time("2026-12-24 13:05:00") == datetime(2026, 12, 24, 13, 5), "解析时间")
ck(PW.parse_time("乱写") is None, "解析不了就 None，不猜")
fresh, why = PW.quote_is_fresh({"updated_at": "2026-12-24 12:58:00"}, now=now)
ck(fresh, "今天的行情 → 新鲜")
fresh, why = PW.quote_is_fresh({"updated_at": "2026-12-23 15:00:00"}, now=now)
ck(not fresh and "非今日" in why, "隔夜行情 → 不判定")
fresh, why = PW.quote_is_fresh({"updated_at": "2026-12-24 12:00:00"}, now=now,
                               max_age_minutes=15)
ck(not fresh and "过期" in why, "太旧的快照 → 不判定")
fresh, why = PW.quote_is_fresh({}, now=now)
ck(fresh, "没有时间戳 → 放行（退回时段闸门）")
fresh, why = PW.quote_is_fresh({"updated_at": "2026-12-24 12:58:00"}, now=now,
                               max_age_minutes=15)
ck(fresh, "15 分钟内的快照 → 新鲜")

# 时区口径（AGENTS.md 记过的同一个坑：库里 UTC、服务器 +08:00）。
# 生产库读回来的 expires_at 是**带时区的绝对时刻**（会话时区 UTC），
# 直接去掉 tzinfo 会把 UTC 墙钟当本地墙钟 → 有效期凭空差 8 小时。
abs_future = (now + timedelta(hours=1)).astimezone(timezone.utc)
ck(not PW.is_expired({"expires_at": abs_future}, now=now),
   "UTC aware 的有效期按本地钟比较，不差 8 小时")
abs_past = (now - timedelta(hours=1)).astimezone(timezone.utc)
ck(PW.is_expired({"expires_at": abs_past}, now=now),
   "UTC aware 的已过期也认得出来")

# ---------------- 7. 幂等键 ----------------
print("7. 幂等键")
ck(PW.dedupe_key("600519", "lte", 12.5) == PW.dedupe_key("sh600519", "lte", 12.5),
   "同票同条件同目标 = 同一个键（带不带市场前缀都一样）")
ck(PW.dedupe_key("600519", "lte", 12.5) != PW.dedupe_key("600519", "gte", 12.5),
   "条件不同 = 不同的键")
ck(PW.dedupe_key("600519", "lte", 12.5) != PW.dedupe_key("600519", "lte", 13.0),
   "目标价不同 = 不同的键")
# 静态闸门：去重 SQL 必须真的把目标价算进键里（helper 与 SQL 曾经各走各的）
ck("AND target = %s" in PW._SQL_SELECT_BY_KEY,
   "去重 SQL 的键里必须含目标价（同条件不同目标价要能各挂一条）")

# ---------------- 8. DB 助手（假连接） ----------------
print("8. DB 助手")
conn = FakeConn()
exp = datetime(2026, 12, 24, 13, 0) + timedelta(days=30)
res = PW.add_watch(conn, code="600519", condition="lte", target=12.5,
                   name="贵州茅台", note="等回调到 12.5", source="wx",
                   ref_price=12.8, expires_at=exp)
ck(res["ok"] and res["id"], "挂监控成功并拿到 id")
ck(not res.get("already"), "首次不是重复")
res2 = PW.add_watch(conn, code="600519", condition="lte", target=12.5,
                    name="贵州茅台", note="等回调到 12.5", source="wx",
                    ref_price=12.8, expires_at=exp)
ck(res2["ok"] and res2["already"] and "没有重复创建" in res2["notice"],
   "同票同条件同目标 → 不重复创建（幂等）")
res3 = PW.add_watch(conn, code="600519", condition="gte", target=30,
                    ref_price=12.8, expires_at=exp)
ck(res3["ok"] and not res3["already"], "不同条件 → 独立一条")
# 2026-12-25 补的洞：同票同条件但**目标价不同**，原来是静默吞掉的
# （接口还按请求回报 → 机器人承诺「到 1300 提醒你」，库里挂的还是 1400）
res4 = PW.add_watch(conn, code="600519", condition="lte", target=13.0,
                    ref_price=12.8, expires_at=exp)
ck(res4["ok"] and not res4["already"],
   "同票同条件但目标价不同 → 独立一条（不能被静默吞掉）")
ck(res4["id"] != res["id"], "不同目标价 → 是两条不同的监控")
res5 = PW.add_watch(conn, code="600519", condition="lte", target=13.0,
                    ref_price=12.8, expires_at=exp)
ck(res5["ok"] and res5["already"] and res5["id"] == res4["id"],
   "同票同条件同目标价 → 仍然幂等（不重复创建）")
bad = PW.add_watch(conn, code="600519", condition="lte", target=0)
ck(not bad["ok"] and bad["error"], "非法条件 → 如实报错")
noprice = PW.add_watch(conn, code="600519", condition="pct_drop", target=5,
                        ref_price=0)
ck(not noprice["ok"] and "现价" in noprice["error"],
   "百分比条件没有基准价 → 不许建（不拿昨天的收盘价当基准）")
empty = PW.add_watch(conn, code="  ", condition="lte", target=1)
ck(not empty["ok"], "空代码 → 报错")

rows = PW.list_watches(conn, status="active")
ck(len(rows) == 3, "active 列表 3 条（重复的那条没多出来，不同目标价那条在）")
got = PW.get_watch(conn, res["id"])
ck(got.get("code") == "600519" and got.get("note") == "等回调到 12.5",
   "按 id 取回，理由原样存")
ck(PW.get_watch(conn, 99999) == {}, "取不存在的 id → 空 dict")

ck(PW.mark_triggered(conn, res["id"], 12.3) is True, "标记命中成功")
ck(PW.mark_triggered(conn, res["id"], 12.3) is False,
   "同一条不重复触发（不二次提醒）")
row = PW.get_watch(conn, res["id"])
ck(row["status"] == "triggered", "命中后状态 = triggered")
ck(float(row["trigger_price"]) == 12.3, "记下触发价")
after = PW.list_watches(conn, status="active")
ck(len(after) == 2, "命中后不再 active（其余 active 不受影响）")

canc = PW.cancel_watch(conn, res3["id"])
ck(canc["ok"], "取消成功")
ck(not PW.cancel_watch(conn, res3["id"])["ok"], "重复取消 → 如实说不成功")

conn2 = FakeConn()
PW.add_watch(conn2, code="000001", condition="lte", target=10,
             expires_at=datetime.now() - timedelta(days=1))
n = PW.expire_due(conn2, now=datetime.now())
ck(n == 1, "过期的 active 被置 expired")
ck(PW.due_watches(conn2, now=datetime.now()) == [], "过期的不再进入检查队列")

# ---------------- 9. 接线静态断言（防「半补丁部署」） ----------------
# 纯文本/AST 断言，**不 import app**（import app 会连库建表 + 起守护线程）。
# 2026-12-18 的事故根因就是「半补丁部署」：文件改了，接线没改，线上照旧。
print("9. 接线静态断言")
BASE = Path(__file__).resolve().parent
app_src = (BASE / "app.py").read_text(encoding="utf-8-sig")
mcp_src = (BASE / "mcp" / "trading_mcp.py").read_text(encoding="utf-8-sig")
wx_src = (BASE / "wx_chat.py").read_text(encoding="utf-8-sig")
ne_src = (BASE / "notify_events.py").read_text(encoding="utf-8-sig")
cs_src = (BASE / "config_schema.py").read_text(encoding="utf-8-sig")
ex_src = (BASE / "config.example.yaml").read_text(encoding="utf-8-sig")

ck("import price_watch" in app_src, "app.py 导入了 price_watch")
ck("ddl += price_watch.DDL" in app_src, "init_db 并入了 sa_price_watch 的 DDL")
ck('CREATE TABLE IF NOT EXISTS sa_price_watch' in PW.DDL, "DDL 建 sa_price_watch 表")
ck('@app.post("/api/price-watch")' in app_src, "有建监控端点")
ck('@app.get("/api/price-watch")' in app_src, "有查监控端点")
ck('@app.delete("/api/price-watch/{watch_id}")' in app_src, "有取消监控端点")
ck('@app.post("/api/price-watch/check")' in app_src, "有手动跑一轮的端点")
ck('_start_daemon(_price_watch_loop, "sa_price_watch")' in app_src,
   "守护线程已启动（不然监控永远不会被检查）")
ck('event="price_watch"' in app_src, "命中推送走 notify 事件矩阵")
ck("if _IS_REPLICA:" in app_src and "replica 只读实例不判价" in app_src,
   "replica 实例整轮跳过（否则它把命中置 triggered 却不推送，提醒就没了）")
ck("def _price_watch_loop()" in app_src and "def _price_watch_round(" in app_src,
   "轮询与单轮检查函数都在")

ck("def price_watch_add(" in mcp_src and "def price_watch_list(" in mcp_src
   and "def price_watch_cancel(" in mcp_src, "MCP 三个工具都在")
ck("price_watch_add" in mcp_src.split('"""')[1] if mcp_src.count('"""') > 1 else False,
   "MCP 模块头如实声明了写操作清单")
ck("不 import app" in mcp_src and "仍然不下单" in mcp_src, "MCP 红线其余部分保持")

ck("mcp_trading_price_watch_add" in wx_src, "AGENT_STYLE 写明了怎么挂监控")
ck("def _watches_block(" in wx_src and "_watches_block(deps)" in wx_src,
   "已挂监控会注入 agent 上下文")
ck("没调工具就不许说" in wx_src, "AGENT_STYLE 禁止口头承诺没挂的监控")

ck('"price_watch": {' in ne_src, "通知事件矩阵登记了 price_watch")
ck('"price_watch": {' in cs_src, "config_schema 有 price_watch 段")
ck("price_watch:" in ex_src, "config.example.yaml 有 price_watch 段")

print()
print("price_watch_test: %d/%d 全过" % (N, N))
