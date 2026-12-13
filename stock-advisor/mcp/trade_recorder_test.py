"""记账纯逻辑离线测试（mcp/trade_recorder_test.py）。

不连库、不 import app、不需要 fastmcp —— 只测「归一 / 校验 / 查重 / 复述」。
跑法：python mcp/trade_recorder_test.py
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import trade_recorder as tr  # noqa: E402

PASS = 0
FAIL = 0


def ck(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ok  %s" % msg)
    else:
        FAIL += 1
        print("  FAIL %s" % msg)


print("① 方向归一")
for raw, want in [("买入", "buy"), ("买", "buy"), ("buy", "buy"), ("B", "buy"),
                   ("卖出", "sell"), ("卖", "sell"), ("sell", "sell"), ("SELL", "sell"),
                   ("卖掉", "sell"), ("减仓", "sell")]:
    ck(tr.norm_side(raw) == want, "%s → %s" % (raw, want))
ck(tr.norm_side("涨了") == "", "认不出的方向 → 空串（不猜）")

print("② 代码归一")
ck(tr.norm_code("HK.00100") == "00100", "去 HK. 前缀")
ck(tr.norm_code("00100") == "00100", "港股 5 位原样")
ck(tr.norm_code("SH600000") == "600000", "去 SH 前缀")
ck(tr.norm_code(" 600000 ") == "600000", "去空格")

print("③ 载荷校验")
p, err = tr.build_payload("HK.00100", "卖出", 20, 215.0, "2026-12-11")
ck(err == "" and p["code"] == "00100" and p["side"] == "sell" and p["shares"] == 20
   and p["price"] == 215.0 and p["trade_date"] == "2026-12-11",
   "正常参数 → 载荷正确")
for args, why in [
    (("ABC", "buy", 10, 1.0, "2026-12-11"), "代码不是数字"),
    (("00100", "涨", 10, 1.0, "2026-12-11"), "方向认不出"),
    (("00100", "buy", 0, 1.0, "2026-12-11"), "股数为 0"),
    (("00100", "buy", -5, 1.0, "2026-12-11"), "股数为负"),
    (("00100", "buy", 10, 0, "2026-12-11"), "价格为 0"),
    (("00100", "buy", 10, -1, "2026-12-11"), "价格为负"),
    (("00100", "buy", 10, 1.0, "2026/12/11"), "日期格式不对"),
    (("00100", "buy", "十", 1.0, "2026-12-11"), "股数不是整数"),
    (("00100", "buy", 10, "便宜", "2026-12-11"), "价格不是数字"),
]:
    p2, err2 = tr.build_payload(*args)
    ck(err2 != "" and p2 == {}, "%s → 报错（不替用户补默认值）" % why)

print("④ 查重")
rows = [
    {"id": 7, "code": "00100", "side": "buy", "shares": 20, "price": 169.1,
     "trade_date": "2026-12-08 14:47:17"},
    {"id": 9, "code": "00100", "side": "sell", "shares": 20, "price": 215.0,
     "trade_date": "2026-12-11 13:05:25"},
]
base = {"code": "00100", "side": "sell", "shares": 20, "price": 215.0,
        "trade_date": "2026-12-11"}
d = tr.find_duplicate(rows, base)
ck(d is not None and d.get("id") == 9, "同日同向同股数同价 → 判为重复（#9）")
ck(tr.find_duplicate(rows, dict(base, trade_date="2026-12-10")) is None,
   "日期不同 → 不是重复")
ck(tr.find_duplicate(rows, dict(base, side="buy")) is None, "方向不同 → 不是重复")
ck(tr.find_duplicate(rows, dict(base, shares=10)) is None, "股数不同 → 不是重复")
ck(tr.find_duplicate(rows, dict(base, price=214.9)) is None, "价格不同 → 不是重复")
ck(tr.find_duplicate(rows, dict(base, code="00700")) is None, "代码不同 → 不是重复")
ck(tr.find_duplicate([], base) is None, "空流水 → 不重复")
ck(tr.find_duplicate(None, base) is None, "None 流水 → 不重复")
ck(tr.find_duplicate([{"code": "00100", "side": "sell", "shares": "x"}], base) is None,
   "脏数据不误判")

print("⑤ 复述")
ck(tr.describe(base) == "00100 卖出 20股@215.0（2026-12-11）", "复述格式正确")
ck("今天" in tr.describe(dict(base, trade_date="")), "没给日期 → 说今天")

print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
