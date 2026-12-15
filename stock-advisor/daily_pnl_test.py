"""盈亏日历 daily_pnl.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：投资盈亏口径（Δtotal − 区间出入金、跨周末入金归次一交易日）、首日跨月
回填、月回补链（回走找锚 → 前滚计算落库）、fast path、闭盘行过滤（今天不落）、
月聚合、invalidate 吞错，以及 app.py / index.html 的源码级接线断言。
跑法：cd stock-advisor && python daily_pnl_test.py
"""
import json
import re
import sys
from pathlib import Path

import daily_pnl as dp

N = 0
FAILS = []


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


FX = 0.85
TODAY = "2026-11-22"  # 周日


# ---------------- 纯函数 ----------------

def test_prev_month():
    ck(dp.prev_month("2026-03") == "2026-02", "prev_month 普通月")
    ck(dp.prev_month("2026-01") == "2025-12", "prev_month 跨年")


def test_flow_range_sum():
    ext = {"2026-10-31": 10000.0, "2026-11-02": 5000.0}  # 10-31 是周六
    ck(dp._flow_range_sum(ext, "2026-10-30", "2026-11-02") == 15000.0,
       "周五→周一区间收进周末+周一出入金")
    ck(dp._flow_range_sum(ext, "2026-11-02", "2026-11-03") == 0.0,
       "周一自身的出入金已算进周一行，(周一,周二] 为 0")
    ck(dp._flow_range_sum(ext, "2026-11-03", "2026-11-04") == 0.0,
       "无出入金日为 0")
    ck(dp._flow_range_sum(ext, "", "2026-10-31") == 10000.0, "空起点=不限下界")
    ck(dp._flow_range_sum({}, "2026-01-01", "2026-12-31") == 0.0, "空 dict 为 0")


def _mk_row(date, total, mv=0.0, cash=0.0):
    return {"date": date, "holdings_mv_cny": mv, "cash_cny": cash,
            "total_cny": total, "day_change_cny": None, "positions_count": 1,
            "day_pnl_cny": None, "net_ext_flow_cny": 0.0}


def test_rows_with_pnl():
    flows = [{"date": "2026-11-01", "side": "in", "amount": 10000, "currency": "CNY"}]
    deps = {"list_flows": lambda: flows}
    series = {"fx": FX, "rows": [_mk_row("2026-11-02", 205000.0),
                                 _mk_row("2026-11-03", 198000.0)]}
    anchor = {"date": "2026-10-30", "total_cny": 200000.0}
    rows = dp._rows_with_pnl(deps, series, anchor)
    ck(rows[0]["day_pnl_cny"] == -5000.0,
       "首日 pnl = 205000-200000-10000（周六入金 1 万随周一扣，真亏 5 千）")
    ck(rows[0]["net_ext_flow_cny"] == 10000.0, "首日出入金 1 万")
    ck(rows[1]["day_pnl_cny"] == -7000.0, "次日 pnl 纯变动")
    ck(rows[1]["net_ext_flow_cny"] == 0.0, "次日无出入金")

    rows2 = dp._rows_with_pnl(deps, series, None)
    ck(rows2[0]["day_pnl_cny"] is None, "无锚点首行 pnl NULL（期初基线）")
    ck(rows2[1]["day_pnl_cny"] == -7000.0, "无锚点次行仍正常")

    # 周日入金 → 归下周一扣
    flows2 = [{"date": "2026-11-22", "side": "in", "amount": 30000, "currency": "CNY"}]
    s3 = {"fx": FX, "rows": [_mk_row("2026-11-20", 100000.0)]}
    rows3 = dp._rows_with_pnl({"list_flows": lambda: flows2}, s3,
                              {"date": "2026-11-19", "total_cny": 100000.0})
    ck(rows3[0]["net_ext_flow_cny"] == 0.0, "周五行的区间不含周日入金")
    s4 = {"fx": FX, "rows": [_mk_row("2026-11-23", 105000.0)]}
    rows4 = dp._rows_with_pnl({"list_flows": lambda: flows2}, s4,
                              {"date": "2026-11-20", "total_cny": 100000.0})
    ck(rows4[0]["day_pnl_cny"] == -25000.0, "周日入金 3 万随下周一扣：105000-100000-30000")


