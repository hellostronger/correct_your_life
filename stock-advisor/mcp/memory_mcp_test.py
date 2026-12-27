"""memory_mcp 离线测试：不联网、不拉起真 MCP、不碰 jq-memory 网关（requests 全 stub）。

跑法：python memory_mcp_test.py（任意 python，mcp 包用 stub 顶替）。
覆盖：工具注册面 / 身份字段拒收 / 召回语义（含截断标注）/ 写入语义（含 pending 与分歧提示）/
      删除定位 / 历史视图 / 主体自述 / 错误分类（网关不可达 ≠ 没有记忆）。
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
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


# ---------------- stub：mcp 包（必须在 import memory_mcp 前） ----------------
class _FakeMCP:
    def __init__(self, name, **kw):
        self.name = name
        self.tools = {}

    def tool(self, *a, **kw):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco

    def run(self, *a, **kw):
        pass


_mcp_mod = types.ModuleType("mcp")
_server_mod = types.ModuleType("mcp.server")
_fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
_fastmcp_mod.FastMCP = _FakeMCP
_mcp_mod.server = _server_mod
_server_mod.fastmcp = _fastmcp_mod
sys.modules["mcp"] = _mcp_mod
sys.modules["mcp.server"] = _server_mod
sys.modules["mcp.server.fastmcp"] = _fastmcp_mod


# ---------------- stub：requests（记录调用，按路由返回预置响应） ----------------
class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _FakeSession:
    calls: list = []
    routes: dict = {}
    boom: Exception | None = None

    def __init__(self):
        self.trust_env = True

    def _record(self, kind, url, **kw):
        _FakeSession.calls.append({"kind": kind, "url": url, **kw})
        if _FakeSession.boom is not None:
            raise _FakeSession.boom
        for (k, frag), resp in _FakeSession.routes.items():
            if k == kind and frag in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return _FakeResp(payload={})

    def get(self, url, headers=None, timeout=None, **kw):
        return self._record("get", url, headers=headers, timeout=timeout)

    def request(self, method, url, headers=None, json=None, timeout=None, **kw):
        return self._record(method.lower(), url, headers=headers, json=json, timeout=timeout)


_requests_mod = types.ModuleType("requests")
_requests_mod.Session = _FakeSession
_requests_mod.get = lambda *a, **k: _FakeSession().get(*a, **k)
_requests_mod.post = lambda *a, **k: _FakeSession().request("post", *a, **k)
_requests_mod.RequestException = Exception
sys.modules["requests"] = _requests_mod


# ---------------- 载入被测模块 ----------------
os.environ["JQ_MEMORY_TOKEN"] = "tok_test_agent"
os.environ.pop("JQ_MEMORY_URL", None)

spec = importlib.util.spec_from_file_location("memory_mcp", BASE / "memory_mcp.py")
mm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mm)

TOOLS = mm.mcp.tools


def reset():
    _FakeSession.calls = []
    _FakeSession.routes = {}
    _FakeSession.boom = None


# ---------------- 1. 工具注册面 ----------------
ck(sorted(TOOLS) == ["memory_forget", "memory_history", "memory_recall", "memory_remember", "memory_whoami"],
   "5 个工具注册面: %s" % sorted(TOOLS))
ck(mm.mcp.name == "jq", "MCP server 名为 jq（工具全名 mcp_jq_memory_*）")

# 身份字段一律不许出现在入参里
for fname, fn in TOOLS.items():
    params = set(inspect.signature(fn).parameters)
    ck(not (params & {"owner", "tenant_id", "tenantId", "user_id", "userId", "principal"}),
       "%s 入参里没有身份字段" % fname)
    ck("**kwargs" not in params, "%s 不吃 **kwargs（否则能夹带身份字段）" % fname)

# 默认网关地址：docker0 IP（容器能访问、公网访问不到）
ck(mm.BASE == "http://172.17.0.1:8787", "默认网关地址是 docker0 IP: %s" % mm.BASE)

# ---------------- 2. 召回 ----------------
reset()
_FakeSession.routes[("post", "/v1/recall")] = _FakeResp(payload={
    "entries": [{"id": "e1", "content": "价格监控只提醒不下单"}],
    "block": "[记忆] - 价格监控只提醒不下单",
    "used_tokens": 120, "budget_tokens": 2500, "truncated": False,
})
out = TOOLS["memory_recall"]("价格监控")
ck("价格监控只提醒不下单" in out, "召回返回记忆块: %r" % out[:60])
call = _FakeSession.calls[-1]
ck(call["json"]["query"] == "价格监控", "召回把 query 传给网关")
ck(call["json"]["top_k"] == 16 and call["json"]["budget_tokens"] == 2500, "召回默认 top_k=16 / budget=2500")
ck(call["headers"]["authorization"] == "Bearer tok_test_agent", "召回带 Bearer 令牌")

# 空结果 —— 措辞必须是「没有条目」，不能像故障
reset()
_FakeSession.routes[("post", "/v1/recall")] = _FakeResp(payload={"entries": []})
out = TOOLS["memory_recall"]("不存在的词")
ck(out.strip() == "[记忆] 当前范围内没有可召回的条目。", "空召回措辞: %r" % out)
ck("不可用" not in out, "空召回不能说成「不可用」")

# 截断必须显式标注（不静默丢）
reset()
_FakeSession.routes[("post", "/v1/recall")] = _FakeResp(payload={
    "entries": [{"id": "e1", "content": "x"}], "block": "[记忆] - x",
    "used_tokens": 2500, "budget_tokens": 2500, "truncated": True,
})
out = TOOLS["memory_recall"]("x")
ck("裁剪" in out and "budget_tokens" in out, "截断有显式标注: %r" % out[-120:])

# as_of 走历史视图
reset()
_FakeSession.routes[("post", "/v1/recall")] = _FakeResp(payload={"entries": [{"id": "e1", "content": "x"}], "block": "B"})
TOOLS["memory_recall"]("x", as_of=1700000000000)
ck(_FakeSession.calls[-1]["json"].get("as_of") == 1700000000000, "as_of 透传给网关")

# ---------------- 3. 写入 ----------------
reset()
_FakeSession.routes[("post", "/v1/facts")] = _FakeResp(payload={
    "id": "f1", "op": "add", "status": "active", "scope": "project:correct_your_life",
})
out = TOOLS["memory_remember"]("一条事实", "project:correct_your_life", "src-1",
                               subject="price_watch", predicate="behavior", object="只提醒")
ck("已写入 f1" in out and "状态=active" in out, "写入回执格式: %r" % out)
body = _FakeSession.calls[-1]["json"]
ck(body["content"] == "一条事实" and body["scope"] == "project:correct_your_life", "写入体带 content/scope")
ck(body["source_event"] == "src-1", "写入体带 source_event")
ck(body["subject"] == "price_watch" and body["predicate"] == "behavior", "写入体带 subject/predicate")
ck(body["object"] == "只提醒", "写入体带 object")
ck("owner" not in body and "tenant_id" not in body, "写入体里没有身份字段")

# pending 必须提示「现在召回不到」
reset()
_FakeSession.routes[("post", "/v1/facts")] = _FakeResp(payload={
    "id": "f2", "op": "pending", "status": "pending", "scope": "project:correct_your_life",
})
out = TOOLS["memory_remember"]("待批", "project:correct_your_life", "src-2")
ck("pending" in out and "召回不到" in out, "pending 有提示: %r" % out)

# 分歧要提示（并列保留，未自动裁决）
reset()
_FakeSession.routes[("post", "/v1/facts")] = _FakeResp(payload={
    "id": "f3", "op": "supersede", "status": "active", "scope": "project:correct_your_life",
    "conflicts": [{"id": "o1", "content": "旧的说法"}],
})
out = TOOLS["memory_remember"]("新说法", "project:correct_your_life", "src-3")
ck("分歧" in out and "旧的说法" in out, "分歧有提示: %r" % out)

# 非法 kind 直接拒
out = TOOLS["memory_remember"]("x", "project:correct_your_life", "s", kind="nonsense")
ck("kind" in out and "报错" in out, "非法 kind 被拒: %r" % out)

# ---------------- 4. 删除 ----------------
reset()
_FakeSession.routes[("delete", "/v1/facts/abc")] = _FakeResp(payload={"id": "abc", "status": "deleted"})
out = TOOLS["memory_forget"](id="abc")
ck("已软删 abc" in out, "按 id 删除: %r" % out)
ck(_FakeSession.calls[-1]["kind"] == "delete", "删除走 DELETE")

reset()
_FakeSession.routes[("get", "/v1/facts?subject=s&predicate=p")] = _FakeResp(payload={"facts": [{"id": "fid"}]})
_FakeSession.routes[("delete", "/v1/facts/fid")] = _FakeResp(payload={"id": "fid", "status": "deleted"})
out = TOOLS["memory_forget"](subject="s", predicate="p")
ck("已软删 fid" in out, "按 subject+predicate 定位后删除: %r" % out)
ck(any(c["kind"] == "get" for c in _FakeSession.calls), "先按 subject+predicate 定位")

reset()
out = TOOLS["memory_forget"]()
ck("报错" in out, "既没 id 也没 subject+predicate → 报错: %r" % out)

reset()
_FakeSession.routes[("get", "/v1/facts?subject=s&predicate=p")] = _FakeResp(payload={"facts": []})
out = TOOLS["memory_forget"](subject="s", predicate="p")
ck("没有匹配的条目" in out, "定位不到 → 明说没有: %r" % out)

# ---------------- 5. 历史视图 ----------------
reset()
_FakeSession.routes[("post", "/v1/history")] = _FakeResp(payload={
    "entries": [{"content": "旧值", "scope": "project:correct_your_life"}]})
out = TOOLS["memory_history"]("s", "p")
ck("旧值" in out and "project:correct_your_life" in out, "历史视图列出条目: %r" % out)

reset()
_FakeSession.routes[("post", "/v1/history")] = _FakeResp(payload={"entries": []})
out = TOOLS["memory_history"]("s", "p")
ck("该时点没有对应记录" in out, "历史为空时明说: %r" % out)

# ---------------- 6. 主体自述 ----------------
reset()
_FakeSession.routes[("get", "/v1/whoami")] = _FakeResp(payload={
    "principal": "agent:wxbot", "kind": "agent", "tenant": "t_correct_your_life",
    "roles": ["reader", "writer"], "readableScopes": ["project:correct_your_life"],
    "writableScopes": ["project:correct_your_life"], "maxClassification": "internal",
})
out = TOOLS["memory_whoami"]()
ck("agent:wxbot" in out and "project:correct_your_life" in out, "whoami 输出主体与作用域: %r" % out[:80])

# ---------------- 7. 错误分类：不可达 ≠ 没有记忆 ----------------
reset()
_FakeSession.boom = ConnectionError("connection refused")
out = TOOLS["memory_recall"]("任何词")
ck(out.startswith("[记忆层不可用]"), "网关不可达 → 不可用: %r" % out[:60])
ck("没有可召回的条目" not in out, "不可达不能伪装成「没有记忆」")
ck("故障" in out, "不可达提示里点明是故障")

reset()
_FakeSession.boom = TimeoutError("timed out")
out = TOOLS["memory_remember"]("x", "project:correct_your_life", "s")
ck("不可用" in out, "超时 → 不可用: %r" % out[:60])

reset()
_FakeSession.routes[("post", "/v1/recall")] = _FakeResp(status_code=500, text="boom")
out = TOOLS["memory_recall"]("x")
ck("记忆层报错" in out and "500" in out, "HTTP 500 → 报错: %r" % out)

reset()
_FakeSession.routes[("post", "/v1/facts")] = _FakeResp(status_code=403, payload={"message": "没有对该作用域的写权限"})
out = TOOLS["memory_remember"]("x", "user:strong", "s")
ck("记忆层报错" in out and "写权限" in out, "403 透传服务端原因: %r" % out)

# 令牌没配 → 明确说没配，不去打网关
saved = mm.TOKEN
mm.TOKEN = ""
reset()
out = TOOLS["memory_whoami"]()
ck("JQ_MEMORY_TOKEN" in out, "缺令牌时明确说缺令牌: %r" % out[:80])
ck(not _FakeSession.calls, "缺令牌时不该去打网关")
mm.TOKEN = saved

# ---------------- 8. 身份字段拒收 ----------------
# 真正的闸门是**工具签名**：FastMCP 按签名生成入参 schema，身份字段根本不是入参，
# 模型想传也传不进来（jq-memory 的铁律：主体不进参数）。
try:
    TOOLS["memory_recall"]("x", owner="agent:evil")
    ck(False, "直接塞 owner 应该被 Python 拒绝")
except TypeError:
    ck(True, "直接塞 owner 被 Python 拒绝（签名里没有这个参数）")

# 内部再一道防线：底层被绕过时也明确报错，而不是照常打网关
reject = TOOLS["memory_recall"].__globals__["_reject_identity"]
ck(reject({"owner": "agent:evil"}) is not None, "_reject_identity 拒绝 owner")
ck(reject({"user_id": "u1"}) is not None, "_reject_identity 拒绝 user_id")
ck(reject({"tenant_id": "t1"}) is not None, "_reject_identity 拒绝 tenant_id")
ck(reject({"principal": "p"}) is not None, "_reject_identity 拒绝 principal")
ck(reject({"query": "x"}) is None, "_reject_identity 不误伤正常入参")

print("memory_mcp_test: %d 项断言全过" % N)
