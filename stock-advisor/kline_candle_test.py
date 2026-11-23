"""分钟K线蜡烛图 kline_candle.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：f51 带时分解析（秒剥掉/坏行/日期不符丢弃/排序）、落库 roundtrip（FakeConn）、
缓存命中不请求、当天/refresh 重拉覆盖、窗口外报错、klt/代码校验，以及
app.py / index.html 源码级接线断言（101-only：app.py 不允许出现 push2his 直连）。
跑法：cd stock-advisor && python kline_candle_test.py
"""
import sys
from pathlib import Path

import kline_candle as kc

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


LINES = [
    "2026-11-20 09:35,1450.89,1452.90,1459.00,1449.60,1346.0,195708378.0",
    "2026-11-20 09:40,1452.9,1447.72,1453.0,1443.02,900.5,447404767.0",
    "2026-11-20 09:45,1447.72,1451,1452,1446,500.0,100000.0",
]
DATE = "2026-11-20"


# ---------------- parse_bars ----------------

def test_parse_bars():
    bars = kc.parse_bars(LINES, DATE)
    ck(len(bars) == 3 and bars[0]["t"] == "09:35", "f51 带时分解析（t=HH:MM）")
    ck(bars[1] == {"t": "09:40", "o": 1452.9, "h": 1453.0, "l": 1443.02,
                   "c": 1447.72, "v": 900.5, "amt": 447404767.0}, "OHLCV 字段")
    ck(kc.parse_bars([b + ",999999" for b in
                      ["2026-11-20 09:35:00,1,2,3,0.5,1,1"]], DATE)[0]["t"] == "09:35",
       "带秒的 f51 兼容（剥秒）")
    ck(kc.parse_bars(["2026-11-19 15:00,1,2,3,4,5,6"], DATE) == [],
       "日期不符的行丢弃（窗口漂移双保险）")
    ck(kc.parse_bars(["bad", "2026-11-20 09:35,x,2,3,4,5,6", "2026-11-20 09:36,0,0,0,0,0,0"],
                     DATE) == [], "坏行/非正价跳过")
    ck(kc.parse_bars(list(reversed(LINES)), DATE)[0]["t"] == "09:35", "升序排序")


# ---------------- FakeConn（tuple 行 + description 风格路由） ----------------

