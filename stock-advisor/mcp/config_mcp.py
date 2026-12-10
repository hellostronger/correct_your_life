"""config MCP server（stdio）—— nanobot 对话 agent 的平台配置读写工具。

2026-12-10 用户要求：「这个平台的所有配置都要接入 nanobot 机器人，
这样我就可以对话修改配置了」。

边界（与 trading_mcp / stock_mcp 的只读红线不同，这里**允许写**，但只限配置）：
  - 只碰 config.yaml 里 config_schema.py 声明的那些键 + 通知事件矩阵；
    一律经本机 8686 的 /api/config/schema、/api/config/all、/api/notify/events 读写。
  - 不 import app、不直接读写 yaml 文件、不碰数据库、不碰任何业务数据
    （持仓 / 成交 / 自选 / 策略都不在这个工具的范围内）。
  - 写入由后端既有校验兜底（类型 / 取值范围 / 枚举 / secret 掩码），
    非法值整批拒绝、一项都不落盘。
  - secret 项（api_key / 授权码之类）读不出真值，接口只回掩码；
    写空串或掩码 = 不修改（不会把真值冲掉）。

运行：venv python（mcp 包在 nanobot venv 里），由 nanobot serve 以 stdio 拉起：
    tools.mcpServers.config = {command: <venv>python.exe, args: [本文件]}
"""

from __future__ import annotations

import json
import os

import requests
from mcp.server.fastmcp import FastMCP

BASE = (os.environ.get("SA_APP_BASE") or "http://127.0.0.1:8686").rstrip("/")
TIMEOUT = float(os.environ.get("SA_MCP_TIMEOUT") or 40)
MAX_CHARS = int(os.environ.get("SA_MCP_MAX_CHARS") or 16000)

_session = requests.Session()
_session.trust_env = False   # 不走系统代理：本地 TUN 会把 127.0.0.1 也劫走

mcp = FastMCP("config", log_level="WARNING")


# ---------------------------------------------------------------- helpers

def _get(path: str):
    try:
        r = _session.get(BASE + path, timeout=TIMEOUT)
    except Exception as exc:
        return {"error": "主应用 8686 不可达: %s: %s" % (type(exc).__name__, exc)}
    if r.status_code != 200:
        return {"error": "HTTP %s: %s" % (r.status_code, r.text[:200])}
    try:
        return r.json()
    except Exception:
        return {"error": "响应不是合法 JSON"}


def _put(path: str, payload: dict):
    try:
        r = _session.put(BASE + path, json=payload, timeout=TIMEOUT)
    except Exception as exc:
        return {"error": "主应用 8686 不可达: %s: %s" % (type(exc).__name__, exc)}
    if r.status_code != 200:
        detail = r.text[:300]
        try:
            detail = r.json().get("detail", detail)
        except Exception:
            pass
        return {"error": "HTTP %s: %s" % (r.status_code, detail)}
    try:
        return r.json()
    except Exception:
        return {"error": "响应不是合法 JSON"}


def _out(obj) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    if len(s) <= MAX_CHARS:
        return s
    return s[:MAX_CHARS] + "…[截断，原 %d 字符]" % len(s)


def _sections_map() -> dict:
    """段名 -> 该段的模式（/api/config/schema，不含 hidden 字段）。"""
    data = _get("/api/config/schema")
    if isinstance(data, dict) and data.get("error"):
        return {}
    out = {}
    for sec in (data or {}).get("sections") or []:
        out[sec.get("section")] = sec
    return out


def _rows_map() -> dict:
    """段名 -> 该段的当前值（/api/config/all；secret 项只回掩码）。"""
    data = _get("/api/config/all")
    if isinstance(data, dict) and data.get("error"):
        return {}
    out = {}
    for sec in (data or {}).get("sections") or []:
        out[sec.get("section")] = sec
    return out


def _parse_value(raw: str):
    """把 agent 传来的字符串转成合适的类型：5 → int、true → bool、a,b → list。"""
    s = (raw or "").strip()
    if s == "":
        return ""
    try:
        return json.loads(s)
    except Exception:
        return s


def _light_check(f: dict, val) -> str:
    """按模式做一次轻量校验（dry_run 也能提前拦下明显不对的值）。

    真正的权威校验在后端 PUT /api/config/all（config_schema.coerce），
    这里只是让 agent 在「先看再改」阶段就能拿到可读的拒绝理由。
    """
    key = f.get("key")
    t = f.get("type", "str")
    if t == "bool":
        if not isinstance(val, bool):
            return "%s 需要 true / false" % key
        return ""
    if t == "int":
        if isinstance(val, bool) or not isinstance(val, int):
            return "%s 需要整数" % key
    elif t == "float":
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return "%s 需要数字" % key
    if t in ("int", "float"):
        lo, hi = f.get("min"), f.get("max")
        if lo is not None and val < lo:
            return "%s 不能小于 %s" % (key, lo)
        if hi is not None and val > hi:
            return "%s 不能大于 %s" % (key, hi)
    if t == "list" and not isinstance(val, list):
        return "%s 需要列表（写成 [\"a\",\"b\"] 或 a,b）" % key
    return ""