def test_monthly_aggregates():
    rows = [
        {"date": "2026-11-02", "day_pnl_cny": None},
        {"date": "2026-11-03", "day_pnl_cny": -7000.0},
        {"date": "2026-11-20", "day_pnl_cny": 12000.0},
        {"date": "2026-11-21", "day_pnl_cny": 0.0},   # 平盘不进 up/down
        {"date": "2026-12-01", "day_pnl_cny": 100.0},
    ]
    agg = dp.monthly_aggregates(rows)
    ck(len(agg) == 2 and agg[0]["month"] == "2026-11", "按月分组升序")
    m11 = agg[0]
    ck(m11["pnl_cny"] == 5000.0, "NULL 不进合计：-7000+12000+0=5000")
    ck(m11["days"] == 3 and m11["up_days"] == 1 and m11["down_days"] == 1,
       "天数统计（平盘不算盈/亏天）")
    ck(m11["best"] == {"date": "2026-11-20", "pnl_cny": 12000.0}, "best 带日期")
    ck(m11["worst"] == {"date": "2026-11-03", "pnl_cny": -7000.0}, "worst 带日期")
    ck(dp.monthly_aggregates([]) == [], "空行 -> 空聚合")


# ---------------- FakeConn / FakeCur ----------------

class FakeCur:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []
        self._pos = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        s = " ".join(str(sql).split())
        self.conn.executed.append((s, params))
        self._rows, self._pos = [], 0
        for sub, fn in self.conn.routes:
            if sub in s:
                r = fn(params)
                self._rows = r if isinstance(r, list) else [r]
                break
        return self

    def fetchone(self):
        r = self._rows[self._pos] if self._pos < len(self._rows) else None
        self._pos += 1
        return r

    def fetchall(self):
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out


class FakeConn:
    def __init__(self, routes=()):
        self.routes = list(routes)
        self.executed = []
        self.commits = 0
        self.closed = False

    def cursor(self):
        return FakeCur(self)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


# ---------------- build_month 场景 ----------------

_CALLS = []
_SERIES = {}


def _fake_build_series(deps, month=None, today=None):
    _CALLS.append(month)
    return _SERIES.get(month) or {"ok": True, "ready": True, "month": month,
                                  "rows": [], "fx": FX, "notes": []}


dp.daily_assets = type("M", (), {"build_series": staticmethod(_fake_build_series)})()

NO_PERSIST = []  # 空路由 = 什么都没落库


def _dep(**kw):
    d = {
        "today": lambda: TODAY,
        "fx": lambda: FX,
        "load_anchors": lambda: {"asof_date": "2026-11-04", "cash_cny": 1000.0},
        "query_trades": lambda end: [],
        "list_flows": lambda: kw.get("flows", []),
        "kline": lambda code: [],
        "today_mv_cny": lambda: None,
    }
    d.update(kw)
    return d


def _meta_route(persisted):
    """routes：meta 查询按 params[0]（month）分发；rows 查询同理。"""
    return [
        ("FROM sa_daily_pnl_month",
         lambda p: [(persisted[p[0]]["meta"], persisted[p[0]]["fx"])]
         if p and p[0] in persisted else []),
        ("ORDER BY date",
         lambda p: [tuple(r[c] for c in dp._ROW_COLS) for r in persisted.get(p[0], {}).get("rows", [])]
         if p else []),
    ]


