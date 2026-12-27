# -*- coding: utf-8 -*-
"""picker_advice 离线回归（2026-12-28）。

覆盖：配置合并 / 成本口径 / Wilson 区间 / 秩相关 / 建议留痕（含幂等）/
事后评估（未来数据不够时不写）/ 胜率分组（buy 正向、avoid 反向、watch 不判胜负）/
分项有效性报告。

**不碰真库、不联网**：所有 DB 访问走 FakeConn。
"""

import sys
import pathlib

BASE = pathlib.Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import picker_advice as PA  # noqa: E402

_n = [0]


def ck(cond, label):
    _n[0] += 1
    print(("  ok  " if cond else "  FAIL") + " %s" % label)
    if not cond:
        raise AssertionError(label)


def close(a, b, tol=0.01):
    return a is not None and b is not None and abs(a - b) <= tol


# ---------------- 假连接 ----------------

class FakeCur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.executed.append((sql, args))
        self.conn._rows = self.conn.router(sql, args)

    def fetchall(self):
        return self.conn._rows

    def fetchone(self):
        return self.conn._rows[0] if self.conn._rows else None


class FakeConn:
    def __init__(self, router):
        self.router = router
        self.executed = []
        self._rows = []
        self.commits = 0

    def cursor(self):
        return FakeCur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


def sql_of(conn):
    return " ".join(s for s, _ in conn.executed)


# ---------------- 1. 配置与基础工具 ----------------

print("[1] 配置合并 / 市场判定 / 成本")
c0 = PA.conf_of(None)
ck(c0["horizons"] == [5, 10, 20], "默认 horizons = 5/10/20")
c1 = PA.conf_of({"cost_bps": {"a": {"sell": 12.0}}})
ck(c1["cost_bps"]["a"]["buy"] == 3.0 and c1["cost_bps"]["a"]["sell"] == 12.0,
   "cost_bps 深合并：只覆盖 sell，buy 保持默认")
ck(c1["cost_bps"]["hk"]["buy"] == 13.0, "另一市场不受影响")
ck(PA.conf_of({"horizons": [7, "x", 0]})["horizons"] == [7], "horizons 过滤非法值")
ck(PA.market_of("00100") == "hk" and PA.market_of("600000") == "a", "5 位=港股，其余=A 股")
ck(close(PA.cost_pct("a", c0), 0.11), "A 股双边成本 11bps = 0.11%")
ck(close(PA.cost_pct("hk", c0), 0.26), "港股双边成本 26bps = 0.26%")

print("[2] Wilson 区间 / 秩相关")
ck(PA.wilson(0, 0) == (None, None), "n=0 不给区间")
lo, hi = PA.wilson(50, 100)
ck(close(lo, 40.38, 0.5) and close(hi, 59.62, 0.5), "50/100 的 95%% 区间约 40.4~59.6")
lo2, hi2 = PA.wilson(5, 10)
ck(lo2 is not None and (hi2 - lo2) > 40, "小样本区间很宽（>40 个点）")
ck(PA.spearman([1, 2, 3], [10, 20, 30]) == 1.0, "单调正相关 = 1.0")
ck(PA.spearman([1, 2, 3], [30, 20, 10]) == -1.0, "单调负相关 = -1.0")
ck(PA.spearman([1, 1, 1], [1, 2, 3]) is None, "无变异 -> None（不编数字）")
ck(PA.spearman([1, 2], [1, 2]) is None, "样本 <3 -> None")

# ---------------- 2. 建议留痕 ----------------

print("[3] advice_rows / record_advice")
items = [
    {"code": "600000", "name": "浦发", "action": "buy", "total": 71.5, "confidence": 0.8,
     "price": 10.2, "held": False, "action_text": "可考虑新建仓", "reasons": ["总分 71.5"],
     "gates": [],
     "components": {"policy": {"score": 60.0, "weight": 25, "status": "ok", "detail": "x"},
                    "evidence": {"score": None, "weight": 30, "status": "missing", "detail": "样本不足"}}},
    {"code": "00100", "name": "MiniMax", "action": "avoid", "total": 30.0, "confidence": 0.4,
     "price": 93.9, "held": True, "action_text": "不建议买", "reasons": ["总分低于观望线"],
     "gates": [{"block": True}], "components": {}},
    {"code": "000001", "action": "unknown", "total": 50.0},          # 非法 action -> 丢弃
    {"code": "", "action": "buy"},                                   # 空代码 -> 丢弃
]
rows = PA.advice_rows(items)
ck(len(rows) == 2, "非法 action / 空代码被丢弃")
ck(rows[0]["market"] == "a" and rows[1]["market"] == "hk", "市场按代码长度判定")
ck("evidence" in rows[0]["comps"] and rows[0]["comps"]["evidence"]["score"] is None,
   "missing 分项照样留痕（对照组不能丢）")
