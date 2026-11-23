# -*- coding: utf-8 -*-
"""盘前简报注入日韩早盘参考的离线测试（不联网、不查库、不调 LLM）。"""
import daily_reports as D

PASS = FAIL = 0


def chk(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


_orig_rows = D._watchlist_rows
D._watchlist_rows = lambda deps: [{
    "code": "000001", "name": "测试股", "price": 10.0,
    "change_pct": 1.2, "vol": "", "industry": "", "error": None,
}]


def make_deps(early=None, broken=False):
    def fn():
        if broken:
            raise RuntimeError("upstream down")
        return ["【日韩早盘领先参考（UTC+9：北京 8:00 开盘，领先 A 股 1.5 小时）】",
                "- 日经225：56,436.65 -5.06%（报价 2026-11-20T14:30:00+08:00；"
                "⚠ 休市/非当日报价，勿与今日港股直接比）"]

    d = {
        "get_conn": lambda: None,
        "quote_fn": lambda codes: {},
        "volume_fn": lambda codes: {},
        "board_fn": lambda codes: {},
        "holdings_fn": lambda: [],
        "market_note_fn": lambda: "测试概况",
        "news_fn": lambda code, limit: [],
        "events_fn": lambda codes: [],
        "sector_fn": lambda codes: [],
        "calendar_fn": lambda: [],
        "paper_fn": lambda: None,
    }
    if early is not None or broken:
        d["global_early_fn"] = fn
    return d


ctx = D._build_context(make_deps(early=True), "premarket")
chk("日韩早盘领先参考" in ctx, "盘前上下文含日韩领先段")
chk("休市/非当日" in ctx, "休市标记进入上下文")
chk(ctx.index("【市场概况】") < ctx.index("【日韩早盘领先参考"),
    "日韩段紧跟市场概况，位于自选股之前")
chk(ctx.index("【日韩早盘领先参考") < ctx.index("【自选股行情】"),
    "顺序正确")

called = []
deps_post = make_deps()
deps_post["global_early_fn"] = lambda: called.append(1) or ["不应出现"]
ctx_post = D._build_context(deps_post, "postmarket")
chk(not called and "不应出现" not in ctx_post, "盘后不注入日韩段")

ctx_broken = D._build_context(make_deps(broken=True), "premarket")
chk("【自选股行情】" in ctx_broken, "注入函数抛异常时报告仍能生成")
chk("【日韩早盘领先参考】" not in ctx_broken, "失败时不写半截内容")

D._watchlist_rows = _orig_rows
print("daily_reports_global tests: %d 通过 / %d 失败" % (PASS, FAIL))
raise SystemExit(1 if FAIL else 0)
