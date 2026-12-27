# -*- coding: utf-8 -*-
"""清仓接回监控的离线回归（2026-12-27 用户裁决）。

钉死七条口径：

1. **谁进监控**：已清仓且已实现亏损 ≥ 门槛（默认 2 万人民币）。
2. **接回位不硬编码**：来自系统现有诊断（筹码支撑区 → 成本中枢），
   且**只作参考信息**；算不出来也**照样建监控**（触发不看价格）。
3. **系统机会判断 + 止跌，两道闸**：实盘选股（stock_picker）判
   「可考虑新建仓」**且**分时确认止跌，缺一不提醒。
4. **拿不到现价 / 拿不到系统判断都不判定**。
5. **命中不一次消耗**：保持 active + 冷却（默认 3 天）—— 机会会来也会走。
6. **幂等**：同票已有 active 监控不重复创建。
7. **提醒文案必须写明「不是下单指令」**。

跑法：python reentry_watch_test.py
"""

from __future__ import annotations

import reentry_watch as RW

FAILED: list[str] = []
COUNT = 0


def ck(cond, msg):
    global COUNT
    COUNT += 1
    if not cond:
        FAILED.append(msg)
        print("  FAIL: %s" % msg)


def near(a, b, tol=1e-6):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


# ---------------- 1. 谁能进监控 ----------------

ck(RW.DEFAULT_MIN_LOSS_CNY == 20000.0,
   "默认亏损门槛 = 2 万（用户 2026-12-27 当晚由 5 万改成 2 万，实得 %s）"
   % RW.DEFAULT_MIN_LOSS_CNY)

ok, why = RW.qualifies_for_reentry(-120000.0, 50000.0)
ck(ok, "亏 12 万 ≥ 5 万门槛 → 进监控（%s）" % why)

ok, why = RW.qualifies_for_reentry(-20000.0, RW.DEFAULT_MIN_LOSS_CNY)
ck(ok, "亏正好 2 万 → 按默认门槛进监控（%s）" % why)
ok, why = RW.qualifies_for_reentry(-19999.0, RW.DEFAULT_MIN_LOSS_CNY)
ck(not ok, "亏 19999 < 默认门槛 2 万 → 不进监控（%s）" % why)

ok, why = RW.qualifies_for_reentry(-50000.0, 50000.0)
ck(ok, "正好亏 5 万 → 进监控（边界含）")

ok, why = RW.qualifies_for_reentry(-49999.0, 50000.0)
ck(not ok, "亏 49999 < 5 万 → 不进监控")

ok, why = RW.qualifies_for_reentry(30000.0, 50000.0)
ck(not ok, "赚了钱 → 不进接回监控（%s）" % why)

ok, why = RW.qualifies_for_reentry(0.0, 50000.0)
ck(not ok, "盈亏 0 → 不进监控")


# ---------------- 2. 接回位来自诊断，不硬编码 ----------------

chip_ok = {
    "ok": True,
    "nearest_support": {"low": 91.2, "high": 96.8, "pct": 35.0},
    "cost_core": {"low": 337.0, "high": 477.5, "cover_pct": 60.0},
}
tgt, lo, hi, src, why = RW.derive_target(chip_ok)
ck(near(tgt, 91.2), "接回位取下方支撑区下沿 91.2（实得 %s）" % tgt)
ck(near(lo, 91.2) and near(hi, 96.8), "接回区 = 支撑区整段 91.2~96.8")
ck(src == "chip_support", "来源标成 chip_support")

# 没有支撑片 → 退回成本中枢下沿
chip_core = {"ok": True, "nearest_support": None,
             "cost_core": {"low": 337.0, "high": 477.5, "cover_pct": 60.0}}
tgt, lo, hi, src, why = RW.derive_target(chip_core)
ck(near(tgt, 337.0), "无支撑片 → 退回成本中枢下沿 337（实得 %s）" % tgt)
ck(src == "cost_core", "来源标成 cost_core")

# 两者都没有 → target=0，调用方不许建监控
tgt, lo, hi, src, why = RW.derive_target({"ok": True, "nearest_support": None,
                                          "cost_core": None})
ck(tgt == 0 and lo == 0 and hi == 0, "算不出接回位 → target=0（不建监控）")
ck(src == "", "算不出时来源为空")

tgt, lo, hi, src, why = RW.derive_target({"ok": False, "error": "样本不足"})
ck(tgt == 0, "诊断失败 → target=0")
ck("样本不足" in why, "失败原因写进 why")

