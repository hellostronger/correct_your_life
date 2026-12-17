"""trade_reason 离线测试：纯逻辑，不连库、不 import app（app 一 import 就起守护线程）。

跑法：python trade_reason_test.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trade_reason as TR  # noqa: E402

N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError(f"#{N} {label}")


# ---------------- 1. 理由清洗 ----------------
print("1. 理由清洗")
t, e = TR.normalize_reason("  因为花旗下调目标价  ")
ck(t == "因为花旗下调目标价" and e == "", "去首尾空白")
t, e = TR.normalize_reason("")
ck(t == "" and e, "空理由报错")
t, e = TR.normalize_reason("   \n  \n  ")
ck(e, "纯空白报错")
t, e = TR.normalize_reason("a\x00b\x07c")
ck("\x00" not in t and "\x07" not in t, "控制字符被去掉")
t, e = TR.normalize_reason("换行\n\n\n\n保留")
ck(t.count("\n") <= 2 and "保留" in t, "连续空行压成一个")
t, e = TR.normalize_reason("x" * 2000)
ck(len(t) <= TR.MAX_REASON_CHARS + 1 and t.endswith("…"), "超长截断并标记")
t, e = TR.normalize_reason("我觉得这只票不错")
ck(t == "我觉得这只票不错", "原话不改写（不润色）")
t, e = TR.normalize_reason("第一行\r\n第二行")
ck("\r" not in t and "\n" in t, "CRLF 归一成 LF")

# ---------------- 2. 目标笔匹配 ----------------
print("2. 目标笔匹配")
ROWS = [
    {"id": 386, "code": "00100", "side": "sell", "trade_date": "2026-12-11 13:05:25",
     "shares": 20, "price": 215.0},
    {"id": 300, "code": "00100", "side": "buy", "trade_date": "2026-09-01 10:00:00",
     "shares": 100, "price": 250.0},
    {"id": 301, "code": "600839", "side": "buy", "trade_date": "2026-10-05 10:00:00",
     "shares": 500, "price": 8.0},
]
r, e = TR.pick_target(ROWS, trade_id=386)
ck(r and r["id"] == 386 and e == "", "id 精确命中")
r, e = TR.pick_target(ROWS, trade_id=999)
ck(r is None and "没有" in e, "id 不存在 → 如实说没有，不猜")
r, e = TR.pick_target(ROWS, code="600839")
ck(r and r["id"] == 301 and e == "", "代码唯一 → 命中")
r, e = TR.pick_target(ROWS, code="00100")
ck(r and r["id"] == 386 and "最近的一笔" in e,
   "代码多笔 → 取最近一笔，并把多笔情况当提醒转告用户（不卡住）")
r, e = TR.pick_target(ROWS, code="00100", side="buy")
ck(r and r["id"] == 300, "代码 + 方向 → 命中对应方向")
r, e = TR.pick_target(ROWS)
ck(r is None and e, "没说 id 也没说代码 → 报错")
r, e = TR.pick_target([], trade_id=1)
ck(r is None and e, "候选为空 → 报错")
SAME = [
    {"id": 1, "code": "00100", "side": "buy", "trade_date": "2026-12-11 13:05:25",
     "shares": 20, "price": 215.0},
    {"id": 2, "code": "00100", "side": "buy", "trade_date": "2026-12-11 13:05:25",
     "shares": 20, "price": 215.0},
]
r, e = TR.pick_target(SAME, code="00100")
ck(r is not None and e == "", "同日同向同股数同价 = 同一笔重影，不算歧义")

# 提醒与错误要分得开：row is None 才是失败
r, e = TR.pick_target(ROWS, code="99999")
ck(r is None and "没有代码" in e, "代码不存在 → 错误（不是提醒）")

# ---------------- 3. FIFO 配对 ----------------
print("3. FIFO 配对算已实现盈亏")
T = [
    {"id": 1, "code": "X", "side": "buy", "shares": 100, "price": 10.0,
     "trade_date": "2026-09-01 10:00:00", "reason": "看好"},
    {"id": 2, "code": "X", "side": "buy", "shares": 100, "price": 12.0,
     "trade_date": "2026-09-05 10:00:00", "reason": "加仓"},
    {"id": 3, "code": "X", "side": "sell", "shares": 100, "price": 15.0,
     "trade_date": "2026-09-20 10:00:00", "reason": "止盈"},
]
p = TR.pair_trades(T)
ck(p[3]["realized_pct"] == 50.0, "卖出配 FIFO 到最早那笔：+50%%（实际 %s）" % p[3]["realized_pct"])
ck(p[1]["closed"] is True and p[1]["realized_pct"] == 50.0, "被消耗的买入笔标 closed")
ck(p[2]["closed"] is False, "没被卖掉的买入笔不标 closed")
ck(p[2]["realized_pct"] is None, "未平仓不给浮盈")
T2 = [
    {"id": 1, "code": "Y", "side": "sell", "shares": 50, "price": 5.0,
     "trade_date": "2026-09-01 10:00:00", "reason": ""},
]
p2 = TR.pair_trades(T2)
ck(p2[1]["oversold"] is True, "卖出超出持仓 → 标 oversold，不假装全平")

# ---------------- 4. 样本组装 ----------------
print("4. 蒸馏样本组装")
TRADES = [
    {"id": 1, "code": "X", "side": "buy", "shares": 100, "price": 10.0,
     "trade_date": "2026-09-01 10:00:00", "reason": "看好基本面"},
    {"id": 2, "code": "X", "side": "sell", "shares": 100, "price": 15.0,
     "trade_date": "2026-09-20 10:00:00", "reason": "涨到目标位"},
    {"id": 3, "code": "Z", "side": "buy", "shares": 10, "price": 3.0,
     "trade_date": "2026-09-21 10:00:00", "reason": ""},
]
s = TR.build_samples(TRADES)
ck(len(s) == 2, "只取有理由的（无理由的不进样本）")
ck(s[0]["closed"] is True and s[0]["realized_pct"] == 50.0, "样本带已实现结果")
ck(s[1]["closed"] is False, "未平仓样本明确标记")

# ---------------- 5. 蒸馏 prompt ----------------
print("5. 蒸馏 prompt")
prompt = TR.build_distill_prompt(s)
ck("看好基本面" in prompt and "涨到目标位" in prompt, "prompt 里含理由原文")
ck("+50.00%" in prompt, "prompt 里含已实现结果")
ck("未平仓" in prompt, "未平仓如实标注")
long_s = [dict(x, reason="理" * 500) for x in s]
p2 = TR.build_distill_prompt(long_s, max_chars=800)
ck(len(p2) < 4000 and "截断" in p2, "超长截断且如实标注")

# ---------------- 6. 解析模型输出 ----------------
print("6. 解析模型输出")
good = json.dumps([
    {"title": "追高是大忌", "scope": "general", "code": "", "side": "buy",
     "pattern": "大涨后追进去的胜率低", "rule": "大涨后等回踩再买",
     "evidence": "#1 看好基本面", "sample_count": 3, "win_count": 1},
], ensure_ascii=False)
ls = TR.parse_lessons(good)
ck(len(ls) == 1 and ls[0]["title"] == "追高是大忌", "正常 JSON 解析")
ck(ls[0]["sample_count"] == 3 and ls[0]["win_count"] == 1, "样本数/盈利数保留")
ls = TR.parse_lessons("```json\n" + good + "\n```")
ck(len(ls) == 1, "容忍 ```json 包裹")
ls = TR.parse_lessons("好的，以下是结果：\n" + good + "\n希望有用")
ck(len(ls) == 1, "容忍前后废话")
ls = TR.parse_lessons("[]")
ck(ls == [], "空数组 → 没有教训（样本不足就诚实说没有）")
ls = TR.parse_lessons("完全不是 JSON")
ck(ls == [], "非 JSON → 空")
ls = TR.parse_lessons(json.dumps([{"title": "", "pattern": "x"},
                                  {"title": "有标题", "pattern": ""},
                                  {"title": "好的", "pattern": "有模式"}]))
ck(len(ls) == 1 and ls[0]["title"] == "好的", "非法元素丢弃，只留完整的一条")
ls = TR.parse_lessons(json.dumps([{"title": "t", "pattern": "p", "scope": "瞎写",
                                   "side": "hold", "sample_count": 5, "win_count": 9}]))
ck(ls[0]["scope"] == "general" and ls[0]["side"] == "", "非法 scope/side 归一到合法值")
ck(ls[0]["win_count"] == 5, "win_count 不得超过 sample_count")
ck(len(TR.parse_lessons(json.dumps([{"title": "t%d" % i, "pattern": "p"}
                                    for i in range(9)]))) == 5, "最多留 5 条")

# ---------------- 7. 教训回注 ----------------
print("7. 教训回注 prompt")
rows = [
    {"id": 1, "status": "new", "scope": "general", "rule": "没采纳的",
     "pattern": "p"},
    {"id": 2, "status": "adopted", "scope": "general", "rule": "大涨后等回踩",
     "pattern": "p"},
    {"id": 3, "status": "adopted", "scope": "code", "code": "00100", "side": "buy",
     "rule": "00100 只在低位买", "pattern": "p"},
    {"id": 4, "status": "rejected", "scope": "general", "rule": "否决的",
     "pattern": "p"},
]
inj = TR.lessons_for_prompt(rows)
ck("大涨后等回踩" in inj and "00100 只在低位买" in inj, "已采纳的进上下文")
ck("没采纳的" not in inj and "否决的" not in inj, "未采纳/已否决的不进上下文")
ck("[00100/buy]" in inj, "个股级教训带标签")
ck("以事实为准" in inj, "注入块声明冲突时以事实为准")
ck(TR.lessons_for_prompt([]) == "", "没有教训 → 不注入空块")
ck(TR.lessons_for_prompt([{"status": "new", "rule": "x"}]) == "", "全是未采纳 → 不注入")

# ---------------- 8. DDL 静态断言 ----------------
print("8. DDL")
ddl = TR.DDL
ck("ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS reason TEXT" in ddl,
   "sa_trades 加 reason 列（IF NOT EXISTS 幂等）")
ck("CREATE TABLE IF NOT EXISTS sa_trade_lessons" in ddl, "新建 sa_trade_lessons 表")
ck("status" in ddl and "adopted" in ddl, "教训有状态字段")
ck("CREATE TABLE IF NOT EXISTS sa_paper_reflections" not in ddl,
   "不复用模拟盘的经验表（表名只出现在注释里，不建表）")

# ---------------- 9. 端到端（stub 掉 DB） ----------------
print("9. 蒸馏端到端（stub DB）")
_saved = {}
TR.list_trades_with_reason = lambda code="", limit=500: list(TRADES)
TR.save_lessons = lambda lessons, source="distill": (_saved.setdefault("l", lessons), len(lessons))[1]
out = TR.distil_now(ask_fn=lambda p: good)
ck(out["ok"] is True and out["lessons"] == 1 and out["samples"] == 2,
   "蒸馏跑通：样本 2 条 → 1 条教训")
ck("大涨后等回踩" not in json.dumps(out, ensure_ascii=False), "返回里是标题不是原文")
out2 = TR.distil_now(ask_fn=lambda p: (_ for _ in ()).throw(RuntimeError("网关炸了")))
ck(out2["ok"] is False and "网关炸了" in out2["error"], "LLM 挂了 → 如实报错，不假装成功")
TR.list_trades_with_reason = lambda code="", limit=500: []
out3 = TR.distil_now(ask_fn=lambda p: good)
ck(out3.get("skipped") is True, "没有理由 → 跳过并说明")

# ---------------- 10. 红线：只写 reason，不碰成交事实 ----------------
print("10. 红线")
src = Path(TR.__file__).read_text(encoding="utf-8")
ck("UPDATE sa_trades SET reason = %s" in src, "写库只更新 reason 一列")
ck("UPDATE sa_trades SET price" not in src and "UPDATE sa_trades SET shares" not in src,
   "不碰价/股数（那是 trade_amend 的活）")
# 用 AST 真检查顶层 import（不能靠字符串匹配 —— docstring 里也写着这两个词）
import ast  # noqa: E402
_top_imports = []
for _node in ast.parse(src).body:
    if isinstance(_node, ast.Import):
        _top_imports += [a.name for a in _node.names]
    elif isinstance(_node, ast.ImportFrom):
        _top_imports.append(_node.module or "")
ck(not any(n == "app" or n.startswith("app.") for n in _top_imports),
   "模块顶层不 import app（AST 检查，不是字符串匹配）")
ck(any("from app import get_conn" in ln for ln in src.splitlines()),
   "DB 访问是延迟 import（写在函数体内）")

print()
print(f"trade_reason_test: {N}/{N} 全过")