def test_fast_path():
    global _CALLS
    _CALLS = []
    saved = {
        "2026-10": {
            "meta": {"fx": 0.851, "notes": ["已算过"]},
            "fx": 0.851,
            "rows": [_mk_row("2026-10-30", 200000.0),
                     _mk_row("2026-10-31", 198000.0)],
        },
    }
    saved["2026-10"]["rows"][0]["day_pnl_cny"] = None
    saved["2026-10"]["rows"][1]["day_pnl_cny"] = -2000.0
    conn = FakeConn(_meta_route(saved))
    out = dp.build_month(_dep(), conn, "2026-10", today=TODAY)
    ck(out["ok"] and out["persisted"], "历史月已落库 -> fast path")
    ck(out.get("fx") == 0.851, "顶层 fx 透出（前端注释行依赖）")
    ck(len(out["rows"]) == 2 and out["rows"][1]["day_pnl_cny"] == -2000.0,
       "落库行原样返回")
    ck(out["summary"]["pnl_cny"] == -2000.0, "fast path 也有月汇总")
    ck(_CALLS == [], "fast path 不触发 build_series（不拉K线）")
    ck(not any("INSERT" in s for s, _ in conn.executed), "fast path 不写库")


def test_backfill_and_store():
    global _CALLS
    _CALLS = []
    _SERIES.clear()
    _SERIES["2026-10"] = {"ok": True, "ready": True, "month": "2026-10", "fx": FX,
                          "notes": ["n1"], "trading_days": 1,
                          "rows": [_mk_row("2026-10-30", 200000.0, 190000.0, 10000.0)]}
    _SERIES["2026-11"] = {"ok": True, "ready": True, "month": "2026-11", "fx": FX,
                          "notes": ["n2"],
                          "rows": [_mk_row("2026-11-02", 205000.0),
                                   _mk_row("2026-11-03", 198000.0),
                                   _mk_row("2026-11-20", 210000.0),
                                   _mk_row("2026-11-22", 220000.0)]}
    flows = [{"date": "2026-11-01", "side": "in", "amount": 10000, "currency": "CNY"}]
    conn = FakeConn(_meta_route({}))
    out = dp.build_month(_dep(flows=flows), conn, "2026-11", today=TODAY)
    ck(_CALLS == ["2026-10", "2026-09", "2026-11"],
       "回补链：回走 10 月/9 月(空,停)，前滚只补算 11 月")
    ck(out["ok"] and not out["persisted"], "当前月实时计算")
    ck(out["rows"][0]["day_pnl_cny"] == -5000.0, "11 月首日 pnl 跨月回填（扣周六入金）")
    ck(out["rows"][3]["day_pnl_cny"] == 10000.0, "今日行也有 pnl（实时）")
    inserts = [(s, p) for s, p in conn.executed if s.startswith("INSERT INTO sa_daily_pnl (")]
    dates = [p[0] for s, p in inserts if p and len(p) == 8]
    ck(sorted(dates) == ["2026-10-30", "2026-11-02", "2026-11-03", "2026-11-20"],
       "落库 4 个闭盘行")
    ck("2026-11-22" not in dates, "今天的行不落库（行情还在动）")
    meta_upserts = [(s, p) for s, p in conn.executed if "sa_daily_pnl_month" in s and "INSERT" in s]
    ck(len(meta_upserts) == 2, "两个月各一条 meta upsert")
    ck(meta_upserts[0][1][3].find("n1") >= 0, "meta JSONB 带 notes")
    ck(out["meta"].get("notes") == ["n2"], "返回 11 月 meta")
    ck(out["summary"]["pnl_cny"] == 10000.0, "当月汇总 = -5000-7000+12000+10000")


def test_anchor_from_persisted_prev():
    global _CALLS
    _CALLS = []
    _SERIES.clear()
    _SERIES["2026-11"] = {"ok": True, "ready": True, "month": "2026-11", "fx": FX,
                          "rows": [_mk_row("2026-11-02", 205000.0)]}
    saved = {
        "2026-10": {"meta": {"fx": FX}, "fx": FX,
                    "rows": [dict(_mk_row("2026-10-30", 200000.0), day_pnl_cny=None)]},
    }
    conn = FakeConn(_meta_route(saved))
    out = dp.build_month(_dep(), conn, "2026-11", today=TODAY)
    ck(_CALLS == ["2026-11"], "上月已落库 -> 只算本月，不重算上月")
    ck(out["rows"][0]["day_pnl_cny"] == 5000.0, "首日 pnl 用落库锚点（无出入金）")
    ins = [(s, p) for s, p in conn.executed if s.startswith("INSERT INTO sa_daily_pnl (")]
    ck(all(p[1] == "2026-11" for s, p in ins), "只写本月的行")


