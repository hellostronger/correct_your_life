"""trading_mcp 离线测试：不联网、不拉起真 MCP、不碰 8686（requests 全 stub）。

跑法：python trading_mcp_test.py（任意 python，mcp 包用 stub 顶替）。
重点盯三件事：
  1. watchlist_add 的请求形态（URL/payload/proxies/去空格）；
  2. 错误透传：后端 404 detail 原文转告、8686 不可达、空 code 不发请求；
  3. 红线静态断言（AST 级）：除 watchlist_add 外无任何写请求、无 import app。
"""
from __future__ import annotations

import ast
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
        raise AssertionError(f"#{N} {label}")


# ---------------- stub：mcp 包 + requests 模块（必须在 import trading_mcp 前） ----------------
class _FakeHTTPError(Exception):
    def __init__(self, response=None):
        super().__init__("http error")
        self.response = response


class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        if self._payload is _FakeResp.__mro__ and False:  # pragma: no cover
            raise ValueError()
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise _FakeHTTPError(self)


class _FakeRequests(types.ModuleType):
    """记录调用的假 requests：get/post 只记账不联网。"""
    HTTPError = _FakeHTTPError
    calls: list = []
    next_resp: _FakeResp | Exception | None = None

    @staticmethod
    def _record(kind, url, **kw):
        _FakeRequests.calls.append({"kind": kind, "url": url, **kw})
        r = _FakeRequests.next_resp
        if isinstance(r, Exception):
            raise r
        return r or _FakeResp(payload={})

    @staticmethod
    def get(url, timeout=None, proxies=None):
        return _FakeRequests._record("get", url, timeout=timeout, proxies=proxies)

    @staticmethod
    def post(url, json=None, timeout=None, proxies=None):
        return _FakeRequests._record("post", url, body=json, timeout=timeout, proxies=proxies)


_fake_requests = _FakeRequests("requests")
_utils = types.ModuleType("requests.utils")
_utils.quote = lambda s, safe="": str(s).replace(" ", "%20")
_fake_requests.utils = _utils

_fake_mcp = types.ModuleType("mcp")
_fake_mcp_server = types.ModuleType("mcp.server")
_fake_fastmcp = types.ModuleType("mcp.server.fastmcp")


class _FakeFastMCP:
    registered: dict = {}

    def __init__(self, name):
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
import trading_mcp as TM  # noqa: E402

# ---------------- 1. 工具注册面 ----------------
ck("watchlist_add" in _FakeFastMCP.registered, "watchlist_add 已注册为 MCP 工具")
expect = {"position_size", "stock_positions", "stock_watchlist", "watchlist_add",
          "stock_news", "mp_articles", "t_log",
          "trade_summary", "paper_status", "t_engine_status",
          # 以下工具是 2026-11 之后陆续加的，断言一直没跟上（2026-12-17 修）
          "chip_distribution", "inst_signals", "market_context", "market_quotes",
          "paper_status", "sector_rank", "stock_candidates", "stock_screen",
          "trade_add", "trade_amend", "trade_delete", "trade_distill",
          "trade_lessons", "trade_list", "trade_reason_list", "trade_review",
          "trade_set_reason"}
ck(set(_FakeFastMCP.registered) == expect,
   f"注册集与工具清单一致（实际 {len(set(_FakeFastMCP.registered))} 个）")
ck("t_engine_status" in _FakeFastMCP.registered,
   "t_engine_status 已注册（判断做T引擎死活用它，不用 t_log 试）")
ck(TM.SA_BASE == "http://127.0.0.1:8686", "数据只经本机 8686")

# ---------------- 2. watchlist_add 成功路径 ----------------
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(payload={"code": "300676", "name": "华大基因",
                                             "quote": {"price": 32.78, "change_pct": -4.68}})
out = TM.watchlist_add(" 300676 ")
ck(len(_FakeRequests.calls) == 1, "成功路径只发一次请求")
c = _FakeRequests.calls[0]
ck(c["kind"] == "post" and c["url"] == "http://127.0.0.1:8686/api/watchlist", "POST 到 /api/watchlist")
ck(c["body"] == {"code": "300676", "note": "", "keywords": "",
                 "keywords_pos": "", "keywords_neg": ""}, "payload 去空格、空字段归一")
