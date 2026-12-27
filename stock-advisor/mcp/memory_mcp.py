"""jq-memory MCP 桥：把 jq-memory 的 5 个记忆工具接进 nanobot（微信机器人）。

为什么是 Python 桥，而不是直接跑 jq-memory 自带的 Node MCP server：
jq-memory 官方 MCP server 是 Node 程序；生产镜像是 python:3.12.14（容器内没有 node）。
为一个记忆层给交易机器人装 Node，等于把 npm 源/镜像源拉进发版关键路径 ——
AGENTS.md 里那几起发版事故（WebUI 打包下 Bun、pip 撞超时）都是这么来的。
所以改成：**jq-memory 网关单独跑一个 node:22-alpine 容器**，本文件用 FastMCP
把同样的 5 个工具代理过去。容器里只需要 requests（nanobot venv 已装）。
好处是**故障隔离**：记忆层挂了只是这 5 个工具报错，机器人其它照常用。

生产拓扑（101）：
    宿主 172.17.0.1:8787  ←── jq-memory 容器（--network host，只绑 docker0 IP，不暴露公网）
        ↑ HTTP
    stock-advisor 容器 → nanobot → stdio 拉起本文件 → tools.mcpServers.jq

配置（nanobot config.json 的 tools.mcpServers.jq.env）：
    JQ_MEMORY_URL     网关地址，默认 http://172.17.0.1:8787
    JQ_MEMORY_TOKEN   网关令牌（对应网关 auth.yaml 里那条）
    JQ_MEMORY_TIMEOUT 单次请求超时秒，默认 15

铁律：主体不进参数。工具入参里**没有** owner / user_id / tenant_id ——
身份只由令牌决定（网关侧按 token 解析主体）。要指定别人的作用域没有入口。

⚠️ 错误必须与「没有记忆」严格区分：
    网关挂了/超时 → "[记忆层不可用] ..."
    查得到但为空 → "[记忆] 当前范围内没有可召回的条目。"
    机器人把前者说成后者 = 假事实（AGENTS.md：工具超时 ≠ 引擎没跑，同一条纪律）。
"""
from __future__ import annotations

import json
import os

import requests
from mcp.server.fastmcp import FastMCP

# 网关地址：生产是宿主的 docker0 IP（容器能访问，公网访问不到）
BASE = (os.environ.get("JQ_MEMORY_URL") or "http://172.17.0.1:8787").rstrip("/")
TOKEN = os.environ.get("JQ_MEMORY_TOKEN") or ""
TIMEOUT = float(os.environ.get("JQ_MEMORY_TIMEOUT") or 15)
MAX_CHARS = int(os.environ.get("JQ_MEMORY_MAX_CHARS") or 20000)

# 允许的分类（与 jq-memory 的 Classification 对齐）
_CLASSES = ("public", "internal", "secret")
# 允许的记忆类型
_KINDS = ("fact", "preference", "decision", "procedure", "episode")
# 身份字段：出现在入参里一律拒收（jq-memory 的铁律：主体不进参数）
_IDENTITY_FIELDS = ("owner", "tenant_id", "tenantId", "user_id", "userId", "principal")

mcp = FastMCP("jq", log_level="WARNING")

_session = requests.Session()
# 不走系统代理：本地 TUN 会把内网地址一起劫走（config_mcp.py 同款处理）
_session.trust_env = False


# ---------------------------------------------------------------- helpers

def _cap(text: str) -> str:
    if len(text) <= MAX_CHARS:
        return text
    return text[:MAX_CHARS] + "…[截断，原 %d 字符]" % len(text)


def _unavailable(exc: Exception) -> str:
    """网关不可达/超时 —— 必须让机器人一眼看出这是故障，不是「没有记忆」。"""
    return "[记忆层不可用] jq-memory 网关 %s 不可达（%s: %s）。这是故障，不是「没有记忆」；"            "要说「记忆层查不到」，不要据此断言「没有相关记忆」。" % (
               BASE, type(exc).__name__, exc)


def _http_error(status: int, body: str) -> str:
    return "[记忆层报错] HTTP %s: %s" % (status, (body or "")[:300])


def _call(method: str, path: str, payload: dict | None = None) -> dict:
    """调网关。返回 {'ok': True, data': ...} 或 {'ok': False, 'error': ...}。"""
    if not TOKEN:
        return {"ok": False, "error": "[记忆层不可用] 没配 JQ_MEMORY_TOKEN，网关鉴权会被拒收。"}
    headers = {"content-type": "application/json", "authorization": "Bearer " + TOKEN}
    url = BASE + path
    try:
        if method == "GET":
            r = _session.get(url, headers=headers, timeout=TIMEOUT)
        else:
            r = _session.request(method, url, headers=headers, json=payload or {}, timeout=TIMEOUT)
    except Exception as exc:
        return {"ok": False, "error": _unavailable(exc)}
    if r.status_code != 200:
        detail = r.text or ""
        try:
            parsed = r.json()
            detail = parsed.get("message") or parsed.get("error") or json.dumps(parsed, ensure_ascii=False)
        except Exception:
            pass
        return {"ok": False, "error": _http_error(r.status_code, detail)}
    try:
        return {"ok": True, "data": r.json()}
    except Exception:
        return {"ok": False, "error": "[记忆层报错] 响应不是合法 JSON"}


def _reject_identity(kwargs: dict) -> str | None:
    for field in _IDENTITY_FIELDS:
        if field in kwargs:
            return "[记忆层报错] 工具入参里不允许出现身份字段: %s（身份只由令牌决定）" % field
    return None


