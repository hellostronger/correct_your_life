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

    @staticmethod
    def delete(url, timeout=None, proxies=None):
        return _FakeRequests._record("delete", url, timeout=timeout, proxies=proxies)

    @staticmethod
    def patch(url, json=None, timeout=None, proxies=None):
        return _FakeRequests._record("patch", url, body=json, timeout=timeout, proxies=proxies)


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
          "chip_distribution", "chip_pressure",
          "inst_signals", "market_context", "market_quotes",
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

app_imports = set()
for node in ast.walk(tree):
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
ck("仍然不下单" in mod_doc, "模块头明说仍然不下单")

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

# ---------------- 7. 记账 / 矫正 / 查流水（2026-12-13） ----------------
print("7. 记账与矫正")

# 7.1 trade_add：查重命中 → skipped，不重复记
_FakeRequests.calls.clear()
_FakeRequests.queue = [
    _FakeResp(payload=[{"id": 386, "code": "00100", "trade_date": "2026-12-11 13:05:25",
                        "side": "sell", "shares": 20, "price": 215.0}]),
]
out = json.loads(TM.trade_add("00100", "sell", 20, 215.0, "2026-12-11", "微信发图录入"))
ck(out.get("skipped") is True, "trade_add 查重命中 → skipped（别重复记）")
ck(out.get("id") == 386, "trade_add skipped 带回已有那笔的 id")
ck(len(_FakeRequests.calls) == 1, "查重只发一次 GET")

# 7.2 trade_add：正常记账 → 返回 id
_FakeRequests.calls.clear()
_FakeRequests.queue = [
    _FakeResp(payload=[]),
    _FakeResp(payload={"ok": True, "id": 387}),
]
out = json.loads(TM.trade_add("00100", "卖出", 20, 215.0, "2026-12-11", "微信发图录入"))
ck(out.get("ok") is True and out.get("id") == 387, "trade_add 记账成功返回 id")
ck(_FakeRequests.calls[0]["kind"] == "get", "先查重再写")
ck(_FakeRequests.calls[1]["kind"] == "post" and _FakeRequests.calls[1]["url"].endswith("/api/trades"),
   "再 POST /api/trades")
ck(_FakeRequests.calls[1]["body"]["side"] == "sell", "中文「卖出」归一成 sell")
ck(_FakeRequests.calls[1]["body"]["code"] == "00100", "代码归一后传上去")

# 7.3 trade_delete
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(payload={"ok": True, "removed": 385})
out = json.loads(TM.trade_delete(385))
ck(_FakeRequests.calls[0]["kind"] == "delete", "trade_delete 走 DELETE")
ck(_FakeRequests.calls[0]["url"].endswith("/api/trades/385"), "DELETE /api/trades/{id}")
ck(out.get("removed") == 385, "trade_delete 带回删除结果")

# 7.4 trade_amend：改成交时刻（只给时刻，日期沿用原记录）
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(payload={
    "ok": True, "id": 386,
    "summary": "成交时刻：2026-12-11 13:05:25 → 2026-12-11 13:07:00",
    "before": {"trade_date": "2026-12-11 13:05:25"},
    "after": {"trade_date": "2026-12-11 13:07:00"},
    "img_name": "t1797151895-14b83323.jpg"})
out = json.loads(TM.trade_amend(386, trade_date="13:07:00", reason="截图看错分钟"))
ck(out.get("ok") is True, "trade_amend 成功")
c = _FakeRequests.calls[0]
ck(c["kind"] == "patch" and c["url"] == "http://127.0.0.1:8686/api/trades/386",
   "trade_amend PATCH /api/trades/{id}")
ck(c["body"]["trade_date"] == "13:07:00", "只把时刻传上去（日期沿用原记录）")
ck(c["body"]["reason"] == "截图看错分钟", "带改的理由")
ck("code" not in c["body"], "**不传 code**（代码不可改）")
ck(c["proxies"] == {"http": None, "https": None}, "本地直连不走系统代理")
ck(out.get("evidence_kept") is True, "截图存证还在（改，不是删了重记）")