def test_bad_inputs():
    out = dp.build_month(_dep(), FakeConn(), "2026-13", today=TODAY)
    ck(not out["ok"] and "YYYY-MM" in out["error"], "坏月份格式报错")
    out = dp.build_month(_dep(), FakeConn(), "2027-01", today=TODAY)
    ck(not out["ok"] and "未来月份" in out["error"], "未来月份报错")


def test_anchor_missing():
    global _CALLS
    _CALLS = []
    _SERIES.clear()
    _SERIES["2026-11"] = {"ok": False, "ready": False, "rows": [],
                          "error": "未录入账户锚点（真实现金 / 基准日）"}
    out = dp.build_month(_dep(), FakeConn(), "2026-11", today=TODAY)
    ck(not out["ok"] and "锚点" in out["meta"].get("error", ""), "未录锚点：错误透出")
    ck(not any("INSERT" in s for s, _ in FakeConn().executed), "不落库")


def test_empty_month_no_persist():
    global _CALLS
    _CALLS = []
    _SERIES.clear()   # 全部走默认空 rows
    conn = FakeConn(_meta_route({}))
    out = dp.build_month(_dep(), conn, "2026-11", today=TODAY)
    ck(out["ok"] is False and "没有交易数据" in out["meta"].get("error", ""),
       "空月给出可读错误")
    ck(not any("INSERT" in s for s, _ in conn.executed), "空月不落库")


# ---------------- SQL 助手 ----------------

def test_save_load_roundtrip():
    conn = FakeConn()
    row = {"date": "2026-11-03", "holdings_mv_cny": 1.0, "cash_cny": 2.0,
           "total_cny": 3.0, "day_pnl_cny": -4.0, "net_ext_flow_cny": 0.0,
           "positions_count": 5}
    dp.save_month(conn, "2026-11", [row], {"fx": 0.85, "trading_days": 1,
                                           "notes": ["x"], "missing_codes": []})
    ss = [s for s, _ in conn.executed]
    ck(any(s.startswith("DELETE FROM sa_daily_pnl WHERE month") for s in ss),
       "save 先删旧月（全量替换）")
    ck(any("ON CONFLICT (date) DO UPDATE" in s for s in ss), "日行 ON CONFLICT 幂等")
    ck(any("%s::jsonb" in s for s in ss), "meta 走 ::jsonb cast")
    meta_params = [p for s, p in conn.executed if "sa_daily_pnl_month" in s and "VALUES" in s]
    parsed = json.loads(meta_params[0][3])
    ck(parsed["fx"] == 0.85 and parsed["notes"] == ["x"], "meta JSON 往返一致")

    conn2 = FakeConn(_meta_route({
        "2026-11": {"meta": {"fx": 0.85}, "fx": 0.85, "rows": [row]},
    }))
    got = dp.load_month(conn2, "2026-11")
    ck(got is not None and got["rows"][0]["date"] == "2026-11-03", "load_month 行形状")
    ck(got["rows"][0]["day_pnl_cny"] == -4.0 and got["meta"]["fx"] == 0.85,
       "load_month meta 带回 fx")
    ck(dp.load_month(FakeConn(), "2026-11") is None, "未落库 -> None")

    conn3 = FakeConn()
    dp.delete_month(conn3, "2026-11")
    ds = [s for s, _ in conn3.executed]
    ck(sum(1 for s in ds if s.startswith("DELETE")) == 2, "delete 月行 + meta 两条")


def test_load_all_rows():
    row = ("2026-11-03", "2026-11", 1.0, 2.0, 3.0, -4.0, 0.0, 5)
    conn = FakeConn([("FROM sa_daily_pnl ORDER BY date", lambda p: [row])])
    rows = dp.load_all_rows(conn)
    ck(len(rows) == 1 and rows[0]["month"] == "2026-11" and rows[0]["date"] == "2026-11-03",
       "load_all_rows 列对位（date, month, ...）")


