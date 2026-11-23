# -*- coding: utf-8 -*-
"""离线断言：全球指数代理 /global-index（不联网，HTTP 全 Fake）。

坑位对照（market.py 头部三条必须逐条锁住）：
  1. f13 不总是 100（A 股指数回 1）→ 只能用 f12 代码匹配
  2. total 不是成功标志 → 缺的指数要显式 error + notes
  3. 不传 fltt，f2 按 10**f1 缩放
另加 f124 报价时间：休市识别要用，缺字段不能编造。
"""
import importlib.util
import os
import sys
from pathlib import Path

os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

ROOT = Path(__file__).resolve().parents[1]
if "data_service" not in sys.modules:
    _spec = importlib.util.spec_from_file_location(
        "data_service", ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)])
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["data_service"] = _mod
    _spec.loader.exec_module(_mod)

from data_service import api as API  # noqa: E402
from data_service import market as M  # noqa: E402

PASS = FAIL = 0
_ORIG_GET = M._get


def chk(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def fake(payload):
    M._get = lambda url, *, params=None, timeout=15, referer=None: FakeResp(payload)


def row(code, price=568380, f1=2, pct=-506, f13=100, f124=1795156200, name=None):
    return {"f12": code, "f13": f13, "f14": name or code,
            "f1": f1, "f2": price, "f3": pct, "f4": -288, "f124": f124}


# ---------- A. 缩放 / 时间 / 匹配 ----------
fake({"data": {"total": 2, "diff": [
    row("N225", price=5643665, f1=2, pct=-506, name="日经225"),
    row("KS11", price=470854, f1=2, pct=121, name="韩国KOSPI"),
]}})
r = M.global_index(["100.N225", "100.KS11"])
q = r["quotes"]
chk(q["100.N225"]["price"] == 56436.65, "f2/f1 缩放（日经）")
chk(q["100.N225"]["pct"] == -5.06, "f3 /100")
chk(q["100.N225"]["change"] == -2.88, "f4 /100")
chk(q["100.N225"]["name"] == "日经225", "f14 名称")
chk(q["100.N225"]["quote_time"] == "2026-11-20T14:30:00+08:00", "f124 转东八区 ISO")
chk(q["100.KS11"]["quote_time"] == "2026-11-20T14:30:00+08:00", "两条都带时间")
chk(not r["notes"], "全返回时 notes 为空")

# f13=1 的 A 股指数不能丢（坑 1）
fake({"data": {"total": 1, "diff": [row("000001", price=399012, f13=1, name="上证指数")]}})
r = M.global_index(["1.000001"])
chk(r["quotes"]["1.000001"]["price"] == 3990.12, "f13=1 仍按 f12 匹配")

# f1 缺失按 2 位
fake({"data": {"total": 1, "diff": [{k: v for k, v in row("N225", price=5643665).items()
                                     if k != "f1"}]}})
chk(M.global_index(["100.N225"])["quotes"]["100.N225"]["price"] == 56436.65,
    "f1 缺失按 2 位缩放")

# 缺时间不编造
fake({"data": {"total": 1, "diff": [{k: v for k, v in row("N225").items()
                                     if k != "f124"}]}})
chk(M.global_index(["100.N225"])["quotes"]["100.N225"]["quote_time"] is None,
    "无 f124 时 quote_time=None")

# ---------- B. 部分缺失 / 全失败（坑 2） ----------
fake({"data": {"total": 1, "diff": [row("N225")]}})
r = M.global_index(["100.N225", "100.KS11"])
chk("100.KS11" in r["quotes"] and "error" in r["quotes"]["100.KS11"],
    "缺指数带 error")
chk(len(r["notes"]) == 1 and "100.KS11" in r["notes"][0], "notes 点名缺的指数")

fake({"data": {"total": 0, "diff": []}})
try:
    M.global_index(["100.N225"])
    chk(False, "上游零行应 UpstreamError")
except M.UpstreamError:
    chk(True, "")

# ---------- C. 入参校验 ----------
for bad in ([], ["", "  "], ["N225"],
            ["100.X%03d" % i for i in range(101)]):
    try:
        M.global_index(bad)
        chk(False, "非法 secids 应 ValueError: %s" % bad[:1])
    except ValueError:
        chk(True, "")

# 去重保序
fake({"data": {"total": 1, "diff": [row("N225")]}})
r = M.global_index(["100.N225", "100.N225"])
chk(list(r["quotes"]) == ["100.N225"], "secid 去重保序")

# ---------- D. 路由接线 ----------
paths = {getattr(route, "path", "") for route in API.app.routes}
chk("/global-index" in paths, "api.py 注册了 /global-index 路由")
chk("/global-index" in API.root()["endpoints"], "root endpoints 列出 /global-index")
fn = next((getattr(route, "endpoint", None) for route in API.app.routes
           if getattr(route, "path", "") == "/global-index"), None)
chk(fn is not None and callable(fn), "路由 endpoint 可调用")

M._get = _ORIG_GET
print("global_index tests: %d 通过 / %d 失败" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
