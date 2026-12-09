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
    queue: list = []

    @staticmethod
    def _record(kind, url, **kw):
        _FakeRequests.calls.append({"kind": kind, "url": url, **kw})
        # queue 优先：一次工具调用里按顺序喂多个端点的响应
        r = _FakeRequests.queue.pop(0) if _FakeRequests.queue else _FakeRequests.next_resp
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
          "market_quotes", "stock_news", "mp_articles", "t_log", "account_summary",
          "trade_summary", "paper_status",
          # 2026-12-09：选股/行业/评审（微信里问"买什么"必须有工具可用）
          "sector_rank", "stock_screen", "stock_candidates", "trade_review",
          "inst_signals", "market_context"}
ck(set(_FakeFastMCP.registered) == expect,
   f"注册集恰好 17 个工具，实际 {sorted(_FakeFastMCP.registered)}")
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
_FakeRequests.next_resp = _FakeResp(payload={"code": "x", "blob": "字" * (TM._MAX_CHARS + 1000)})
out = TM.watchlist_add("300676")
import re as _re
m = _re.search(r"原 (\d+) 字符", out)
ck(m is not None and int(m.group(1)) > TM._MAX_CHARS and "截断" in out,
   "超限响应截断并标注真实原长（>6000，不靠心算的具体数字）")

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

ck(not write_attrs, f"无 delete/put/patch/request 调用，实际 {write_attrs or '无'}")
ck(not app_imports, f"不 import app，实际 {app_imports or '无'}")

post_sites = [n for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_post"]
ck(len(post_sites) == 1, f"全文件只有 1 处 _post 调用点（watchlist_add），实际 {len(post_sites)}")

mod_doc = ast.get_docstring(tree) or ""
ck("唯一写操作" in mod_doc and "watchlist_add" in mod_doc, "模块头声明唯一写操作")
ck("不下单" in mod_doc and "不 import app" in mod_doc, "红线其余部分保持")

tool_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "watchlist_add")
tool_doc = ast.get_docstring(tool_fn) or ""
ck("覆盖旧值" in tool_doc and "传空字符串 = 清空" in tool_doc, "工具文档如实警告 upsert 覆盖语义")
ck("不要编造股票名" in tool_doc, "工具文档要求 404 原文转告")


# ---------------- 6. 选股 / 行业 / 评审工具（2026-12-09） ----------------
print("6. 选股类工具")

# 6.0 超时回归：/api/watchlist?with_quotes=1 实测 10.4~10.6s，8s 会让工具永远失败
ck(TM._TIMEOUT >= 15, f"HTTP 超时上限 >=15s（实测端点 10.5s），实际 {TM._TIMEOUT}")

# 6.1 sector_rank
_FakeRequests.calls.clear()
_FakeRequests.queue = [
    _FakeResp(payload={"digest": "## 板块轮动（快照 2026-12-09）\n轮动评分最高（主线候选）：半导体(64.5分)"}),
    _FakeResp(payload={"health": {"latest_snap_date": "2026-12-09", "stale": False,
                                   "stale_days": 0}}),
]
out = json.loads(TM.sector_rank(24))
ck("半导体" in out.get("digest", ""), "sector_rank 带板块轮动摘要")
ck(out.get("snapshot_date") == "2026-12-09" and out.get("stale") is False,
   "sector_rank 带快照日期与新鲜度")
ck("不是预测" in out.get("score_formula", ""), "sector_rank 明说评分不是预测")
ck(len(_FakeRequests.calls) == 2, "sector_rank 取摘要 + 状态两次")

# 6.2 stock_screen：多头 + 增长 同时满足
_FakeRequests.calls.clear()
_FakeRequests.queue = [
    _FakeResp(payload=[{"code": "600519", "name": "贵州茅台"},
                        {"code": "002457", "name": "青瓷股份"}]),
    _FakeResp(payload={"ma": {"600519": {"ma5": 10, "ma10": 9, "ma20": 8, "ma60": 7},
                               "002457": {"ma5": 9, "ma10": 10, "ma20": 11, "ma60": 12}}}),
    _FakeResp(payload={"fund": {"600519": {"pe": 23.1, "profit": "盈利", "profit_ok": True,
                                           "div_yield": 1.8, "rev_yoy": 12.0, "np_yoy": 8.0,
                                           "pb": 7.0},
                               "002457": {"pe": 33.9, "profit": "盈利", "profit_ok": True,
                                          "div_yield": 1.7, "rev_yoy": -5.0, "np_yoy": -9.0,
                                          "pb": 1.3}}}),
    _FakeResp(payload={"quotes": [{"code": "600519", "name": "贵州茅台", "price": 1523.0,
                                    "change_pct": 1.4},
                                   {"code": "002457", "name": "青瓷股份", "price": 10.5,
                                    "change_pct": -2.0}]}),
    _FakeResp(payload={"perf": {"600519": {"gap": -12.0, "yoy": 5.0, "chg1": 3.0, "dca_ret": 1.0},
                                 "002457": {"gap": -30.0, "yoy": -4.0, "chg1": -2.0,
                                            "dca_ret": -1.0}}}),
]
out = json.loads(TM.stock_screen(ma_bull=True, growth_positive=True))
ck(out["total"] == 2, "stock_screen 报自选全量条数")
ck(out["matched"] == 1 and out["items"][0]["code"] == "600519",
   f"多头+增长同时满足只命中 600519，实际 matched={out['matched']}")