# 7.5 trade_amend：方向非法 / 什么都没给 → 本地就拒，不发请求
_FakeRequests.calls.clear()
out = json.loads(TM.trade_amend(386, side="乱写"))
ck("error" in out and len(_FakeRequests.calls) == 0, "方向非法本地就拒，不发请求")
_FakeRequests.calls.clear()
out = json.loads(TM.trade_amend(386))
ck("error" in out and len(_FakeRequests.calls) == 0, "没说要改什么 → 本地就拒")

# 7.6 trade_amend：后端 400 原因原文透传（不编造）
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(status_code=400, payload={
    "detail": "改完账本不合法：卖出 200 股超过当前持股 100 股（2026-12-11 那笔）"})
out = json.loads(TM.trade_amend(386, shares=200))
ck("改完账本不合法" in out.get("error", ""), "400 detail 原文透传")
ck(out.get("trade_id") == 386, "错误带回 id")

# 7.7 trade_list：查最近几笔（找要改的那笔 id）
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(payload=[
    {"id": 386, "code": "00100", "side": "sell", "shares": 20, "price": 215.0,
     "trade_date": "2026-12-11 13:05:25", "note": "微信发图录入", "img_name": "x.jpg"},
])
out = json.loads(TM.trade_list("00100", 5))
ck(len(_FakeRequests.calls) == 1 and "/api/trades?" in _FakeRequests.calls[0]["url"],
   "trade_list 打 /api/trades")
ck("code=00100" in _FakeRequests.calls[0]["url"], "trade_list 带代码过滤")
ck(out[0]["id"] == 386 and out[0]["has_evidence"] is True, "trade_list 带 id 与存证标记")
ck("note" in out[0] and "img_name" not in out[0], "trade_list 精简字段（不泄露文件名）")

# 7.8 trade_list：默认不传代码 → 查全部
_FakeRequests.calls.clear()
_FakeRequests.next_resp = _FakeResp(payload=[])
out = json.loads(TM.trade_list())
ck("code=" not in _FakeRequests.calls[0]["url"], "trade_list 不传代码就不加过滤")
ck(out == [], "trade_list 空结果给空数组")

# ---------------- 8. 同一轮重复调用去重（2026-12-13） ----------------
print("8. 工具调用去重")

TM._CACHE.clear()

# 8.1 trade_review：同 (code,side,shares,price) 不同 reason → 只打一次 8686
#     （reason 只在输出里回显「你的说法」，**不进判决** → 复用上次的结论是对的）
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"ok": True, "verdict": "caution",
                                           "verdict_label": "谨慎"})]
r1 = TM.trade_review("01888", "buy", 0, 22.46, "把当前所有钱买入建滔积层板")
r2 = TM.trade_review("01888", "buy", 0, 22.46, "认为把当前所有资金全部押注建滔积层板")
ck(len(_FakeRequests.calls) == 1,
   f"trade_review 同参重复只打一次 8686，实际 {len(_FakeRequests.calls)} 次")
ck(r1 == r2, "重复调用返回同一份评审")

# 8.2 价格变了 = 另一笔评审 → 重新打
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"ok": True, "verdict": "support"})]
TM.trade_review("01888", "buy", 0, 23.0, "换个价")
ck(len(_FakeRequests.calls) == 1, "价格变了就是另一笔评审，重新打")

# 8.3 方向变了也是另一笔
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"ok": True})]
TM.trade_review("01888", "sell", 0, 22.46, "改成卖")
ck(len(_FakeRequests.calls) == 1, "方向变了也是另一笔评审")

# 8.4 持仓/账户类同参重复 → 只打一次
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"rows": []})]
TM.stock_positions()
TM.stock_positions()
ck(len(_FakeRequests.calls) == 1, "stock_positions 同参重复只打一次")

_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"cash": 1})]
TM.account_summary()
TM.account_summary()
ck(len(_FakeRequests.calls) == 1, "account_summary 同参重复只打一次")

