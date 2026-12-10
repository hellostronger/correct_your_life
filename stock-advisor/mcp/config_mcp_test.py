"""config_mcp 离线测试：不联网、不拉起真 MCP、不碰 8686（requests 全 stub）。

跑法：python config_mcp_test.py（任意 python，mcp 包用 stub 顶替）。
覆盖：工具注册面 / 列段 / 读值 / 改值（dry_run、非法值、密钥、400 回传）/ 通知事件矩阵。
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path

BASE = Path(__file__).resolve().parent
N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError("#%d %s" % (N, label))


# ---------------- stub：mcp 包 + requests 模块（必须在 import config_mcp 前） ----------------
class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _FakeSession:
    """按 (method, path) 返回预置响应；记录所有调用。"""

    calls: list = []
    routes: dict = {}

    def __init__(self):
        self.trust_env = True

    def _record(self, kind, url, **kw):
        _FakeSession.calls.append({"kind": kind, "url": url, **kw})
        for (k, frag), resp in _FakeSession.routes.items():
            if k == kind and frag in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return _FakeResp(payload={})

    def get(self, url, timeout=None, **kw):
        return self._record("get", url, timeout=timeout, **kw)

    def put(self, url, json=None, timeout=None, **kw):
        return self._record("put", url, body=json, timeout=timeout, **kw)


_fake_requests = types.ModuleType("requests")


def _fake_session():
    # 注意：必须是「函数」而不是「带 __call__ 的类」——
    # 后者 requests.Session() 返回的是工厂实例本身，没有 get/put。
    return _FakeSession()


_fake_requests.Session = _fake_session
_fake_requests.HTTPError = Exception

_fake_mcp = types.ModuleType("mcp")
_fake_mcp_server = types.ModuleType("mcp.server")
_fake_fastmcp = types.ModuleType("mcp.server.fastmcp")


class _FakeFastMCP:
    registered: dict = {}

    def __init__(self, name, **kw):
        self.name = name

    def tool(self, *a, **k):
        def deco(fn):
            _FakeFastMCP.registered[fn.__name__] = fn
            return fn
        return deco

    def run(self):
        pass


_fake_fastmcp.FastMCP = _FakeFastMCP
sys.modules["requests"] = _fake_requests
sys.modules["mcp"] = _fake_mcp
sys.modules["mcp.server"] = _fake_mcp_server
sys.modules["mcp.server.fastmcp"] = _fake_fastmcp

sys.path.insert(0, str(BASE))
import config_mcp as CM  # noqa: E402


# ---------------- 预置响应 ----------------
SCHEMA = {"sections": [
    {"section": "alerts", "label": "🔔 告警", "help": "告警相关",
     "fields": [
         {"key": "days", "type": "int", "label": "提醒窗口天数", "help": "提前几天提醒",
          "default": 3, "min": 1, "max": 30, "secret": False, "adv": False},
         {"key": "notify", "type": "bool", "label": "是否推送", "help": "",
          "default": True, "min": None, "max": None, "secret": False, "adv": False},
     ]},
    {"section": "llm", "label": "🤖 LLM", "help": "",
     "fields": [
         {"key": "api_key", "type": "str", "label": "密钥", "help": "",
          "default": "", "min": None, "max": None, "secret": True, "adv": False},
     ]},
]}
VALUES = {"sections": [
    {"section": "alerts", "label": "🔔 告警", "rows": [
        {"key": "days", "type": "int", "label": "提醒窗口天数", "value": 5,
         "is_default": False, "secret": False, "help": "提前几天提醒"},
        {"key": "notify", "type": "bool", "label": "是否推送", "value": True,
         "is_default": True, "secret": False, "help": ""},
    ]},
    {"section": "llm", "label": "🤖 LLM", "rows": [
        {"key": "api_key", "type": "str", "label": "密钥", "value": "",
         "has_value": True, "is_default": False, "secret": True, "help": ""},
    ]},
]}
EVENTS = {"channels": [{"key": "wx", "label": "📲 微信", "enabled": True},
                       {"key": "email", "label": "✉️ 邮件", "enabled": False}],
          "groups": [{"key": "price", "label": "价格", "rows": [
              {"key": "price_alert", "label": "价格异动",
               "on": {"wx": True, "email": False},
               "effective": {"wx": True, "email": False}}]}]}


def reset(routes=None):
    _FakeSession.calls = []
    _FakeSession.routes = routes or {
        ("get", "/api/config/schema"): _FakeResp(payload=SCHEMA),
        ("get", "/api/config/all"): _FakeResp(payload=VALUES),
        ("get", "/api/notify/events"): _FakeResp(payload=EVENTS),
        ("put", "/api/config/all"): _FakeResp(payload={"ok": True, "written": ["alerts.days"], "skipped": []}),
        ("put", "/api/notify/events"): _FakeResp(payload=EVENTS),
        ("put", "/api/notify/events/bulk"): _FakeResp(payload=EVENTS),
    }


def j(out):
    return json.loads(out)


# ---------------- 1. 工具注册面 ----------------
expect = {"config_sections", "config_get", "config_set", "notify_events"}
ck(set(_FakeFastMCP.registered) == expect,
   "注册集恰好 4 个工具，实际 %s" % sorted(_FakeFastMCP.registered))

# ---------------- 2. 列段 ----------------
reset()
d = j(CM.config_sections())
ck(len(d["sections"]) == 2, "目录返回 2 段")
ck(d["sections"][0]["section"] == "alerts", "段名顺序按模式来")
ck(d["sections"][0]["fields"][0].startswith("days｜提醒窗口天数｜int"),
   "字段目录格式 key｜label｜type：%s" % d["sections"][0]["fields"][0])

d = j(CM.config_sections("alerts"))
ck(d["section"] == "alerts" and len(d["fields"]) == 2, "指定段返回 2 个字段")
ck(d["fields"][0]["value"] == 5 and d["fields"][0]["default"] == 3, "当前值/默认值都在")
ck(d["fields"][0]["min"] == 1 and d["fields"][0]["max"] == 30, "取值范围都在")

d = j(CM.config_sections("nope"))
ck("error" in d and "sections" in d, "未知段回错误+段清单")

# ---------------- 3. 读值 ----------------
reset()
d = j(CM.config_get("alerts"))
ck(len(d["fields"]) == 2, "读整段返回 2 个字段")
ck(d["fields"][0]["value"] == 5, "读到当前值 5")
d = j(CM.config_get("alerts", "days"))
ck(len(d["fields"]) == 1 and d["fields"][0]["key"] == "days", "读单键只回一条")
d = j(CM.config_get("llm", "api_key"))
ck(d["fields"][0]["value"] == "" and d["fields"][0]["has_value"] is True,
   "密钥只回掩码+has_value，不漏真值")
d = j(CM.config_get("alerts", "nokey"))
ck("error" in d and "valid_keys" in d, "未知键回错误+可用键")

# ---------------- 4. 改值 ----------------
reset()
d = j(CM.config_set("alerts", "days", "7"))
ck(d["ok"] and d["written"] == ["alerts.days"], "写成功返回 written")
ck(d["old_value"] == 5 and d["new_value"] == 7, "回传旧值/新值")
puts = [c for c in _FakeSession.calls if c["kind"] == "put"]
ck(len(puts) == 1 and puts[0]["body"] == {"values": {"alerts": {"days": 7}}},
   "PUT 体正确：%s" % (puts[0]["body"] if puts else None))

reset()
d = j(CM.config_set("alerts", "days", "7", dry_run=True))
ck(d["dry_run"] is True and d["new_value"] == 7 and d["old_value"] == 5, "dry_run 回预览")
ck(not [c for c in _FakeSession.calls if c["kind"] == "put"], "dry_run 不发 PUT")

reset()
d = j(CM.config_set("alerts", "days", "99"))
ck("error" in d and "不能大于" in d["error"], "超范围被轻量校验拦下")
ck(not [c for c in _FakeSession.calls if c["kind"] == "put"], "被拦下时不发 PUT")

reset()
d = j(CM.config_set("alerts", "nokey", "1"))
ck("error" in d and "valid_keys" in d, "未知键不写")
ck(not [c for c in _FakeSession.calls if c["kind"] == "put"], "未知键不发 PUT")

reset()
d = j(CM.config_set("alerts", "notify", "false"))
puts = [c for c in _FakeSession.calls if c["kind"] == "put"]
ck(puts and puts[0]["body"]["values"]["alerts"]["notify"] is False,
   "字符串 false 转成布尔")

reset()
d = j(CM.config_set("llm", "api_key", ""))
puts = [c for c in _FakeSession.calls if c["kind"] == "put"]
ck(puts and puts[0]["body"]["values"]["llm"]["api_key"] == "", "密钥写空=交给后端当不修改")

reset()
_FakeSession.routes[("put", "/api/config/all")] = _FakeResp(
    status_code=400, payload={"detail": "alerts.days 不能大于 30"},
    text='{"detail":"alerts.days 不能大于 30"}')
d = j(CM.config_set("alerts", "days", "31"))
ck("error" in d and "不能大于" in d["error"], "后端 400 的理由要如实回传")

# ---------------- 5. 通知事件矩阵 ----------------
reset()
d = j(CM.notify_events())
ck(d["channels"][0]["key"] == "wx", "列出渠道")
ck("wx:1,email:0" in d["groups"][0]["rows"][0], "列出事件开关：%s" % d["groups"][0]["rows"][0])

reset()
d = j(CM.notify_events(event="price_alert", channels="wx=1,email=1"))
puts = [c for c in _FakeSession.calls if c["kind"] == "put"]
ck(puts and puts[0]["body"] == {"on": {"wx": True, "email": True}}, "改单事件渠道开关")
ck(puts and "/api/notify/events/price_alert" in puts[0]["url"], "URL 带事件名")

reset()
d = j(CM.notify_events(all_channels="wx=off"))
puts = [c for c in _FakeSession.calls if c["kind"] == "put"]
ck(puts and puts[0]["body"] == {"all": {"wx": False}}, "整列全关")
ck(puts and "bulk" in puts[0]["url"], "走 bulk 端点")

reset()
d = j(CM.notify_events(event="price_alert"))
ck(d.get("row", "").startswith("price_alert｜"), "只查一个事件")

print("config_mcp_test: %d/%d 全过" % (N, N))
