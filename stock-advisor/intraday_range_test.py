# -*- coding: utf-8 -*-
"""intraday_range 离线测试：纯 stub，不联网不碰库不 import app。

跑法：python intraday_range_test.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import intraday_range as IR  # noqa: E402

_PASS = 0
_FAIL = []


def ck(cond, label):
    global _PASS
    if cond:
        _PASS += 1
        print("PASS", label)
    else:
        _FAIL.append(label)
        print("FAIL", label)


def close(a, b, tol=0.02, label=""):
    ck(a is not None and b is not None and abs(a - b) <= tol,
       "%s (%r vs %r)" % (label, a, b))


def deps(**kw):
    d = {
        "trades_on_day": lambda: [],
        "close_positions": lambda: {},
        "close_cash_cny": lambda: 0.0,
        "prev_close_total_cny": lambda: None,
        "minute_prices": lambda code: [],
        "fx": lambda: 0.85,
        "now_hhmm": lambda: None,
    }
    d.update(kw)
    return d


# ---------------- basis_of：末点价格基准 ----------------
ck(IR.basis_of("16:00") == "HK16:00", "basis 16:00 -> 港股收盘")
ck(IR.basis_of("15:00") == "A15:00", "basis 15:00 -> 只有A股收盘")
ck(IR.basis_of("11:20") == "A11:20", "basis 其它时刻")
ck(IR.basis_of(None) is None, "basis 空 -> None")
ck(IR.basis_of("") is None, "basis 空串 -> None")

# ---------------- is_final_basis：半成品不算数（2026-12-17 第 2 轮 bug 1） ----------------
# 盘中被 /api/intraday-assets 存下的当天快照 basis 是 "A10:30" 这类 -> 半成品，
# 收盘后必须重算，否则月表一直显示上午那一版。
ck(IR.is_final_basis("HK16:00") is True, "final HK16:00 -> 收完")
ck(IR.is_final_basis("A15:00") is True, "final A15:00 -> 收完")
ck(IR.is_final_basis("A10:30") is False, "final A10:30 -> 盘中半成品")
ck(IR.is_final_basis("A14:55") is False, "final A14:55 -> 盘中半成品")
ck(IR.is_final_basis(None) is False, "final None -> 不算最终")
ck(IR.is_final_basis("") is False, "final 空串 -> 不算最终")
ck(IR.is_final_basis("15:00") is False, "final 裸时间戳 -> 不认（必须带前缀）")

# ---------------- 场景1：单票、无成交 ----------------
PX = [("09:35", 10.0), ("10:05", 11.0), ("14:35", 9.0), ("15:00", 9.5)]
row = IR.build_day(deps(
    close_positions=lambda: {"600001": 1000},
    close_cash_cny=lambda: 50000.0,
    prev_close_total_cny=lambda: 59900.0,
    minute_prices=lambda c: PX,
    codes_total=1,
), "2026-12-15")
ck(row["ready"], "S1 ready")
ck(row["date"] == "2026-12-15" and row["month"] == "2026-12", "S1 日期/月份")
close(row["peak_total_cny"], 50000 + 11000, label="S1 峰值 11.0*1000+现金")
close(row["low_total_cny"], 50000 + 9000, label="S1 最低 9.0*1000+现金")
ck(row["peak_t"] == "10:05" and row["low_t"] == "14:35", "S1 峰谷时刻")
close(row["close_total_cny"], 50000 + 9500, label="S1 收盘（末点 15:00）")
close(row["change_vs_prev_close_cny"], 59500 - 59900, label="S1 较昨收")
ck(row["codes_used"] == 1 and row["codes_total"] == 1, "S1 覆盖只数")
ck(row["price_complete"] is True and row["missing_codes"] == [], "S1 覆盖完整")
ck(row["basis"] == "A15:00", "S1 末点基准 A15:00")
ck(row["points_count"] == 4, "S1 点数")
ck(IR.is_final_basis(row["basis"]) is True, "S1 收完后算最终值")

# ---------------- 场景2：港股按 fx 折算 ----------------
row2 = IR.build_day(deps(
    close_positions=lambda: {"02513": 300},
    close_cash_cny=lambda: 1000.0,
    prev_close_total_cny=lambda: None,
    minute_prices=lambda c: [("09:35", 430.0), ("16:00", 441.8)],
    fx=lambda: 0.8562,
    codes_total=1,
), "2026-12-16")
close(row2["peak_total_cny"], 1000 + 300 * 441.8 * 0.8562, tol=0.5, label="S2 港股峰值折CNY")
close(row2["low_total_cny"], 1000 + 300 * 430.0 * 0.8562, tol=0.5, label="S2 港股最低折CNY")
ck(row2["basis"] == "HK16:00", "S2 末点基准 HK16:00")
ck(row2["change_vs_prev_close_cny"] is None, "S2 无昨收基线 -> None")
ck(IR.is_final_basis(row2["basis"]) is True, "S2 收完后算最终值")

# ---------------- 场景3：缺价票 -> 覆盖不全（关键防线） ----------------
row3 = IR.build_day(deps(
    close_positions=lambda: {"600001": 1000, "02513": 300},
    close_cash_cny=lambda: 0.0,
    prev_close_total_cny=lambda: 0.0,
    minute_prices=lambda c: ([] if c == "02513" else [("15:00", 10.0)]),
    codes_total=2,
), "2026-12-16")
ck(row3["price_complete"] is False, "S3 缺价 -> 不完整")
ck(row3["missing_codes"] == ["02513"], "S3 点名缺哪只")
ck(row3["codes_used"] == 1 and row3["codes_total"] == 2, "S3 覆盖只数 1/2")

# ---------------- 场景4：盘中买入分段（持仓/现金按成交时刻） ----------------
TRADES = [{"code": "600001", "side": "buy", "price": 10.0, "shares": 1000,
           "hhmm": "10:00", "is_hk": False}]
row4 = IR.build_day(deps(
    trades_on_day=lambda: TRADES,
    close_positions=lambda: {"600001": 1000},
    close_cash_cny=lambda: 0.0,
    prev_close_total_cny=lambda: 0.0,
    minute_prices=lambda c: [("09:35", 9.0), ("10:05", 11.0), ("15:00", 12.0)],
    codes_total=1,
), "2026-12-16")
close(row4["peak_total_cny"], 1000 * 12.0, label="S4 峰值（收盘 12.0）")
# 09:35 还没买：持仓 0，但**现金是 10000**（收盘现金 0 是买入后扣掉的），
# 回退到开盘时应是「买入前的现金」—— 总资产 = 10000，不是 0。
close(row4["low_total_cny"], 10000.0, label="S4 最低（09:35 未持有，只剩现金 10000）")
ck(row4["low_t"] == "09:35", "S4 最低时刻 09:35")

# ---------------- 场景5：盘中快照（半成品）——第 2 轮 bug 1 的现场复现 ----------------
snap = IR.build_day(deps(
    close_positions=lambda: {"600001": 1000},
    close_cash_cny=lambda: 50000.0,
    prev_close_total_cny=lambda: 59900.0,
    minute_prices=lambda c: [("09:35", 10.0), ("10:30", 11.5)],
    now_hhmm=lambda: "10:30",
    codes_total=1,
), "2026-12-16")
ck(snap["basis"] == "A10:30", "S5 盘中快照 basis=A10:30")
ck(IR.is_final_basis(snap["basis"]) is False, "S5 盘中快照不算最终值（要重算）")
ck(IR.is_final_basis("HK16:00") and not IR.is_final_basis("A10:30"),
   "S5 最终值判定只认收完的基准")

# ---------------- row_from_intraday：复用已有曲线不重演 ----------------
out = {"ready": True, "points": [{"t": "15:00", "total_cny": 123.0}],
       "peak": {"t": "11:00", "total_cny": 456.0},
       "lowest": {"t": "10:00", "total_cny": 100.0},
       "open_total_cny": 110.0, "close_total_cny": 123.0,
       "change_vs_prev_close_cny": -7.0, "codes_used": ["a", "b"],
       "missing_codes": [], "price_complete": True, "notes": ["n1"]}
r5 = IR.row_from_intraday(out, "2026-12-16", codes_total=2)
ck(r5["peak_total_cny"] == 456.0 and r5["low_total_cny"] == 100.0, "S6 复用曲线的峰谷")
ck(r5["codes_total"] == 2 and r5["codes_used"] == 2, "S6 覆盖只数")
ck(r5["notes"] == ["n1"], "S6 notes 透传")

# ---------------- json_row：对外字段 ----------------
j = IR.json_row(r5)
ck(j["date"] == "2026-12-16" and j["peak_t"] == "11:00" and j["low_t"] == "10:00",
   "S7 json_row 字段")
ck("missing_codes" in j and j["price_complete"] is True, "S7 json_row 覆盖标记")
ck(IR.json_row({}) == {}, "S7 空行 -> 空字典")


# ---------------- 假连接：upsert 形状 + 读回 ----------------
class FakeCur:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, rows=None):
        self.cur = FakeCur(rows)
        self.queries = []

    def cursor(self):
        self.queries.append(self.cur)
        return self.cur

    def commit(self):
        pass


conn = FakeConn()
IR.save_row(conn, r5)
ck(len(conn.queries) == 1 and len(conn.queries[0].calls) == 1, "S8 save_row 一次 upsert")
sql, params = conn.queries[0].calls[0]
ck("ON CONFLICT (date) DO UPDATE" in sql, "S8 upsert 冲突更新")
ck("sa_intraday_range" in sql and len(params) == len(IR._COLS), "S8 参数个数=列数")
ck(params[13] == "" and params[16] == "n1", "S8 缺价串/notes 落位")
# computed_at 靠 DDL 的 DEFAULT now() 插入时给，不在 _COLS 里 → 冲突更新时
# 不显式刷新就永远停在「首次插入」的时间，分不清新旧（2026-12-17 实测）。
ck("computed_at = now()" in sql, "S8 upsert 刷新 computed_at")

rows = [("2026-12-16", 456.0, "11:00", 100.0, "10:00", 110.0, 123.0, -7.0,
         "15:00", 1, 2, 2, "", True, "A15:00", None, "n1")]
loaded = IR.load_month(FakeConn(rows), "2026-12")
ck("2026-12-16" in loaded, "S9 load_month 读到行")
if "2026-12-16" in loaded:
    ck(loaded["2026-12-16"]["peak_total_cny"] == 456.0, "S9 峰值读回")
    ck(loaded["2026-12-16"]["price_complete"] is True, "S9 完整标记读回")
    ck(IR.is_final_basis(loaded["2026-12-16"]["basis"]) is True, "S9 读回的 basis 认得出")
ck(IR.load_month(None, "2026-12") == {}, "S9 无连接 -> 空")
ck(IR.load_month(FakeConn([]), "2026-12") == {}, "S9 无数据 -> 空")

# ---------------- DDL 自检：表名与关键字段 ----------------
for token in ("sa_intraday_range", "price_complete", "peak_total_cny",
              "low_total_cny", "missing_codes", "basis"):
    ck(token in IR.DDL, "S10 DDL 含 %s" % token)

# ---------------- 源码接线断言（与仓库既有风格一致） ----------------
here = os.path.dirname(os.path.abspath(__file__))
app_src = open(os.path.join(here, "app.py"), encoding="utf-8-sig").read()
html_src = open(os.path.join(here, "static", "index.html"), encoding="utf-8").read()
schema_src = open(os.path.join(here, "config_schema.py"), encoding="utf-8-sig").read()
ck('@app.get("/api/intraday-range")' in app_src, "W1 端点已注册")
ck("intraday_range.build_day" in app_src or "intraday_range.row_from_intraday" in app_src,
   "W2 app 调用模块")
ck("intraday_range.DDL" in app_src, "W3 DDL 已接进 init_db")
ck("sa_intraday_range" in app_src, "W4 落库表名出现")
ck("盘中最高(¥)" in html_src and "盘中最低(¥)" in html_src, "W5 前端月表两列")
ck("/api/intraday-range" in html_src, "W6 前端调用新接口")
ck("_daRangeCells" in html_src, "W7 前端渲染单元格")
ck("盘中最高/最低影线" in html_src, "W8 月视图画日内影线")

# 第 3 轮：价格源优先级必须与『日内』曲线一致（口径不能分裂）
m1 = app_src.index("def _range_minute_prices(")
m2 = app_src.index("def _intraday_minute_prices(")
m3 = app_src.index("def _intraday_range_calc(")
rng_block = app_src[m1:m3]
ck(rng_block.index('if db.get(code):') < rng_block.index("tx = _tx_day_minute(code).get(date)"),
   "W15 月表极值：库里5分钟K 优先、腾讯兜底")
ck(rng_block.index('stats["db5m"] += 1') < rng_block.index('stats["tx1m"] += 1'),
   "W16 来源统计顺序与取数顺序一致")
ck("逐字同序" in rng_block, "W17 注释写明与日内曲线同序")

# 第 2 轮：半成品重算 + 每日自动落库守护线程
ck("intraday_range.is_final_basis" in app_src, "W9 端点用 is_final_basis 判定半成品")
ck("_intraday_range_loop" in app_src, "W10 有自动落库守护线程")
ck('_start_daemon(_intraday_range_loop, "sa_intraday_range")' in app_src, "W11 守护线程已启动")
ck("_intraday_range_capture_once" in app_src, "W12 补算函数已接线")
ck('"intraday_range"' in schema_src, "W13 配置段已加")
ck("capture_time" in schema_src, "W14 配置项 capture_time")

print()
print("共 %d 项断言，失败 %d" % (_PASS, len(_FAIL)))
if _FAIL:
    print("失败项：")
    for x in _FAIL:
        print("  -", x)
    sys.exit(1)