# 8.5 失败的调用不进缓存（错误不该被缓存住）
TM._CACHE.clear()
_FakeRequests.calls.clear()
_FakeRequests.queue = []
_FakeRequests.next_resp = ConnectionError("refused")
out1 = TM.stock_positions()
_FakeRequests.next_resp = _FakeResp(payload={"rows": [1]})
out2 = TM.stock_positions()
ck(len(_FakeRequests.calls) == 2, "失败的调用不进缓存")
ck("不可达" in out1 and "rows" in out2, "失败之后还能重试成功")

# 8.6 TTL 过了就重新取（不吃过期数据）
TM._CACHE.clear()
TM._CACHE_TTL["stock_positions"] = 0.01
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={"n": 1}), _FakeResp(payload={"n": 2})]
TM.stock_positions()
import time as _t
_t.sleep(0.05)
TM.stock_positions()
ck(len(_FakeRequests.calls) == 2, "TTL 过了就重新取")
TM._CACHE_TTL["stock_positions"] = 15

# ---------------- 9. 工具结果瘦身（2026-12-13，MiniMax Code archiver 等效） ----------------
print("9. 工具结果瘦身")

TM._CACHE.clear()
_FakeRequests.calls.clear()
# 载荷按**真实 /api/holdings 单行量级**造（约 1KB/行），
# 否则比例断言会被「小样本」骗过去（早期版本只造了 568B，瘦身后 400B，比例 0.70）。
_RAW_POS = [
    {"code": "00100", "name": "MINIMAX-W", "net_shares": 20, "avg_cost": 25.0,
     "price": 22.46, "currency": "HKD", "market_value": 449.2, "pnl": -50.8,
     "pnl_pct": -10.16, "market_value_cny": 410.0, "pnl_cny": -46.4,
     "breakeven_price": 27.0, "recover_pct": 20.2,
     "quote": {"code": "00100", "name": "MINIMAX-W", "price": 22.46,
               "change_pct": -3.52, "prev_close": 23.28, "open": 23.1,
               "high": 23.6, "low": 22.1, "volume": 100, "amount": 7e9,
               "turnover": 0.8, "pe": 30.1, "pb": 4.2,
               "market_cap": 900, "float_cap": 500, "eps": 0.75,
               "week52_high": 28.0, "week52_low": 15.2,
               "quote_time": "2026-12-11 16:00:00",
               "source": "tencent", "intraday": [{"t": "09:30", "p": 23.0}] * 8},
     "position_strategies": [{"ladder": i, "price": 20.0 + i,
                              "shares": 100 * i, "note": "第%d档加仓" % i}
                             for i in range(1, 6)],
     "advice": "很长的建议" * 60}]
_FakeRequests.queue = [_FakeResp(payload=_RAW_POS)]
out = json.loads(TM.stock_positions())
ck("summary" in out and out["summary"]["count"] == 1, "持仓瘦身：带 summary 总计")
ck(out["rows"][0]["code"] == "00100" and out["rows"][0]["change_pct"] == -3.52,
   "持仓瘦身：保留代码与涨跌幅")
ck("quote" not in out["rows"][0], "持仓瘦身：整块 quote 明细已剔除")
ck("advice" not in out["rows"][0] and "position_strategies" not in out["rows"][0],
   "持仓瘦身：建议/策略明细已剔除")
# 体积断言用**相对口径**（瘦身 vs 原始载荷），不写死绝对字符数：
# 绝对阈值随字段增减漂移，只有「瘦身后明显更小」才是这个工具该守住的性质。
_raw_len = len(json.dumps(_RAW_POS, ensure_ascii=False))
_slim_len = len(json.dumps(out, ensure_ascii=False))
ck(_slim_len < _raw_len * 0.6,
   f"持仓瘦身：体积明显变小（{_slim_len} < {_raw_len}*0.6）")

TM._CACHE.clear()
_FakeRequests.queue = [_FakeResp(payload=[
    {"code": "600519", "name": "贵州茅台", "note": "x", "keywords": "y",
     "added_at": "2026-09-05", "volume": 1,
     "quote": {"price": 1542.0, "change_pct": 1.08, "volume": 1, "pe": 23.4,
               "amount": 7e9, "market_cap": 19276.26}}])]
