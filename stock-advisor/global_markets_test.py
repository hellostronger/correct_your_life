# -*- coding: utf-8 -*-
"""global_markets 离线测试：101 优先 / 本机降级 / 时间戳 / 休市 / KOSPI 信号。

不联网：腾讯现货、101 出口、东财本机降级全部 Fake。
"""
import json
from datetime import datetime, timedelta, timezone

import global_markets as G

PASS = FAIL = 0


def chk(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


def gi_row(code, price, pct, qt):
    return {"secid": "100." + code, "code": code, "name": code,
            "price": price, "pct": pct, "change": round(pct / 10, 2),
            "quote_time": qt}


Q_NIKKEI = gi_row("N225", 56436.65, -5.06, "2026-11-20T14:30:00+08:00")
Q_KOSPI = gi_row("KS11", 4708.54, -3.31, "2026-11-23T14:29:59+08:00")
TODAY_JST = datetime.now(timezone(timedelta(hours=9))).date().isoformat()


def fake_101(path, params, timeout):
    chk(path == "/global-index", "走 101 /global-index")
    chk(set(params["secids"].split(",")) == {"100.N225", "100.KS11"}, "secids 一次取全日韩")
    return {"quotes": {"100.N225": Q_NIKKEI, "100.KS11": Q_KOSPI}, "notes": []}


# ---------- A. 101 主路径 ----------
spot = G.fetch_spot(svc_get=fake_101)
idx = spot["indices"]
chk(idx["int_nikkei"]["name"] == "日经225", "日经沿用旧 key")

chk(idx["krKS11"]["price"] == 4708.54 and idx["krKS11"]["pct"] == -3.31,
    "KOSPI 经 101 取到")
chk(idx["int_nikkei"]["source"] == "101/em" and idx["krKS11"]["source"] == "101/em",
    "source 标出 101/em")
chk(idx["int_nikkei"]["quote_day"] == "2026-11-20", "日经报价日 UTC+9")
chk(idx["krKS11"]["quote_day"] == "2026-11-23", "KOSPI 报价日 UTC+9")
chk(idx["int_nikkei"]["stale"] is (idx["int_nikkei"]["quote_day"] != TODAY_JST),
    "stale 按东京日判定")
chk("KOSPI(韩国)" not in spot["unavailable"], "不再宣称 KOSPI 取不到")
chk("日韩历史日K" in spot["unavailable"], "如实标注无历史日K")

txt = G.render(spot, {})
chk("韩国KOSPI" in txt, "render 列出 KOSPI")
chk("报价 2026-11-20" in txt, "render 带报价时间")
early = G.render_early_session(spot)
chk(any("日韩早盘领先参考" in x for x in early), "早盘参考标题")
chk(any("休市/非当日" in x for x in early if "日经225" in x), "日经旧报价标休市")


# ---------- B. 101 失败 -> 本机 urllib 降级 ----------
class FakeResp:
    def __init__(self, raw):
        self._raw = raw

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


GI_ROWS = [{"f12": "N225", "f13": 100, "f14": "日经225", "f1": 2,
            "f2": 5643665, "f3": -506, "f4": -288, "f124": 1795156200},
           {"f12": "KS11", "f13": 100, "f14": "韩国KOSPI", "f1": 2,
            "f2": 470854, "f3": -331, "f4": -161, "f124": 1795415399}]


def fake_urlopen(req, timeout=None):
    chk("ulist.np" in req.full_url, "降级走东财 ulist.np")
    chk("f124" in req.full_url, "降级请求带 f124")
    return FakeResp(json.dumps({"data": {"total": 2, "diff": GI_ROWS}}).encode())


_orig_urlopen = G.urllib.request.urlopen
G.urllib.request.urlopen = fake_urlopen
try:
    spot2 = G.fetch_spot(svc_get=lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("101 down")))
    chk(spot2["indices"]["int_nikkei"]["source"] == "local/em", "降级标 local/em")
    chk(spot2["indices"]["krKS11"]["price"] == 4708.54, "降级 KOSPI 缩放正确")
    chk(spot2["indices"]["int_nikkei"]["quote_time"] == "2026-11-20T14:30:00+08:00",
        "降级仍带 f124 时间")
    chk(spot2["global_index"]["attempts"][0].startswith("101 FAIL"),
        "attempts 记录 101 失败")
finally:
    G.urllib.request.urlopen = _orig_urlopen


# ---------- C. 两路都失败：如实标缺，不用旧值冒充 ----------
def no_network(*a, **k):
    raise RuntimeError("no network")


G.urllib.request.urlopen = no_network
try:
    spot3 = G.fetch_spot(svc_get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    chk("int_nikkei" not in spot3["indices"], "两路失败不写日经")
    chk("krKS11" not in spot3["indices"], "两路失败不写 KOSPI")
    chk(any("未取得" in e for e in spot3["errors"]), "错误如实说明")
finally:
    G.urllib.request.urlopen = _orig_urlopen


# ---------- D. 信号：KOSPI 新增，休市不触发 ----------
base_hk = {"s_hkHSI": {"pct": -3.0}, "usIXIC": {"pct": 1.0}}
sig = G.find_drain_signals({"indices": {**base_hk, "krKS11": {
    "pct": 2.0, "stale": False}, "int_nikkei": {"pct": 1.0, "stale": True}}})
chk(any(s["type"] == "hk_vs_kr" for s in sig), "港股跑输 KOSPI 触发信号")
chk(not any(s["type"] == "hk_vs_jp" for s in sig), "日经休市不触发跨市场信号")
sig2 = G.find_drain_signals({"indices": {**base_hk, "krKS11": {
    "pct": 2.0, "stale": True}}})
chk(not any(s["type"] == "hk_vs_kr" for s in sig2), "KOSPI 休市不触发信号")


print("global_markets tests: %d 通过 / %d 失败" % (PASS, FAIL))
raise SystemExit(1 if FAIL else 0)
