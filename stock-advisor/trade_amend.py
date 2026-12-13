"""交易记录「矫正」—— 改**已经记下的那一笔**（2026-12-13 用户「除了记账，还要包含矫正」）。

背景
----
agent 记账（mcp/trading_mcp.py 的 trade_add）是从**截图 / 口述**里读数字的，
所以必然有偏差：成交时刻差几十秒、价看错、股数看错。已经落库之后，
必须有**改**的通道，而不是「删了重记」：

- 删了重记会丢**截图存证**（sa_trades.img_name 指向的文件会跟着删行一起清掉）；
- 会打乱 id（id 已经报给用户了）；
- 会丢掉原始时点（事后对账看不到「当时记的是几点」）。

红线
----
- 改的是**已经成交的事实**，所以必须由用户明确指令触发 + 写清理由（进留痕）；
- 改完必须**重放账本**：份额 / 方向 / 时刻变了，卖出不能超过持股 —— 非法就拒绝；
- 改完不能和另一笔撞成重复（同日 + 同向 + 同股数 + 同价）；
- 每次修改都留痕：`data/trade_amends.jsonl`（append-only）。
  **不建表** —— 改 schema 按 AGENTS.md §0 要先问用户。
- **股票代码不可改**：把一笔成交从一只票搬到另一只票等于两笔不同的成交语义。
  代码错了就删了重记（截图原件仍在 data/wx_media/，可以重新 adopt 挂存证）。

本模块**不 import app**（app 一 import 就连库建表），纯逻辑可离线单测。
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import broker_cash

BASE_DIR = Path(__file__).resolve().parent
AUDIT_PATH = BASE_DIR / "data" / "trade_amends.jsonl"

_LOCK = threading.Lock()

# 成交时刻拆分：日期部分与时刻部分各自可缺（缺哪半就沿用原来的）。
#   "2026-12-11 13:05:25" / "2026-12-11" / "13:05:25" / "13:05"
_TS_SPLIT_RE = re.compile(
    r"^\s*(?:(?P<d>\d{4}-\d{2}-\d{2})(?:[ T])?)?(?:(?P<t>\d{1,2}:\d{2}(?::\d{2})?))?\s*$")

# 北京时间（服务器是 Etc/UTC，留痕要让人看得懂）。
_BJT = timezone(timedelta(hours=8))


def ts_str(value) -> str:
    """把 datetime / 字符串归一成 "YYYY-MM-DD HH:MM:SS"（认不出就原样返回）。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    s = str(value or "").strip()
    if not s:
        return ""
    try:
        return broker_cash.norm_ts(s)
    except ValueError:
        return s


def split_ts(spec: str) -> tuple[str, str]:
    """拆 "日期 时间" → (日期, 时间)；缺哪半就返回空串（认不出返回 ("", "")）。"""
    m = _TS_SPLIT_RE.match(str(spec or ""))
    if not m:
        return "", ""
    return m.group("d") or "", m.group("t") or ""


def merge_ts(current, spec: str) -> tuple[str, str]:
    """把「新成交时刻」并到原时刻上 → (新时间串, 错误原因)。

    spec 允许四种形态（缺的半边沿用原记录）：
      - "2026-12-11 13:05:25"  整体替换；
      - "2026-12-11"          只换日期，时刻沿用原来的；
      - "13:05:25" / "13:05"  只换时刻，日期沿用原来的。
    """
    spec = str(spec or "").strip()
    if not spec:
        return "", "没给成交时刻"
    d, t = split_ts(spec)
    if not d and not t:
        return "", "成交时刻格式看不懂：YYYY-MM-DD[ HH:MM[:SS]] 或 HH:MM[:SS]"
    cur = ts_str(current)
    if not d:
        d = cur[:10]
    if not t:
        t = cur[11:19] if len(cur) >= 19 else "00:00:00"
    try:
        return broker_cash.norm_ts("%s %s" % (d, t)), ""
    except ValueError as exc:
        return "", "成交时刻不合法：%s" % exc