tgt, lo, hi, src, why = RW.derive_target({})
ck(tgt == 0, "空诊断 → target=0")

tgt, lo, hi, src, why = RW.derive_target(None)
ck(tgt == 0, "None 诊断 → target=0")


# ---------------- 3. 系统机会判断 + 止跌，两道闸 ----------------
# 🔴 2026-12-27 用户当面改口径：接回位**不再是触发门槛**。触发 = 
#    ① 实盘选股（stock_picker）判「可考虑新建仓」；② 分时止跌确认成立。
#    老口径（现价 ≤ 接回位）会把 00100 这种票永久冻住（要跌 55% 才响）。

row = {"code": "00100", "target": 116.0, "target_low": 116.0, "target_high": 178.6,
       "target_src": "cost_core", "loss_cny": -116769.0, "clear_price": 116.7482,
       "clear_date": "2026-11-18 10:25:57", "name": "MINIMAX-W",
       "note": "止损清仓，亏 116769 元", "status": "active"}

hit, detail = RW.eval_opportunity(row, "buy", stab_ok=True,
                                  stab_why="未创新低且重心上移")
ck(hit, "系统判断 buy + 已止跌 → 命中（%s）" % detail)

hit, detail = RW.eval_opportunity(row, "buy", stab_ok=False, stab_why="仍在创新低")
ck(not hit, "系统判断 buy 但未止跌 → **不提醒**（%s）" % detail)
ck("止跌" in detail, "未止跌的说明里写明原因")

hit, detail = RW.eval_opportunity(row, "watch", stab_ok=True, stab_why="止跌")
ck(not hit, "系统判断 watch → 不命中（%s）" % detail)
ck("观望" in detail, "watch 的说明用中文口径")

hit, detail = RW.eval_opportunity(row, "avoid", stab_ok=True, stab_why="止跌")
ck(not hit, "系统判断 avoid → 不命中")
ck("不建议买" in detail, "avoid 的说明用中文口径")

hit, detail = RW.eval_opportunity(row, "", stab_ok=True, stab_why="止跌")
ck(not hit, "拿不到系统判断 → 不判定（误报比漏报更坏）")
ck("不可用" in detail, "无结论时说明写明原因")

hit, detail = RW.eval_opportunity({**row, "status": "cancelled"}, "buy",
                                  stab_ok=True, stab_why="止跌")
ck(not hit, "监控已作废 → 不判定")

# 🔴 接回位**不再**是门槛：现价 258 远高于接回位 116，只要系统判 buy + 止跌
#    就该命中（老口径这里会永远不响 —— 那正是「错过就再也没人管」的根因）。
hit, detail = RW.eval_opportunity(row, "buy", stab_ok=True, stab_why="止跌")
ck(hit, "接回位 116 / 现价 258 也不拦 —— 触发只看系统判断 + 止跌")


# ---------------- 3b. 冷却（机会会来也会走，不一次消耗） ----------------
from datetime import datetime as _dt, timedelta as _td

now = _dt(2026, 12, 27, 14, 30)
ck(not RW.in_cooldown({"last_triggered_at": None}, now=now)[0],
   "从没提醒过 → 不在冷却")
ck(not RW.in_cooldown({}, now=now)[0], "没有 last_triggered_at → 不在冷却")
cd, why = RW.in_cooldown({"last_triggered_at": now - _td(hours=2)}, now=now)
ck(cd, "2 小时前提醒过 → 冷却中（%s）" % why)
ck("冷却" in why, "冷却说明写明原因")
cd, why = RW.in_cooldown({"last_triggered_at": now - _td(days=4)}, now=now)
ck(not cd, "4 天前提醒过（冷却 3 天）→ 不在冷却")
cd, _w = RW.in_cooldown({"last_triggered_at": now - _td(days=6),
                         "cooldown_days": 7}, now=now)
ck(cd, "行内 cooldown_days=7 → 6 天前仍在冷却")
cd, _w = RW.in_cooldown({"last_triggered_at": "2026-12-27 10:00:00"}, now=now)
ck(cd, "字符串形式的上次提醒时间也能算冷却")
import datetime as _dtm
ck(RW.in_cooldown({"last_triggered_at": _dtm.datetime.now(_dtm.timezone.utc)},
                   now=now)[0] in (True, False),
   "aware 的 last_triggered_at 与 naive 的 now 相减不炸")


# ---------------- 3c. 当前支撑区（命中时现算，仅参考） ----------------
z = RW.derive_zone({"ok": True,
                    "nearest_support": {"low": 245.0, "high": 262.0, "pct": 35.0}})