ck(rows[0]["why"].startswith("可考虑新建仓"), "why = action_text + reasons")

conn = FakeConn(lambda sql, args: [])
res = PA.record_advice(conn, "2026-12-28", items)
ck(res["n_written"] == 2 and res["n_buy"] == 1 and res["n_avoid"] == 1, "计数正确")
ck("ON CONFLICT (as_of, code) DO UPDATE" in sql_of(conn), "同一天同一票重跑是覆盖不是重复行")
ck(conn.commits == 1, "落库后提交")

# ---------------- 3. 事后评估 ----------------

print("[4] evaluate：未来数据不够不写")
DAYS = [("2026-12-%02d" % d, 10.0 + d * 0.1) for d in range(1, 13)]   # 12 个交易日


def router_short(sql, args):
    if "FROM sa_picker_advice" in sql:
        return [(1, "2026-12-01", "600000", "a", [])]
    if "FROM sa_market_kline" in sql:
        return DAYS[:4]                       # 只有 4 根，horizon 5/10/20 都不够
    return []


conn = FakeConn(router_short)
r = PA.evaluate(conn, bench_series=None, conf={"horizons": [5, 10, 20]})
ck(r["n_written"] == 0 and r["n_pending"] == 3, "未来交易日不够 -> 一行都不写，标 pending")
ck("INSERT INTO sa_picker_outcome" not in sql_of(conn), "确实没写结果表")

print("[5] evaluate：够数就写，净收益扣成本")
conn = FakeConn(lambda sql, args: router_short(sql, args) if "sa_picker_advice" in sql
                else (DAYS if "sa_market_kline" in sql else []))
r = PA.evaluate(conn, bench_series=None, conf={"horizons": [5, 10]})
ck(r["n_written"] == 2, "两个 horizon 各写一行")
ins = [a for s, a in conn.executed if "INSERT INTO sa_picker_outcome" in s]
ck(len(ins) == 2, "写入 2 条")
# T+5：入场 10.1（12-01），出场 10.6（12-06）-> 毛 +4.9505%，A 股成本 0.11%
gross5 = (10.6 / 10.1 - 1.0) * 100
ck(close(float(ins[0][10]), gross5, 0.01), "毛收益按收盘价算")
ck(close(float(ins[0][11]), 0.11), "成本 = A 股双边 11bps")
ck(close(float(ins[0][12]), gross5 - 0.11, 0.01), "净收益 = 毛 - 成本")
ck(ins[0][14] is None and ins[0][13] is None, "没有基准 -> alpha/bench 留 NULL，不填 0")
ck(ins[0][15] is True, "净收益为正 -> win=True")

print("[6] evaluate：有基准才算 alpha")
bench = {"2026-12-01": 100.0, "2026-12-06": 102.0}
conn = FakeConn(lambda sql, args: router_short(sql, args) if "sa_picker_advice" in sql
                else (DAYS if "sa_market_kline" in sql else []))
PA.evaluate(conn, bench_series=lambda mk: bench, conf={"horizons": [5]})
ins = [a for s, a in conn.executed if "INSERT INTO sa_picker_outcome" in s]
ck(close(float(ins[0][13]), 2.0), "基准涨跌 = +2%")
ck(close(float(ins[0][14]), (gross5 - 0.11) - 2.0, 0.02), "alpha = 净收益 - 基准")

# ---------------- 4. 统计 ----------------

print("[7] 胜率分组口径")
g = PA._group_stats([
    ("buy", 3.0, 1.0), ("buy", -2.0, -1.0), ("buy", 1.0, None),
    ("avoid", -5.0, -3.0), ("avoid", 4.0, 2.0),
    ("watch", 0.5, None),
], {"min_samples": 3})
ck(g["buy"]["n"] == 3 and g["buy"]["wins"] == 2 and close(g["buy"]["win_rate"], 66.67, 0.1),
   "buy：净收益>0 算赢")
ck(g["avoid"]["wins"] == 1 and close(g["avoid"]["win_rate"], 50.0),
   "avoid：净收益<0 才是「躲对了」（方向反向）")
ck(g["watch"]["wins"] is None and g["watch"]["win_rate"] is None,
   "watch 不判胜负，只报平均收益")
ck(g["buy"]["ci95"] is not None and g["buy"]["ci95"][0] < 66.67 < g["buy"]["ci95"][1],
   "胜率带 95% 区间")
ck(g["buy"]["n_alpha"] == 2, "alpha 样本量单独计（缺基准的不进 alpha 分母）")
ck(g["buy"]["sufficient"] is True and "样本不足" not in g["buy"]["note"], "够样本不标不足")
g2 = PA._group_stats([("buy", 1.0, None)], {"min_samples": 30})
ck(g2["buy"]["sufficient"] is False and "样本不足" in g2["buy"]["note"], "样本不足要写明")