def shift_ts(current, delta_seconds: int) -> tuple[str, str]:
    """相对原时刻偏移若干秒 → (新时间串, 错误原因)。"""
    cur = ts_str(current)
    try:
        dt = datetime.strptime(cur, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return "", "原成交时刻看不懂：%s" % cur
    try:
        return (dt + timedelta(seconds=int(delta_seconds))).strftime("%Y-%m-%d %H:%M:%S"), ""
    except (TypeError, ValueError, OverflowError):
        return "", "偏移秒数不合法"


def normalize_patch(row: dict, patch: dict) -> tuple[dict, str]:
    """校验改动并算出**最终要写进库的字段** → (changes, 错误原因)。

    row   = 原来的那一行（trade_date / price / shares / side / note）；
    patch = 本次要改的字段（不给或 None = 不改）。

    规则：
      - 成交时刻：支持整串 / 只给日期 / 只给时刻 / 相对偏移秒数；
      - 价格 > 0、股数 > 0、方向 ∈ {buy, sell}、备注 ≤ 255 字；
      - 至少要真的改到一样东西，否则报错（别默默写回原值）。
    """
    changes: dict = {}
    before = {
        "trade_date": ts_str(row.get("trade_date")),
        "price": float(row.get("price") or 0),
        "shares": int(row.get("shares") or 0),
        "side": str(row.get("side") or ""),
        "note": str(row.get("note") or ""),
    }

    spec = str(patch.get("trade_date") or "").strip()
    delta = patch.get("delta_seconds") or 0
    if spec and delta:
        return {}, "成交时刻与偏移秒数只能给一个"
    if spec:
        new_ts, err = merge_ts(before["trade_date"], spec)
        if err:
            return {}, err
        if new_ts != before["trade_date"]:
            changes["trade_date"] = new_ts
    elif delta:
        new_ts, err = shift_ts(before["trade_date"], int(delta))
        if err:
            return {}, err
        if new_ts != before["trade_date"]:
            changes["trade_date"] = new_ts

    if patch.get("price") is not None:
        try:
            price = float(patch["price"])
        except (TypeError, ValueError):
            return {}, "价格必须是数字"
        if price <= 0:
            return {}, "价格必须大于 0"
        if abs(price - before["price"]) > 1e-9:
            changes["price"] = price

    if patch.get("shares") is not None:
        try:
            shares = int(patch["shares"])
        except (TypeError, ValueError):
            return {}, "股数必须是整数"
        if shares <= 0:
            return {}, "股数必须大于 0"
        if shares != before["shares"]:
            changes["shares"] = shares

    side = str(patch.get("side") or "").strip().lower()
    if side:
        if side not in ("buy", "sell"):
            return {}, "方向只能是 buy（买入）或 sell（卖出）"
        if side != before["side"]:
            changes["side"] = side

    if patch.get("note") is not None:
        note = str(patch["note"]).strip()
        if len(note) > 255:
            return {}, "备注超过 255 字"
        if note != before["note"]:
            changes["note"] = note

    if not changes:
        return {}, "这些值跟原来一样，没有要改的东西"
    return changes, ""


def describe_changes(before: dict, changes: dict) -> str:
    """一句中文复述（bot 直接念给用户听）：改了什么、从什么改成什么。"""
    labels = {"trade_date": "成交时刻", "price": "成交价", "shares": "股数",
              "side": "方向", "note": "备注"}
    old = {
        "trade_date": ts_str(before.get("trade_date")),
        "price": float(before.get("price") or 0),
        "shares": int(before.get("shares") or 0),
        "side": str(before.get("side") or ""),
        "note": str(before.get("note") or ""),
    }
    side_cn = {"buy": "买入", "sell": "卖出"}
    parts = []
    for k, v in changes.items():
        if k == "side":
            parts.append("%s：%s → %s" % (labels[k], side_cn.get(old[k], old[k]),
                                           side_cn.get(v, v)))
        elif k == "note":
            parts.append("%s：%s → %s" % (labels[k], old[k] or "（空）", v or "（空）"))
        else:
            parts.append("%s：%s → %s" % (labels[k], old[k], v))
    return "；".join(parts)


def find_duplicate(rows, exclude_id, target: dict):
    """改完之后会不会和该股**另一笔**撞成重复（同日 + 同向 + 同股数 + 同价）？

    口径与 mcp/trade_recorder.find_duplicate（记账时的查重）**刻意一致** ——
    同一笔成交的两种识别方式，drift 了就等于持仓算错。
    exclude_id = 正在改的那笔（自己不算撞自己）；target = 要改成的样子
    （code / day / side / shares / price）。
    返回撞上的那一行（没有就 None）。
    """
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        try:
            if int(r.get("id") or 0) == int(exclude_id or 0):
                continue
        except (TypeError, ValueError):
            pass
        if str(r.get("code") or "") != str(target.get("code") or ""):
            continue
        if str(r.get("trade_date") or "")[:10] != str(target.get("day") or "")[:10]:
            continue
        if str(r.get("side") or "").strip().lower() != str(target.get("side") or "").strip().lower():
            continue
        try:
            if int(r.get("shares") or 0) != int(target.get("shares") or 0):
                continue
            if abs(float(r.get("price") or 0) - float(target.get("price") or 0)) > 1e-6:
                continue
        except (TypeError, ValueError):
            continue
        return r
    return None


def append_audit(entry: dict) -> dict:
    """往 data/trade_amends.jsonl 追加一条修改留痕（append-only）。"""
    rec = dict(entry or {})
    rec.setdefault("ts", datetime.now(_BJT).isoformat(timespec="seconds"))
    line = json.dumps(rec, ensure_ascii=False)
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        with open(AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return rec


def read_audit(limit: int = 50) -> list:
    """读最近 N 条修改留痕（新的在后）。"""
    if not AUDIT_PATH.exists():
        return []
    with _LOCK:
        raw = AUDIT_PATH.read_text(encoding="utf-8")
    out = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
    n = max(1, min(int(limit or 50), 500))
    return out[-n:]