ck(c["proxies"] == {"http": None, "https": None}, "本地直连不走系统代理（NO_PROXY 纪律）")
ck(c["timeout"] == TM._TIMEOUT, "带超时")
data = json.loads(out)
ck(data.get("name") == "华大基因" and data.get("quote", {}).get("price") == 32.78,
   "成功返回自选项带行情")
ck("error" not in data, "成功路径无 error 键")

# ---------------- 3. 错误透传 ----------------
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(status_code=404, payload={"detail": "未找到股票 300679，请确认代码是否正确"})
out = json.loads(TM.watchlist_add("300679"))
ck("未找到股票 300679" in out.get("error", ""), "404 detail 原文透传（agent 转告用户，不编造）")
ck(out.get("code") == "300679", "错误响应带回请求的代码")

_FakeRequests.next_resp = _FakeResp(status_code=400, payload={"detail": ""}, text="bad request body")
out = json.loads(TM.watchlist_add("abc"))
ck("HTTP 400" in out.get("error", "") or "bad request" in out.get("error", ""),
   "detail 解析不出时回退 HTTP 码/原文")

_FakeRequests.next_resp = ConnectionError("refused")
out = json.loads(TM.watchlist_add("300676"))
ck("8686 不可达" in out.get("error", ""), "连接失败标注 8686 不可达")

_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(payload={})
out = json.loads(TM.watchlist_add("   "))
ck("error" in out and len(_FakeRequests.calls) == 0, "空 code 直接拒绝，不发请求")

# ---------------- 4. _cap 截断纪律 ----------------
_FakeRequests.next_resp = _FakeResp(payload={"code": "x", "blob": "字" * (TM._MAX_CHARS + 500)})
out = TM.watchlist_add("300676")
import re as _re
m = _re.search(r"原 (\d+) 字符", out)
ck(m is not None and int(m.group(1)) > TM._MAX_CHARS and "截断" in out,
   "超限响应截断并标注真实原长（按当前 _MAX_CHARS 构造，不写死数字）")

# ---------------- 5. 红线静态断言（AST 级，数子串会撞 docstring） ----------------
src = (BASE / "trading_mcp.py").read_text(encoding="utf-8-sig")
tree = ast.parse(src)

write_attrs = set()
app_imports = set()
for node in ast.walk(tree):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in {"delete", "put", "patch", "request"}:
            write_attrs.add(node.func.attr)
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
        app_imports |= {n for n in names if n == "app" or n.startswith("app.")}

# 写操作白名单：2026-12-13 起用户裁决放开「记账/矫正/写理由/蒸馏」，所以红线
# 不再是「零写操作」，而是「**写操作只出现在这几个工具里，其余工具全只读**」。
# （2026-12-17 修：断言还停在只有 watchlist_add 一个写操作的旧契约）
WRITE_TOOLS_EXPECTED = {"watchlist_add", "trade_add", "trade_delete",
                        "trade_amend", "trade_set_reason", "trade_distill"}


def _is_tool(node):
    for d in node.decorator_list:
        fn = d.func if isinstance(d, ast.Call) else d
        if getattr(fn, "attr", None) == "tool":
            return True
    return False


write_tools = set()
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and _is_tool(node):
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            if isinstance(f, ast.Name) and f.id in {"_post", "_patch", "_delete", "_put"}:
                write_tools.add(node.name)
            elif isinstance(f, ast.Attribute) and f.attr in {"post", "patch", "delete", "put"}:
                write_tools.add(node.name)
ck(write_tools == WRITE_TOOLS_EXPECTED,
   f"写操作只出现在白名单工具里，实际 {sorted(write_tools)}")
ck(not app_imports, f"不 import app，实际 {app_imports or '无'}")

mod_doc = ast.get_docstring(tree) or ""
ck(all(t in mod_doc for t in WRITE_TOOLS_EXPECTED),
   "模块头声明了全部写操作工具")
ck("不下单" in mod_doc and "不 import app" in mod_doc, "红线其余部分保持")

tool_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "watchlist_add")
tool_doc = ast.get_docstring(tool_fn) or ""
ck("覆盖旧值" in tool_doc and "传空字符串 = 清空" in tool_doc, "工具文档如实警告 upsert 覆盖语义")
ck("不要编造股票名" in tool_doc, "工具文档要求 404 原文转告")

print(f"trading_mcp_test: {N}/{N} 全过")