class FakeCur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        s = " ".join(str(sql).split())
        self.conn.executed.append((s, params))
        self._rows = []
        for sub, fn in self.conn.routes:
            if sub in s:
                r = fn(params)
                self._rows = r if isinstance(r, list) else [r]
                break

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self, routes=()):
        self.routes = list(routes)
        self.executed = []
        self.commits = 0

    def cursor(self):
        return FakeCur(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass


def _db_route(bars):
    """load_db_bars 的 SELECT 路由：返回库里的 (bar_time, o,h,l,c,v,amt, source)。"""
    return [("bar_time::date = %s::date ORDER BY bar_time",
             lambda p: [(f"{p[2]} {b['t']}:00", b["o"], b["h"], b["l"], b["c"],
                         b["v"], b["amt"], "sina") for b in bars])]


DB_BARS = [{"t": "09:35", "o": 1450.89, "h": 1459.0, "l": 1449.6,
            "c": 1452.9, "v": 1346.0, "amt": 195708378.0}]


# ---------------- build_candle 场景 ----------------

def deps(calls=None, lines=None, source="sina"):
    calls = calls if calls is not None else []
    return {
        "fetch": lambda code, klt, date, src: (
            calls.append((code, klt, date, src)),
            {"lines": lines if lines is not None else LINES, "source": source})[1],
        "names": lambda codes: {"600519": "贵州茅台"},
    }


def test_cache_hit_no_fetch():
    calls = []
    conn = FakeConn(_db_route(DB_BARS))
    out = kc.build_candle(deps(calls), "600519", 5, DATE, today="2026-11-23", conn=conn)
    ck(out["ok"] and out["from_cache"] is True, "历史日期库命中 -> 直读")
    ck(out["source"] == "db" and out["bars"][0]["t"] == "09:35", "库行转 bars")
    ck(calls == [], "命中后完全不请求 101")
    ck(out["name"] == "贵州茅台", "名称补齐")


def test_cache_miss_fetch_and_save():
    calls = []
    conn = FakeConn()          # 库里没有
    out = kc.build_candle(deps(calls), "600519", 5, DATE, today="2026-11-23", conn=conn)
    ck(out["ok"] and out["from_cache"] is False and out["source"] == "sina", "未命中 -> 拉+落库")
    ck(calls == [("600519", 5, DATE, "remote")], "按 (code,klt,date,src) 请求，默认 remote")
    ins = [(s, p) for s, p in conn.executed if "INSERT INTO sa_kline_minute" in s]
    ck(len(ins) == 3, "3 根 bar 全部落库")
    ck("ON CONFLICT (code, klt, bar_time)" in ins[0][0], "upsert 幂等")
    ck(ins[0][1][2] == "2026-11-20 09:35:00", "bar_time = 日期+HH:MM")
    ck(ins[0][1][9] == "sina", "落库 source=sina")


def test_local_mode():
    calls = []
    conn = FakeConn()          # 库里没有
    out = kc.build_candle(deps(calls, source="em"), "600519", 5, DATE,
                          today="2026-11-23", conn=conn, src="local")
    ck(out["ok"] and out["source"] == "em" and out["src_mode"] == "local",
       "local 模式走东财（source=em 透传）")
    ck(calls == [("600519", 5, DATE, "local")], "src=local 显式传给 fetch")
    ins = [(s, p) for s, p in conn.executed if "INSERT INTO sa_kline_minute" in s]
    ck(ins[0][1][9] == "em", "落库 source=em（与 sina 同表区分）")
    bad = kc.build_candle(deps(), "600519", 5, DATE, src="xyz")
    ck("src" in bad["error"], "非法 src 拒绝")


def test_today_always_refetch():
    calls = []
    conn = FakeConn(_db_route(DB_BARS))
    today_lines = [
        "2026-11-23 09:35,1450.89,1452.90,1459.00,1449.60,1346.0,195708378.0",
        "2026-11-23 09:40,1452.9,1447.72,1453.0,1443.02,900.5,447404767.0",
        "2026-11-23 09:45,1447.72,1451,1452,1446,500.0,100000.0",
    ]
    out = kc.build_candle(deps(calls, lines=today_lines), "600519", 5, "2026-11-23",
                          today="2026-11-23", conn=conn)
    ck(calls == [("600519", 5, "2026-11-23", "remote")], "当天日期即使库里有也重拉（盘中在变）")
    ck(out["from_cache"] is False, "当天不算缓存")
    upd = [(s, p) for s, p in conn.executed if "INSERT INTO sa_kline_minute" in s]
    ck(len(upd) == 3, "当天重拉结果覆盖落库")


def test_refresh_forces_refetch():
    calls = []
    conn = FakeConn(_db_route(DB_BARS))
    kc.build_candle(deps(calls), "600519", 5, DATE, today="2026-11-23",
                    refresh=True, conn=conn)
    ck(calls != [], "refresh=1 历史日期也强制重拉")


def test_out_of_window():
    conn = FakeConn()
    out = kc.build_candle(deps(), "600519", 5, "2026-08-01", today="2026-11-23", conn=conn)
    ck(not out["ok"] and "窗口" in out["error"], "窗口外明确报错（不编造）")


def test_bad_inputs():
    ck("klt" in kc.build_candle(deps(), "600519", 1, DATE)["error"], "1 分钟档拒绝")
    ck("klt" in kc.build_candle(deps(), "600519", 7, DATE)["error"], "非法周期拒绝")
    ck("代码" in kc.build_candle(deps(), "abc", 5, DATE)["error"], "代码格式拒绝")
    ck("date" in kc.build_candle(deps(), "600519", 5, "2026-13-01")["error"],
       "日历非法日期拒绝")
    ck("取数失败" in kc.build_candle(
        {"fetch": lambda *a: (_ for _ in ()).throw(RuntimeError("boom")),
         "names": lambda cs: {}}, "600519", 5, DATE)["error"], "数据源异常透出")


def test_no_conn_still_works():
    out = kc.build_candle(deps(), "600519", 5, DATE, today="2026-11-23", conn=None)
    ck(out["ok"] and len(out["bars"]) == 3, "conn=None（不落库）纯计算可用")


# ---------------- 源码级接线 ----------------

def test_wiring():
    app = Path("app.py").read_text(encoding="utf-8-sig")
    html = Path("static/index.html").read_text(encoding="utf-8")
    mod = Path("kline_candle.py").read_text(encoding="utf-8")

    ck("import kline_candle" in app, "app 导入 kline_candle")
    ck("ddl += kline_candle.DDL" in app, "init_db 拼接 DDL")
    ck('@app.get("/api/kline-candle")' in app, "端点注册")
    ck('"source": "sina"' in app and '_svc_get("/kline"' in app,
       "remote 默认走 101 服务（source=sina）")
    ck('_EM_PUSH_HOSTS = (' in app and "63.push2his.eastmoney.com" in app,
       "local 分支多镜像轮换（反爬按镜像随机 RST）")
    ck("_EM_HOST_OK" in app and "trust_env = False" in app,
       "成功宿主记忆 + 直连不碰系统代理")
    ck('src != "local"' in app and "101 出口东财被封锁" in app,
       "港股门条件化：remote 下报错并提示切本地")
    ck('src: str = "remote"' in app, "端点 src 参数默认 remote")
    ck("CREATE TABLE IF NOT EXISTS sa_kline_minute" in mod, "DDL 分钟表")
    ck("PRIMARY KEY (code, klt, bar_time)" in mod, "主键 (code,klt,bar_time)")
    ck('SRC_MODES = ("remote", "local")' in mod, "模块双模式白名单")

    ck('id="kc-card"' in html and 'id="kc-cv"' in html, "蜡烛图卡片与 canvas")
    ck('id="kc-code"' in html and 'watchlist-datalist' in html, "代码输入带 datalist")
    ck('id="kc-klt"' in html and '<option value="15">' in html, "周期下拉")
    ck('id="kc-src"' in html and '<option value="local">本地 · 直连东财</option>' in html,
       "数据源开关（默认远程）")
    ck("localStorage.getItem('kc-src')" in html and "kcSaveSrc" in html,
       "开关选择 localStorage 持久化")
    ck("'&src=' + src" in html, "请求显式带 src")
    ck("loadKlineCandle()" in html and "/api/kline-candle?code=" in html, "请求接线")
    ck("drawKlineCandles" in html and "fillRect" in html, "蜡烛渲染器")
    ck("已落库直读" in html and "东财直连 · 已落库" in html, "来源标记透出")
    mline = next((l for l in html.splitlines() if l.strip().startswith("market:")), "")
    ck("loadKlineCandle" not in mline, "market loader 不自动拉分钟K")


def main():
    test_parse_bars()
    test_cache_hit_no_fetch()
    test_cache_miss_fetch_and_save()
    test_local_mode()
    test_today_always_refetch()
    test_refresh_forces_refetch()
    test_out_of_window()
    test_bad_inputs()
    test_no_conn_still_works()
    test_wiring()
    print()
    if FAILS:
        print(f"kline_candle_test: {N - len(FAILS)}/{N}，失败 {len(FAILS)} 项：")
        for f in FAILS:
            print("  -", f)
        sys.exit(1)
    print(f"kline_candle_test: {N}/{N} 全过")


if __name__ == "__main__":
    main()