ck(near(z.get("low"), 245.0) and near(z.get("high"), 262.0),
   "支撑区取到 245~262（实得 %s）" % z)
ck(near(z.get("pct"), 35.0), "支撑区带筹码占比")
ck(RW.derive_zone({"ok": True, "nearest_support": None}) == {},
   "没支撑片 → 空 dict（不影响判定）")
ck(RW.derive_zone({"ok": False}) == {}, "诊断失败 → 空 dict")
ck(RW.derive_zone(None) == {}, "None → 空 dict")


# ---------------- 4. 文案纪律 ----------------

verdict = {"action": "buy", "total": 65.2, "confidence": 0.62,
           "components": {"evidence": {"score": 70}, "policy": {"score": 60},
                          "sector": {"score": 55}, "fundamental": {"score": 65},
                          "technical": {"score": 50}}}
zone = {"low": 245.0, "high": 262.0, "pct": 35.0}

msg = RW.build_message(row, price=258.8, change_pct=2.31, now=now,
                       stab_why="未创新低且重心上移", verdict=verdict, zone=zone)
ck("不是下单指令" in msg, "文案写明「这是提醒，不是下单指令」")
ck("系统判断可以接回" in msg, "标题说「系统判断可以接回」")
ck("跌到位" not in msg, "旧口径「跌到位」不再出现")
ck("258.8" in msg, "文案带现价")
ck("可考虑新建仓" in msg, "文案写系统判断结论")
ck("65.2" in msg, "文案带评分")
ck("分项" in msg and "证据" in msg, "文案带分项")
ck("止跌" in msg, "文案带止跌确认结论")
ck("245" in msg and "262" in msg, "文案带当前支撑区")
ck("MINIMAX-W" in msg and "00100" in msg, "文案带标的与代码")
ck("116769" in msg, "文案带清仓亏损额")
ck("现价较清仓价" in msg, "文案给出现价相对清仓价的偏离（否则不知道接回是贵是便宜）")
ck("仅作参考" in msg, "接回位降级成参考信息")
ck("**" not in msg and "##" not in msg, "微信不渲染 markdown → 文案里没有 ** 和 ##")
ck(len(msg) < 900, "文案长度克制（微信长回复会被丢）：%d" % len(msg))


# ---------------- 5. 幂等 + target=0 也允许建 ----------------

class FakeCur:
    """假游标：按 SQL 里的标记分派（DW:select_by_code / RW:insert）。"""

    def __init__(self, dup=None):
        self.dup = dup
        self.executed = []
        self.inserted_id = 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        if self.dup is not None and "select_by_code" in (self.executed[-1][0] or ""):
            return self.dup
        if "RETURNING id" in (self.executed[-1][0] or ""):
            return (self.inserted_id,)
        return None

    def fetchall(self):
        return []


class FakeConn:
    def __init__(self, dup=None):
        self.cur = FakeCur(dup)
        self.commits = 0

    def cursor(self):
        return self.cur

    def commit(self):
        self.commits += 1


conn = FakeConn(dup=None)
res = RW.add_watch(conn, code="00100", target=91.2, target_low=91.2,
                   target_high=96.8, target_src="chip_support",
                   loss_cny=-120000.0, clear_price=116.75, clear_date="2026-11-18",
                   name="MINIMAX-W")
ck(res.get("ok") and res.get("id") == 1, "新建监控返回 id（%s）" % res)
ck(not res.get("already"), "新建的不是 already")

conn_dup = FakeConn(dup=(7, "00100", "MINIMAX-W", 91.2, 91.2, 96.8, "chip_support",
                         -120000, 116.75, "2026-11-18", "", "auto", "active",
                         None, None, None, None, None, None, None))
res = RW.add_watch(conn_dup, code="00100", target=91.2)
ck(res.get("ok") and res.get("already"), "同票已有 active → 幂等，不重复创建")
ck(res.get("id") == 7, "幂等时回原来那条的 id（%s）" % res.get("id"))

# 🔴 2026-12-27 改口径后 target=0 **不再拒绝**：触发看系统判断不看价格，
#    算不出价只是少一条参考信息；老语义会直接丢掉一条监控（漏报的来源）。
res = RW.add_watch(FakeConn(), code="00100", target=0)
ck(res.get("ok"), "target=0 → 仍可建监控（触发不看价格）")
ck(res.get("id") is not None, "target=0 也返回 id")

res = RW.add_watch(FakeConn(), code="", target=91.2)
ck(not res.get("ok"), "空代码 → 拒绝")