# ---------------------------------------------------------------- 工具

@mcp.tool()
def memory_recall(query: str, top_k: int = 16, budget_tokens: int = 2500,
                  block_style: str = "full", as_of: int | None = None) -> str:
    """在当前主体可见范围内召回记忆，返回带来源的记忆块。

    不接受指定别人空间的参数（没有 owner / user_id / tenant_id 这类入参）。
    as_of 传时间戳走历史视图，回答「当时是什么」。
    """
    err = _reject_identity(locals())
    if err:
        return err
    body = {"query": query, "top_k": top_k, "budget_tokens": budget_tokens, "block_style": block_style}
    if as_of is not None:
        body["as_of"] = as_of
    res = _call("POST", "/v1/recall", body)
    if not res["ok"]:
        return res["error"]
    data = res["data"]
    entries = data.get("entries") or []
    if not entries:
        return "[记忆] 当前范围内没有可召回的条目。"
    block = data.get("block") or ""
    if data.get("truncated"):
        block += "\n[记忆块被 token 预算裁剪了（used_tokens=%s / budget=%s）；要更全就调大 top_k 或 budget_tokens，或换更具体的检索词]" % (
            data.get("used_tokens"), data.get("budget_tokens"))
    return _cap(block)


@mcp.tool()
def memory_remember(text: str, scope: str, source_event: str, kind: str = "fact",
                     subject: str | None = None, predicate: str | None = None,
                     object: str | None = None, ttl_ms: int | None = None) -> str:
    """写入一条事实。条目的属主与密级由服务端按令牌身份打上。

    不接受 owner / tenant_id 之类的身份参数。
    同一 subject + predicate 再写一次不同取值，服务端自动顶替旧值（旧值留档可查）。
    """
    err = _reject_identity(locals())
    if err:
        return err
    if kind not in _KINDS:
        return "[记忆层报错] kind 只能是: %s" % ", ".join(_KINDS)
    body = {"content": text, "scope": scope, "kind": kind, "source_event": source_event}
    if subject is not None:
        body["subject"] = subject
    if predicate is not None:
        body["predicate"] = predicate
    if object is not None:
        body["object"] = object
    if ttl_ms is not None:
        body["ttl_ms"] = ttl_ms
    res = _call("POST", "/v1/facts", body)
    if not res["ok"]:
        return res["error"]
    data = res["data"]
    out = "已写入 %s（%s，状态=%s，作用域=%s）" % (
        data.get("id"), data.get("op"), data.get("status"), data.get("scope"))
    if data.get("status") == "pending":
        out += "。注意：状态是 pending（共享层提议待人工批准），现在还召回不到它。"
    conflicts = data.get("conflicts") or []
    if conflicts:
        out += "。注意：与 %d 条可见记忆存在分歧（并列保留，未自动裁决）：%s" % (
            len(conflicts), "；".join(str(c.get("content"))[:80] for c in conflicts[:3]))
    return out


@mcp.tool()
def memory_forget(id: str | None = None, subject: str | None = None,
                  predicate: str | None = None) -> str:
    """软删一条记忆并留审计。可用 id，或用 subject + predicate 定位。不提供全库清空。"""
    err = _reject_identity(locals())
    if err:
        return err
    target = id
    if not target:
        if not subject or not predicate:
            return "[记忆层报错] 需要 id，或同时给出 subject 与 predicate"
        found = _call("GET", "/v1/facts?subject=%s&predicate=%s" % (subject, predicate))
        if not found["ok"]:
            return found["error"]
        facts = found["data"].get("facts") or []
        if not facts:
            return "[记忆] 没有匹配的条目。"
        target = facts[0].get("id")
    res = _call("DELETE", "/v1/facts/" + str(target))
    if not res["ok"]:
        return res["error"]
    return "已软删 %s" % res["data"].get("id")


@mcp.tool()
def memory_history(subject: str, predicate: str, as_of: int | None = None) -> str:
    """历史视图，回答「当时是什么」。不返回被删除的条目。

    as_of 缺省 = 现在（当前视图，只剩当前值）；要看旧值必须给历史时间点。
    """
    err = _reject_identity(locals())
    if err:
        return err
    body = {"subject": subject, "predicate": predicate}
    if as_of is not None:
        body["as_of"] = as_of
    res = _call("POST", "/v1/history", body)
    if not res["ok"]:
        return res["error"]
    entries = res["data"].get("entries") or []
    if not entries:
        return "[记忆] 该时点没有对应记录。"
    lines = ["- %s [scope=%s]" % (e.get("content"), e.get("scope")) for e in entries]
    return _cap("\n".join(lines))


@mcp.tool()
def memory_whoami() -> str:
    """返回当前主体、可读作用域、可写作用域与密级上限。不返回其他主体的存在。"""
    err = _reject_identity(locals())
    if err:
        return err
    res = _call("GET", "/v1/whoami")
    if not res["ok"]:
        return res["error"]
    data = res["data"]
    return "\n".join([
        "主体: %s（%s，租户 %s）" % (data.get("principal"), data.get("kind"), data.get("tenant")),
        "角色: %s" % ", ".join(data.get("roles") or []),
        "可读作用域: %s" % ", ".join(data.get("readableScopes") or []),
        "可写作用域: %s" % ", ".join(data.get("writableScopes") or []),
        "密级上限: %s" % data.get("maxClassification"),
    ])


if __name__ == "__main__":
    mcp.run()