def _field_meta(section: str, key: str):
    """(段的模式 dict, 字段 dict, 该段全部字段名列表)；找不到返回 (None, None, [])。"""
    schemas = _sections_map()
    meta = schemas.get(section)
    if not meta:
        return None, None, list(schemas.keys())
    fields = {f.get("key"): f for f in (meta.get("fields") or [])}
    f = fields.get(key)
    return f, meta, list(fields.keys())


# ---------------------------------------------------------------- 工具

@mcp.tool()
def config_sections(section: str = "") -> str:
    """列出平台全部可配置项（config.yaml 声明的那些，31 个段）。

    不给 section：只列目录——段名 + 每个字段的「键名｜中文名｜类型」，
    用来回答「这个平台有哪些东西能改」「XX 配置在哪一段」。
    给 section：那一段的完整字段（当前值 / 默认值 / 取值范围 / 中文说明），
    动手改之前先把语义看清楚。

    写入时用的键名就是这里列出的 key（形如 alerts.days），
    **不要自己编键名**——键名不在清单里，说明那一项没开放给对话改。
    """
    sec = (section or "").strip()
    schemas = _sections_map()
    if not schemas:
        return _out({"error": "拿不到配置模式（主应用 8686 可能没起）"})
    if not sec:
        out = []
        for name, meta in schemas.items():
            fields = meta.get("fields") or []
            out.append({
                "section": name,
                "label": meta.get("label", name),
                "fields": ["%s｜%s｜%s" % (f.get("key"), f.get("label", f.get("key")),
                                            f.get("type", "str")) for f in fields],
            })
        return _out({"sections": out})
    meta = schemas.get(sec)
    if not meta:
        return _out({"error": "没有这一段：%s" % sec, "sections": list(schemas.keys())})
    rmap = {f.get("key"): f for f in ((_rows_map().get(sec) or {}).get("rows") or [])}
    fields = []
    for f in meta.get("fields") or []:
        cur = rmap.get(f.get("key")) or {}
        fields.append({
            "key": f.get("key"), "label": f.get("label", f.get("key")),
            "type": f.get("type", "str"),
            "value": cur.get("value", ""),
            "has_value": cur.get("has_value", False),
            "is_default": cur.get("is_default", True),
            "default": f.get("default"), "min": f.get("min"), "max": f.get("max"),
            "secret": f.get("secret", False),
            "help": (f.get("help") or "")[:400],
        })
    return _out({"section": sec, "label": meta.get("label", sec),
                 "help": (meta.get("help") or "")[:600], "fields": fields})


@mcp.tool()
def config_get(section: str, key: str = "") -> str:
    """读配置当前值。section 必填（如 alerts / notify / schedule / llm / paper），
    key 留空就读整段。

    敏感项（api_key、授权码之类）读出来是空的——接口只回掩码，这是有意的；
    别把「空」说成「没配」，也别拿掩码当新值写回去。
    """
    sec = (section or "").strip()
    if not sec:
        return _out({"error": "section 不能为空（先用 config_sections 看有哪些段）"})
    rows = _rows_map()
    rsec = rows.get(sec)
    if not rsec:
        return _out({"error": "没有这一段：%s" % sec, "sections": list(rows.keys())})
    out = []
    for r in (rsec.get("rows") or []):
        if key and r.get("key") != key:
            continue
        out.append({
            "key": r.get("key"), "label": r.get("label", r.get("key")),
            "type": r.get("type", "str"),
            "value": r.get("value", ""),
            "has_value": r.get("has_value", False),
            "is_default": r.get("is_default", True),
            "secret": r.get("secret", False),
            "help": (r.get("help") or "")[:300],
        })
    if key and not out:
        return _out({"error": "这一段没有字段 %s" % key,
                     "valid_keys": [r.get("key") for r in (rsec.get("rows") or [])]})
    return _out({"section": sec, "label": rsec.get("label", sec), "fields": out})