# 唯一索引必须存在（同票只能一条 active）
ck("idx_reentry_watch_code_active" in RW.DDL, "DDL 里有同票唯一索引")
ck("CREATE TABLE IF NOT EXISTS sa_reentry_watch" in RW.DDL, "DDL 建表幂等")


# ---------------- 6. 归一 / 时间 ----------------

ck(RW.normalize_code("hk00100") == "00100", "去掉 hk 前缀")
ck(RW.normalize_code(" SH600519 ") == "600519", "去空白 + 小写 + 去前缀")
ck(RW.normalize_note("abc\x00def") == "abcdef", "去掉控制字符")
ck(len(RW.normalize_note("x" * 900)) <= RW.MAX_NOTE_CHARS + 1, "理由限长")

row_exp = {"expires_at": "2026-01-01 00:00:00"}
ck(RW.is_expired(row_exp, now=__import__("datetime").datetime(2026, 1, 2)), "过期判定")
row_live = {"expires_at": "2026-12-31 00:00:00"}
ck(not RW.is_expired(row_live, now=__import__("datetime").datetime(2026, 1, 2)), "未过期")
ck(not RW.is_expired({}, now=__import__("datetime").datetime(2026, 1, 2)), "无 expires_at → 不过期")


# ---------------- 7. describe / 归一 ----------------

d = RW.describe_watch(row, price=258.8)
ck("00100" in d and "258.8" in d, "describe 带代码/现价：%s" % d)
ck("系统判断" in d, "describe 带系统判断状态")
d2 = RW.describe_watch({**row, "verdict_action": "buy"}, price=258.8)
ck("可考虑新建仓" in d2, "describe 显示系统判断结论：%s" % d2)
d3 = RW.describe_watch({**row, "verdict_action": "avoid"}, price=258.8)
ck("不建议买" in d3, "describe 显示 avoid：%s" % d3)




# ---------------- 8. 清仓事件识别（2026-12-27 生产库真实流水钉死）----------------
# 🔴 下面两份流水是**逐笔照抄生产库 sa_trades**（2026-12-27 实查）。
# 老口径在这里错了 4 处，全部钉死：
#   ① 11-10 卖到只剩 20 股、10:30 又买回 2940 股 → 被当成一次清仓（假事件）
#   ② 11-18 清仓批次被算成 180 股 / 117.6（真值 2240 股 / 116.75）
#   ③ 12-04 卖到 0 股 → 真清仓被漏掉
#   ④ 12-11 卖到 0 股 → 真清仓被漏掉

def _t(date, side, n, price, id=0):
    return {"trade_date": date, "side": side, "shares": n, "price": price, "id": id}


REAL_00100 = [
    _t("2026-08-25 13:09:49", "buy", 280, 315.0, 239),
    _t("2026-08-31 14:21:15", "sell", 280, 353.2, 240),   # 清仓1：小赚
    _t("2026-09-24 11:18:23", "buy", 140, 281.4, 50),
    _t("2026-10-28 14:42:35", "buy", 160, 180.7, 54),
    _t("2026-11-06 10:14:01", "buy", 300, 157.6, 62),
    _t("2026-11-10 09:38:20", "sell", 260, 169.0, 82),
    _t("2026-11-10 09:38:20", "sell", 280, 169.0, 83),
    _t("2026-11-10 09:38:20", "sell", 40, 169.0, 84),     # 卖到只剩 20 股
    _t("2026-11-10 10:30:06", "buy", 2940, 174.6, 76),    # 同日买回 → 不是清仓
    _t("2026-11-11 14:15:34", "sell", 800, 180.1, 93),
    _t("2026-11-12 13:56:13", "buy", 180, 167.4, 103),
    _t("2026-11-13 13:28:01", "buy", 300, 152.0, 107),
    _t("2026-11-13 13:28:01", "buy", 120, 152.0, 108),
    _t("2026-11-13 13:36:29", "buy", 1020, 153.2, 110),
    _t("2026-11-13 14:07:33", "sell", 1680, 153.0, 114),
    _t("2026-11-16 09:41:41", "buy", 160, 136.5, 137),
    _t("2026-11-18 10:25:57", "sell", 320, 115.9, 126),
    _t("2026-11-18 10:25:57", "sell", 360, 115.9, 127),
    _t("2026-11-18 10:25:57", "sell", 200, 115.9, 128),
    _t("2026-11-18 10:25:57", "sell", 200, 115.9, 129),
    _t("2026-11-18 10:25:57", "sell", 40, 115.8, 131),
    _t("2026-11-18 14:12:47", "sell", 40, 117.6, 133),
    _t("2026-11-18 14:12:47", "sell", 640, 117.6, 134),
    _t("2026-11-18 14:12:47", "sell", 260, 117.6, 135),
    _t("2026-11-18 14:12:47", "sell", 180, 117.6, 138),   # 清仓2：大亏（只剩20股）
    _t("2026-12-01 13:33:05", "buy", 40, 111.6, 317),
    _t("2026-12-01 14:22:00", "buy", 40, 110.8, 318),
    _t("2026-12-04 09:36:34", "sell", 100, 176.4, 327),   # 清仓3：卖光
    _t("2026-12-08 14:47:17", "buy", 20, 169.1, 349),
    _t("2026-12-11 13:05:25", "sell", 20, 215.0, 386),    # 清仓4：卖光
]