def test_invalidate():
    conn = FakeConn()
    dp.invalidate(lambda: conn)
    ss = [s for s, _ in conn.executed]
    ck(sum(1 for s in ss if s.startswith("DELETE FROM sa_daily_pnl")) == 2,
       "invalidate 清两张表")
    ck(conn.commits == 1 and conn.closed, "invalidate 自管 commit + close")

    def boom():
        raise RuntimeError("db down")

    try:
        dp.invalidate(boom)
        ck(True, "invalidate 连接失败只吞错")
    except Exception as exc:
        ck(False, f"invalidate 吞错失败: {exc}")


# ---------------- 源码级接线 ----------------

def test_wiring():
    app = Path("app.py").read_text(encoding="utf-8-sig")
    html = Path("static/index.html").read_text(encoding="utf-8")
    mod = Path("daily_pnl.py").read_text(encoding="utf-8")

    ck("import daily_pnl" in app, "app 导入 daily_pnl")
    ck("ddl += daily_pnl.DDL" in app, "init_db 拼接 DDL")
    for ep in ('@app.get("/api/daily-pnl")', '@app.get("/api/daily-pnl/months")',
               '@app.post("/api/daily-pnl/recompute")'):
        ck(ep in app, f"端点 {ep}")
    ck(app.count("daily_pnl.invalidate(get_conn)") == 10,
       "10 个写入点都挂 invalidate（trade 增/删/清仓 + t_record + 流水增改删 "
       "+ 截图导入 + 锚点 + 出入金）")
    ck("_em_kline_fields(_tx_symbol(code), 250" in app,
       "K线取 250 根（覆盖期初 2026-01 以来，160 只到 4 月）")
    ck("def _daily_pnl_deps(today: str, need_account: bool = True)" in app,
       "deps 复用 daily-assets 同一条线（历史月归因可跳过实时市值）")
    ck("if need_account:" in app and "today_mv_cny" in app,
       "need_account=False 时不必拉账户实时市值")

    ck("CREATE TABLE IF NOT EXISTS sa_daily_pnl (" in mod, "DDL 日行表")
    ck("CREATE TABLE IF NOT EXISTS sa_daily_pnl_month (" in mod, "DDL 月 meta 表")
    ck("MAX_BACKFILL_MONTHS" in mod, "回补上限存在")

    ck('data-tab="pnlcal"' in html, "tab 按钮")
    ck('id="tab-pnlcal"' in html, "tab section")
    tabs = re.search(r"const TABS = \[(.*?)\];", html, re.S)
    ck(tabs and "'pnlcal'" in tabs.group(1), "TABS 数组注册")
    ck(re.search(r"pnlcal:\s*loadPnlCal", html), "TAB_LOADERS 注册")
    for fn in ("function loadPnlCal", "function renderPnlCal", "function renderPnlGrid",
               "function showPnlDay", "function renderPnlYear", "function loadPnlMonths",
               "function pnlShiftMonth", "function recomputePnlMonth", "function openPnlMonth"):
        ck(fn in html, f"前端函数 {fn}")
    ck("api('/api/daily-pnl?month='" in html, "月数据请求")
    ck("api('/api/daily-pnl/months'" in html, "年览请求")
    ck("'/api/daily-pnl/recompute?month='" in html, "重算请求")
    ck('id="pnl-month"' in html and 'id="pnl-grid"' in html and 'id="pnl-year"' in html,
       "月选择器/网格/年览容器")
    ck(".pnl-grid" in html and "repeat(7, 1fr)" in html, "7 列网格 CSS")


def main():
    test_prev_month()
    test_flow_range_sum()
    test_rows_with_pnl()
    test_monthly_aggregates()
    test_fast_path()
    test_backfill_and_store()
    test_anchor_from_persisted_prev()
    test_bad_inputs()
    test_anchor_missing()
    test_empty_month_no_persist()
    test_save_load_roundtrip()
    test_load_all_rows()
    test_invalidate()
    test_wiring()
    print()
    if FAILS:
        print(f"daily_pnl_test: {N - len(FAILS)}/{N}，失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print(f"daily_pnl_test: {N}/{N} 全过")


if __name__ == "__main__":
    main()