@mcp.tool()
def config_set(section: str, key: str, value: str, dry_run: bool = False) -> str:
    """改一个配置项（限 config.yaml 声明范围内的键）。

    顺序：config_sections 拿准确键名 → config_get 看旧值 →
    向用户复述「旧值 → 新值」→ 再调这个工具 → 把返回的 old_value/new_value 复述给他。

    dry_run=True 只回「会改成什么」，不落盘（确认无误后再用 dry_run=false 调一次）。
    真正写入由后端校验（类型 / 范围 / 枚举），不合格整批拒绝、什么都不改。
    敏感项写空 = 不修改。
    """
    sec = (section or "").strip()
    k = (key or "").strip()
    if not sec or not k:
        return _out({"error": "section 和 key 都要给"})
    f, _meta, valid = _field_meta(sec, k)
    if f is None:
        return _out({"error": "没有这个配置项：%s.%s" % (sec, k), "valid_keys": valid})
    parsed = _parse_value(value)
    err = _light_check(f, parsed)
    if err:
        return _out({"error": err, "field": "%s.%s" % (sec, k),
                     "type": f.get("type"), "min": f.get("min"), "max": f.get("max")})
    rmap = {x.get("key"): x for x in ((_rows_map().get(sec) or {}).get("rows") or [])}
    cur = rmap.get(k) or {}
    old = cur.get("value", "")
    if dry_run:
        return _out({"ok": True, "dry_run": True, "written": [],
                     "field": "%s.%s" % (sec, k), "label": f.get("label", k),
                     "old_value": old, "new_value": parsed,
                     "help": (f.get("help") or "")[:300],
                     "note": "dry_run：没有写盘。确认无误后把 dry_run 设为 false 再调一次。"})
    res = _put("/api/config/all", {"values": {sec: {k: parsed}}})
    if isinstance(res, dict) and res.get("error"):
        return _out({"error": res["error"], "field": "%s.%s" % (sec, k),
                     "label": f.get("label", k),
                     "old_value": old, "new_value": parsed})
    return _out({"ok": True, "dry_run": False,
                 "written": (res or {}).get("written", []),
                 "skipped": (res or {}).get("skipped", []),
                 "field": "%s.%s" % (sec, k), "label": f.get("label", k),
                 "old_value": old, "new_value": parsed,
                 "help": (f.get("help") or "")[:300]})


@mcp.tool()
def notify_events(event: str = "", channels: str = "", all_channels: str = "") -> str:
    """通知事件矩阵：哪些事件发微信 / 发邮件。

    event 留空：列出全部事件及当前开关（形如 wx:1,email:0）。
    给 event 且给 channels（如 "wx=1,email=0"）：改这一个事件的渠道开关。
    给 all_channels（如 "wx=off" 或 "wx=on,email=off"）：整列全开/全关（留空 = 不动）。

    渠道总开关（微信/邮件本身开不开）在 notify 段，用 config_set 改。
    """
    data = _get("/api/notify/events")
    if isinstance(data, dict) and data.get("error"):
        return _out({"error": data["error"]})
    ev = (event or "").strip()
    allch = (all_channels or "").strip()
    ch = (channels or "").strip()
    if allch:
        flags = {}
        for part in allch.split(","):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, _, val = part.partition("=")
            flags[name.strip()] = val.strip().lower() in ("1", "true", "on", "yes")
        if not flags:
            return _out({"error": "all_channels 格式不对（例：wx=off,email=on）"})
        res = _put("/api/notify/events/bulk", {"all": flags})
        if isinstance(res, dict) and res.get("error"):
            return _out({"error": res["error"]})
        return _out({"ok": True, "changed": "整列开关", "flags": flags})
    if ev and ch:
        flags = {}
        for part in ch.split(","):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, _, val = part.partition("=")
            flags[name.strip()] = val.strip().lower() in ("1", "true", "on", "yes")
        if not flags:
            return _out({"error": "channels 格式不对（例：wx=1,email=0）"})
        res = _put("/api/notify/events/" + ev, {"on": flags})
        if isinstance(res, dict) and res.get("error"):
            return _out({"error": res["error"], "event": ev})
        return _out({"ok": True, "event": ev, "on": flags})
    groups = []
    for g in (data or {}).get("groups") or []:
        rows = []
        for r in g.get("rows") or []:
            on = r.get("on") or {}
            rows.append("%s｜%s｜wx:%s,email:%s" % (
                r.get("key"), r.get("label", r.get("key")),
                1 if on.get("wx") else 0, 1 if on.get("email") else 0))
        # /api/notify/events 的分组对象里，标题字段就叫 "group"（不是 label/key）
        groups.append({"group": g.get("group") or g.get("label") or g.get("key"), "rows": rows})
    if ev:
        for g in groups:
            for row in g.get("rows") or []:
                if row.split("｜")[0] == ev:
                    return _out({"event": ev, "row": row,
                                 "channels": (data or {}).get("channels")})
        return _out({"error": "没有这个通知事件：%s" % ev})
    return _out({"channels": (data or {}).get("channels"), "groups": groups})


if __name__ == "__main__":
    mcp.run()