evs = RW.clear_events(REAL_00100)
dates = [e["date"] for e in evs]
ck(dates == ["2026-08-31", "2026-11-18", "2026-12-04", "2026-12-11"],
   "识别出 4 次清仓且**不含** 11-10 那次（实得 %s）" % dates)
ck("2026-11-10" not in dates, "11-10 卖到 20 股当天又买回 → 是做T不是止损，不算清仓")

d11 = [e for e in evs if e["date"] == "2026-11-18"][0]
ck(d11["shares"] == 2240, "11-18 清仓批次 2240 股（实得 %s）" % d11["shares"])
ck(abs(d11["price"] - 116.75) < 0.01,
   "11-18 清仓均价 ≈116.75（用户自己记得的价，实得 %s）" % d11["price"])
ck(d11["realized"] < -100000, "11-18 本轮亏大钱（实得 %s）" % d11["realized"])
ck(d11["net_after"] == 20, "11-18 清仓后剩 20 股（实得 %s）" % d11["net_after"])

d1204 = [e for e in evs if e["date"] == "2026-12-04"][0]
ck(d1204["shares"] == 100 and abs(d1204["price"] - 176.4) < 0.01,
   "12-04 卖光 100 股 @176.4 认成清仓（老口径漏了这次）")
d1211 = [e for e in evs if e["date"] == "2026-12-11"][0]
ck(d1211["shares"] == 20 and abs(d1211["price"] - 215.0) < 0.01,
   "12-11 卖光 20 股 @215 认成清仓（老口径漏了这次）")

worst = RW.worst_clear_event(REAL_00100)
ck(worst.get("date") == "2026-11-18",
   "最亏的那次清仓 = 11-18（不是 8-31 小赚那次），实得 %s" % worst.get("date"))
ck(abs(worst.get("price", 0) - 116.75) < 0.01, "最亏那次清仓价 = 116.75（实得 %s）" % worst.get("price"))

latest = RW.latest_clear_event(REAL_00100)
ck(latest.get("date") == "2026-12-11",
   "最近一次清仓 = 12-11（实得 %s）" % latest.get("date"))

net, peak = RW.position_after(REAL_00100)
ck(net == 0, "回放后净持仓 = 0（实得 %s）" % net)
ck(RW.is_cleared(net, peak), "净持仓 0 → 已清仓")
ck(RW.is_cleared(20, 3780), "剩 20/3780（99.5% 卖光）→ 也算已清仓")
ck(not RW.is_cleared(100, 100), "手上还有 100 股（本轮峰值 100）→ 不算清仓")

# 688795 摩尔线程-U：真实流水，买 307 全在 08-05，10-28 减 200，11-06 卖光 107
REAL_688795 = [
    _t("2026-08-05 14:01:46", "buy", 307, 597.0, 272),
    _t("2026-10-28 14:31:03", "sell", 200, 380.77, 53),
    _t("2026-11-06 09:53:13", "sell", 107, 331.23, 64),
]
ev795 = RW.clear_events(REAL_688795)
ck(len(ev795) == 1 and ev795[0]["date"] == "2026-11-06",
   "688795 只认一次清仓（11-06 卖光），实得 %s" % [e["date"] for e in ev795])
ck(ev795[0]["shares"] == 307, "688795 清仓批次 307 股（实得 %s）" % ev795[0]["shares"])
ck(abs(ev795[0]["price"] - 363.5036) < 0.01,
   "688795 清仓均价 363.50（整批 307 股加权，实得 %s）" % ev795[0]["price"])
ck(ev795[0]["realized"] < -70000, "688795 本轮亏 7 万多（实得 %s）" % ev795[0]["realized"])