ck(out["items"][0]["price"] == 1523.0 and out["items"][0]["gap_from_high"] == -12.0,
   "stock_screen 带原值（现价 / 距高点）")
ck(out["items"][0]["ma_bull"] is True, "stock_screen 标出多头排列")

# 6.3 trade_review
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"ok": True, "verdict": "support",
                                           "verdict_label": "支持", "reasons": [],
                                           "blockers": [], "gaps": []})]
out = json.loads(TM.trade_review("600519", "buy", 100, 1520.0, "跌得够多了"))
url = _FakeRequests.calls[0]["url"]
ck("/api/trade-review?" in url and "code=600519" in url and "side=buy" in url,
   f"trade_review 请求形态正确：{url}")
ck("reason=" in url and "shares=100" in url, "trade_review 带 reason 与股数")
ck(out["verdict"] == "support" and out["verdict_label"] == "支持",
   "trade_review 原样带回评审结论")
out = json.loads(TM.trade_review("600519", ""))
ck("error" in out and not _FakeRequests.calls[1:], "side 缺失直接回错，不发请求")

# 6.4 stock_candidates
_FakeRequests.calls.clear()
_FakeRequests.queue = [
    _FakeResp(payload={"items": [{"code": "301661", "name": "猎奇智能",
                                  "industry": "专用设备制造业", "score": 7.7,
                                  "n_sources": 1, "sources": ["mp"], "listed_days": 1,
                                  "list_date": "2026-12-08", "is_new": True,
                                  "evidence": [{"title": "大肉签", "source": "公众号",
                                                "snippet": "字" * 300}]}],
                        "runtime": {"last_run": "2026-12-09T08:00:00"}}),
    _FakeResp(payload={"items": [{"code": "920319", "name": "天广实",
                                  "list_date": "2026-12-03", "listed_days": 6,
                                  "industry": ""}]}),
]
out = json.loads(TM.stock_candidates(5, 30))
ck(out["n"] == 1 and out["items"][0]["code"] == "301661", "stock_candidates 带候选与证据")
ck(len(out["items"][0]["evidence"]["snippet"]) <= 110, "证据片段被截断（不撑爆上下文）")
ck(len(out["new_listings"]) == 1, "stock_candidates 带最近新股")
ck("不是上涨概率" in out.get("note", ""), "stock_candidates 说明 score 不是上涨概率")

# 6.5 inst_signals
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"code": "600519", "enabled": False,
                                           "text": "【机构信号】券商评级：买入 8 篇"})]
out = json.loads(TM.inst_signals("600519"))
ck("券商评级" in out.get("text", ""), "inst_signals 带研报文本")
ck("不能当买入依据" in out.get("note", ""), "inst_signals 标注卖方观点 / 滞后")

# 6.6 market_context
_FakeRequests.calls.clear()
_FakeRequests.queue = [
    _FakeResp(payload={"data": {"as_of": "2026-12-09",
                                 "markets": [{"label": "A股", "temp": 41.5, "prev_temp": 43.2,
                                              "band": {"label": "常温 · 持有观察",
                                                       "advice": "维持仓位"}}],
                                 "series": [{"d": "2020-01-01", "temp": 1.0}] * 50}}),
    _FakeResp(payload={"markdown": "### 收益率"}),
]
out = json.loads(TM.market_context())
ck(out["markets"][0]["band"] == "常温 · 持有观察", "market_context 带温度 band 与建议")
ck("series" not in json.dumps(out), "market_context 不带时间序列（省上下文）")
ck("不是涨跌预测" in out.get("note", ""), "market_context 明说温度不预测涨跌")

# 6.7 新工具出错时也要给得体的 JSON（不能抛异常把 agent 打断）
_FakeRequests.calls.clear()
_FakeRequests.queue = [ConnectionError("refused")]
out = json.loads(TM.sector_rank(24))
ck("error" in out and "板块数据取不到" in out["error"], "sector_rank 失败给 JSON 错误")

_FakeRequests.queue = []
print()
print(f"trading_mcp_test: {N}/{N} 全过")
