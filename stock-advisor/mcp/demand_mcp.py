"""demand MCP server（stdio）—— nanobot 对话 agent 的「需求池」工具。

用途
----
nanobot 干活时最清楚项目哪里别扭。这个工具让 agent 把这些体感**记进数据库**，
人回家后从 /api/demands 拉出来，按表迭代项目、构建镜像、部署新的。

设计边界
--------
- **只走本机 8686**（stock-advisor 主应用）→ 再往上是 101 云库。这条路和
  trading_mcp.py 一致：MCP 不直接连数据库、不 import app。
  app 侧的 demands 模块负责 DB 落库；MCP 只发 HTTP。
- **写只有一条路径**：demand_submit（记一条需求）。
  demand_list / demand_summary 只读。
- 改需求状态（fixed/rejected）**刻意不暴露给 agent** —— 那是人的决策，
  agent 自己把需求标成「已修复」等于自说自话。状态回填走 HTTP PATCH，
  由人（或迭代流程）在确认真的修好之后调用。
- severity 用 blocker/major/minor 三档：blocker=功能不可用，major=明显影响，
  minor=体验类。agent 判断不了就填 minor，别硬撑。

⚠ 时间预算：nanobot 的 toolTimeout=60s（config.json 里 trading/config 都写的 60）。
  这里的工具都打本机 8686，单次调用通常 <1s。

运行：venv python（mcp 包在 nanobot venv 里），由 nanobot serve 以 stdio 拉起：
    tools.mcpServers.demand = {command: <venv>python, args: [本文件]}
"""

from __future__ import annotations

import json
import os

import requests
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("demand")

SA_BASE = (os.environ.get("SA_APP_BASE") or "http://127.0.0.1:8686").rstrip("/")
_TIMEOUT = 15

_session = requests.Session()
# 关键：不走系统代理。容器内 NO_PROXY=* 对 requests 无效（requests 只认
# no_proxy 的域名匹配，'*' 不被当作通配），本地 TUN 会把 127.0.0.1 也劫走
# -> Connection refused。config_mcp.py 用的是同一条修法。
_session.trust_env = False


def _out(obj) -> str:
    """统一输出：正常返回 json 文本，HTTP 错误把状态码和正文原样带回。
    agent 只看到这串文本，所以错误必须说清「哪一步失败」，不能只给状态码。
    """
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


@mcp.tool()
def demand_submit(title: str,
                  detail: str = "",
                  severity: str = "minor",
                  category: str = "general",
                  module: str = "") -> str:
    """把一条对项目的不满 / 改进需求记进需求池（sa_demands 表）。

    什么时候用：你在干活过程中发现项目哪里别扭、难用、有 bug、或者有更省事的
    做法 —— 这类体感就该记下来，别只留在对话里。人在回家后会拉这张表来迭代项目。

    title（一句话，必填）：说清不满是什么。例如「自选行情接口要等 20 秒」。
    detail：补充说明哪里别扭、当时在做什么、影响了什么。写具体点，人才看得懂。
    severity：三档。blocker=功能根本不可用；major=明显影响效率或结果；
    minor=体验类、可以慢慢改。判断不了就填 minor。
    category：分类，建议用 api / ui / perf / bug / workflow / docs。
    module：涉及的模块名，如 trading_mcp / config_mcp / app.py / nanobot。

    返回记录的 id 和内容。记完就把 id 告诉用户，方便之后回查。
    """
    payload = {
        "title": (title or "").strip(),
        "detail": (detail or "").strip(),
        "severity": (severity or "minor").strip().lower(),
        "category": (category or "general").strip().lower(),
        "module": (module or "").strip(),
        "source": "agent",
    }
    if not payload["title"]:
        return _out({"ok": False, "error": "title 不能为空"})
    try:
        r = _session.post(f"{SA_BASE}/api/demands", json=payload, timeout=_TIMEOUT)
    except Exception as exc:
        return _out({"ok": False, "error": f"需求写入失败（连不上 {SA_BASE}）：{exc}"})
    if r.status_code != 200:
        return _out({"ok": False, "error": f"需求写入失败 HTTP {r.status_code}",
                     "body": r.text[:500]})
    return _out({"ok": True, "demand": r.json().get("demand", {}),
                 "hint": "已记入需求池，人回家后会拉取这张表来迭代。"})


@mcp.tool()
def demand_list(status: str = "",
                severity: str = "",
                limit: int = 20) -> str:
    """拉需求池里的记录（默认最近 20 条，按严重度 + 时间倒序）。

    status 过滤：open（待处理）/ planned（已排期）/ fixed（已修复）/ rejected（已否决）；
    留空 = 不过滤。severity 同理：blocker / major / minor，留空 = 不过滤。
    返回按严重度排序的列表，每条含 id / 标题 / 详情 / 状态 / 时间。
    """
    params = {}
    if status:
        params["status"] = status.strip().lower()
    if severity:
        params["severity"] = severity.strip().lower()
    try:
        params["limit"] = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        params["limit"] = 20
    try:
        r = _session.get(f"{SA_BASE}/api/demands", params=params, timeout=_TIMEOUT)
    except Exception as exc:
        return _out({"ok": False, "error": f"需求拉取失败（连不上 {SA_BASE}）：{exc}"})
    if r.status_code != 200:
        return _out({"ok": False, "error": f"需求拉取失败 HTTP {r.status_code}",
                     "body": r.text[:500]})
    data = r.json()
    return _out({"ok": True, "count": data.get("count", 0),
                 "items": data.get("items", [])})


@mcp.tool()
def demand_summary() -> str:
    """需求池概况：总数 + 按状态统计 + 按严重度统计。一眼看还有多少待办。"""
    try:
        r = _session.get(f"{SA_BASE}/api/demands/summary", timeout=_TIMEOUT)
    except Exception as exc:
        return _out({"ok": False, "error": f"需求汇总失败（连不上 {SA_BASE}）：{exc}"})
    if r.status_code != 200:
        return _out({"ok": False, "error": f"需求汇总失败 HTTP {r.status_code}",
                     "body": r.text[:500]})
    return _out({"ok": True, **r.json()})


if __name__ == "__main__":
    mcp.run()