# 少量残仓不算清仓：100 股卖到剩 50 股 → 还在持仓
half = [_t("2026-01-01 10:00:00", "buy", 100, 10.0, 1),
         _t("2026-01-02 10:00:00", "sell", 50, 11.0, 2)]
net2, peak2 = RW.position_after(half)
ck(not RW.is_cleared(net2, peak2), "100 股卖到剩 50 股 → 不算清仓")
ck(len(RW.clear_events(half)) == 0, "没清仓 → 没有清仓事件")

# 清空就是清仓
allout = [_t("2026-01-01 10:00:00", "buy", 100, 10.0, 1),
           _t("2026-01-02 10:00:00", "sell", 100, 11.0, 2)]
ck(len(RW.clear_events(allout)) == 1, "全卖光 → 一个清仓事件")
ck(RW.is_cleared(0, 100), "净持仓 0 → 已清仓")

# 同日买回 → 那次不算清仓（止损清空 vs 日内做T）
tday = [_t("2026-01-01 10:00:00", "buy", 1000, 10.0, 1),
        _t("2026-01-02 09:30:00", "sell", 980, 9.0, 2),
        _t("2026-01-02 10:30:00", "buy", 500, 9.2, 3)]
ck(len(RW.clear_events(tday)) == 0, "同日买回 → 那次不算清仓")
tday2 = [_t("2026-01-01 10:00:00", "buy", 1000, 10.0, 1),
         _t("2026-01-02 09:30:00", "sell", 980, 9.0, 2),
         _t("2026-01-05 10:30:00", "buy", 500, 9.2, 3)]
ev2 = RW.clear_events(tday2)
ck(len(ev2) == 1 and ev2[0]["date"] == "2026-01-02", "隔天买回 → 那次仍算清仓")

# 卖出超过持仓 → 账目不合法，直接报错（口径同 app.calc_position）
try:
    RW.clear_events([_t("2026-01-01 10:00:00", "buy", 100, 10.0, 1),
                     _t("2026-01-02 10:00:00", "sell", 150, 11.0, 2)])
    ck(False, "卖出超过持仓 → 应该报错")
except ValueError:
    ck(True, "卖出超过持仓 → 报错（账目不合法，不静默算错）")
# ---------------- 9. 判定落库 + 命中记账（DB 助手） ----------------
# 🔴 判定结果必须落库 —— 用户问「为什么没提醒我」时，答案就在这几列里。


class RecCur(FakeCur):
    def __init__(self):
        FakeCur.__init__(self)
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        self.rowcount = 1


class RecConn(FakeConn):
    def __init__(self):
        FakeConn.__init__(self)
        self.cur = RecCur()


rc = RecConn()
ok = RW.record_verdict(rc, 7, "buy", 65.2, 0.62, "系统判断：可考虑新建仓",
                        258.8, now=now)
ck(ok, "record_verdict 写成功")
_sql, _p = rc.cur.executed[-1]
ck("record_verdict" in _sql, "走的是 record_verdict 语句")
ck(_p[0] == "buy" and abs(float(_p[1]) - 65.2) < 1e-6,
   "落库参数带 action/score（%s）" % (_p[:3],))
ck(_p[2] is not None and abs(float(_p[2]) - 0.62) < 1e-6, "落库参数带置信度")
ck("可考虑新建仓" in _p[3], "落库参数带判定原因")

ac = RecConn()
ok = RW.mark_alerted(ac, 7, 258.8, now=now)
ck(ok, "mark_alerted 成功")
_sql2, _p2 = ac.cur.executed[-1]
ck("alerted" in _sql2, "走的是 alerted 语句")
ck("status = 'active'" in _sql2, "命中后**保持 active**（不一次消耗）")
ck("status = 'triggered'" not in _sql2, "不再把 status 置成 triggered")
ck("last_triggered_at" in _sql2, "写 last_triggered_at（冷却用）")
ck(not hasattr(RW, "mark_triggered"), "旧的一次性语义 mark_triggered 已删掉")

for _c in ("verdict_action", "verdict_score", "verdict_conf", "verdict_why",
           "last_triggered_at", "cooldown_days"):
    ck(_c in RW.DDL, "DDL 里有新列 %s" % _c)


# ---------------- 10. ST/退市风险票不推接回提醒 ----------------
print("\n%s  %d 项断言，失败 %d" % ("PASS" if not FAILED else "FAIL", COUNT, len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - %s" % f)
    raise SystemExit(1)