out = json.loads(TM.stock_watchlist())
ck(out["count"] == 1 and out["rows"][0]["price"] == 1542.0, "自选瘦身：保留现价")
ck("quote" not in out["rows"][0], "自选瘦身：整块 quote 已剔除")

# ---------------- 筹码分布工具（2026-12-15） ----------------
TM._CACHE.clear()
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={
    "ok": True, "code": "600519", "price": 1539.8, "profit_ratio": 62.11,
    "avg_cost": 1500.25, "cost_90": [1400.0, 1620.0], "cost_70": [1460.0, 1580.0],
    "peaks": [{"price": 1520.0, "pct": 18.3}],
    "curve": [{"price": 1200.0, "pct": 0.1}] * 120,
    "data": {"bars": 250}, "method": "三角分布 + 换手率衰减（自算）"})]
out = json.loads(TM.chip_distribution("600519"))
c0 = _FakeRequests.calls[-1]
ck(c0["kind"] == "get"
   and c0["url"] == "http://127.0.0.1:8686/api/chip-distribution?code=600519&days=250",
   "筹码分布：GET /api/chip-distribution")
ck("curve" not in out, "筹码分布：曲线不进模型上下文（省 token）")
ck(out["profit_ratio"] == 62.11 and out["cost_90"] == [1400.0, 1620.0],
   "筹码分布：获利比例与成本区间原样返回")
ck("method" in out and "三角分布" in out["method"],
   "筹码分布：口径说明随数据一起返回")
TM._CACHE.clear()
_FakeRequests.calls.clear()
_FakeRequests.queue = []
r = json.loads(TM.chip_distribution(""))
ck("error" in r and not _FakeRequests.calls, "筹码分布：空 code 直接报错且不发请求")
TM._CACHE.clear()
_FakeRequests.queue = [_FakeResp(status_code=400, text="换手率缺失 30/40 根，拒绝计算")]
r2 = json.loads(TM.chip_distribution("000001"))
ck("error" in r2 and "换手率缺失" in r2["error"],
   "筹码分布：后端拒绝原因原文透传")

# ---------------- 区间抛压工具 chip_pressure（2026-12-18） ----------------
TM._CACHE.clear()
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(payload={
    "ok": True, "code": "600519", "name": "贵州茅台", "price": 1539.8,
    "low": 1500.0, "high": 1600.0, "pct": 12.34, "avg_price": 1548.2,
    "shares": 12345678.0, "amount": 1.9e10, "free_float": 1e9,
    "side": "overhead", "side_label": "套牢盘（现价上方）",
    "profit_ratio": 62.11, "avg_cost": 1500.25})]
out = json.loads(TM.chip_pressure("600519", 1500, 1600))
c1 = _FakeRequests.calls[-1]
ck(c1["kind"] == "get"
   and c1["url"] == ("http://127.0.0.1:8686/api/chip-pressure?code=600519"
                     "&low=1500.0&high=1600.0&days=250"),
   "区间抛压：GET /api/chip-pressure（带 low/high/days）")
ck(out["pct"] == 12.34 and out["shares"] == 12345678.0,
   "区间抛压：区间占比与套牢股数原样返回")
ck(out["side"] == "overhead" and "套牢盘" in out["side_label"],
   "区间抛压：区间在现价上方时标成套牢盘")
TM._CACHE.clear()
_FakeRequests.calls.clear()
_FakeRequests.queue = []
r = json.loads(TM.chip_pressure("600519", 0, 1600))
ck("error" in r and not _FakeRequests.calls,
   "区间抛压：low 非法直接报错且不发请求")
TM._CACHE.clear()
_FakeRequests.calls.clear()
_FakeRequests.queue = [_FakeResp(status_code=400, text="请给出有效的价位区间")]
r2 = json.loads(TM.chip_pressure("600519", 1500, 1600))
ck("error" in r2 and "价位区间" in r2["error"],
   "区间抛压：后端拒绝原因原文透传")

_FakeRequests.queue = []
print()
print(f"trading_mcp_test: {N}/{N} 全过")