print("[8] stats：分 horizon × 市场")
out_rows = [
    (5, "a", "buy", 2.0, 1.0), (5, "a", "buy", -1.0, -2.0),
    (5, "hk", "buy", -3.0, -4.0), (10, "a", "avoid", -2.0, -1.0),
]


def router_stats(sql, args):
    if "FROM sa_picker_outcome o JOIN sa_picker_advice" in sql:
        return out_rows
    if "count(*) FROM sa_picker_advice" in sql:
        return [(4,)]
    return []


conn = FakeConn(router_stats)
st = PA.stats(conn, {"min_samples": 2})
ck(st["n_outcomes"] == 4 and st["n_advice"] == 4, "总数正确")
ck(set(st["horizons"]) == {"5", "10"}, "按 horizon 分组")
ck(st["horizons"]["5"]["by_market"]["a"]["buy"]["n"] == 2, "分市场统计")
ck(st["horizons"]["5"]["by_market"]["hk"]["buy"]["win_rate"] == 0.0, "港股单独算")
ck("已扣双边成本" in st["cost_note"], "成本口径写进输出")

# ---------------- 5. 分项有效性报告 ----------------

print("[9] component_report")


def mk(policy, evidence, net):
    return ({"policy": {"score": policy, "weight": 25, "status": "ok"},
             "evidence": {"score": evidence, "weight": 30,
                          "status": "ok" if evidence is not None else "missing"}},
            net, net - 1.0)


rep_rows = [mk(80.0, 50.0, 6.0), mk(60.0, None, 2.0), mk(20.0, 10.0, -4.0), mk(90.0, 90.0, 9.0)]


def router_rep(sql, args):
    return [(r[0], r[1], r[2]) for r in rep_rows] if "JOIN sa_picker_outcome" in sql else []


conn = FakeConn(router_rep)
rep = PA.component_report(conn, {"min_samples": 3}, horizon=10)
pol = rep["components"]["policy"]
ck(pol["n_scored"] == 4, "policy 全部有分")
ck(pol["spearman_vs_net"] == 1.0, "policy 分数与收益完全正相关 -> 1.0")
ck(pol["buckets"]["高(>=66)"]["avg_net_pct"] is not None, "高档有均值")
ev = rep["components"]["evidence"]
ck(ev["n_scored"] == 3 and close(ev["missing_rate_pct"], 25.0), "evidence 缺失率 25%")
ck(ev["sufficient"] is True and "样本不足" not in ev["note"], "够样本")
ck("秩相关" in rep["how_to_read"], "报告要教人怎么读")

print("[10] 补算：长周期算过、短周期缺的必须补上")


def router_partial(sql, args):
    if "FROM sa_picker_advice" in sql:
        return [(1, "2026-12-01", "600000", "a", [20])]
    if "FROM sa_market_kline" in sql:
        return DAYS
    return []


conn = FakeConn(router_partial)
r = PA.evaluate(conn, bench_series=None, conf={"horizons": [5, 20]})
ck(r["n_written"] == 1, "只补缺的那个 horizon")
ins = [a for s, a in conn.executed if "INSERT INTO sa_picker_outcome" in s]
ck(len(ins) == 1 and ins[0][1] == 5, "补的是 T+5，不是重算 T+20")

print("[11b] 库里根本没有日K -> 报 no_price；只有 1 根 -> 报 pending（两者必须分开）")
conn = FakeConn(lambda sql, args: [(1, "2026-12-01", "600000", "a", [])]
                if "sa_picker_advice" in sql else [])
r = PA.evaluate(conn, bench_series=None, conf={"horizons": [5, 10]})
ck(r["n_skipped_no_price"] == 1 and r["n_pending"] == 0,
   "一根日K都没有 -> skipped_no_price（真缺数据）")

conn = FakeConn(lambda sql, args: [(1, "2026-12-01", "600000", "a", [])]
                if "sa_picker_advice" in sql else ([("2026-12-01", 10.0)] if "sa_market_kline" in sql else []))
r = PA.evaluate(conn, bench_series=None, conf={"horizons": [5, 10]})
ck(r["n_pending"] == 2 and r["n_skipped_no_price"] == 0,
   "只有建议日当天一根 -> pending（还没到 T+N，不是缺价）")

print("[11] 全部 horizon 都有 -> 直接跳过")
conn = FakeConn(lambda sql, args: [(1, "2026-12-01", "600000", "a", [5, 20])]
                if "sa_picker_advice" in sql else [])
r = PA.evaluate(conn, bench_series=None, conf={"horizons": [5, 20]})
ck(r["n_written"] == 0 and r["n_already_complete"] == 1, "已算完的不重复写")

print("")
print("picker_advice_test: %d 项全过" % _n[0])
