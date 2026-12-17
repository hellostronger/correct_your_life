"""交易记账的纯逻辑（mcp/trade_recorder.py）—— 不依赖 fastmcp/requests，可离线单测。

为什么单独一个文件：mcp/trading_mcp.py 顶部 import fastmcp，离线环境装不上
就没法跑测试。把「参数归一 / 校验 / 查重 / 复述」这些纯计算拆出来单独测，
和仓库里其它 *_test.py 一个路子（**绝不 import app**：app 一 import 就连库建表）。

记账写的是 sa_trades 实盘流水 —— 记错了会污染持仓/盈亏/做T口径，
所以校验宁严勿松：**看不清、缺字段就报错，别猜**。
"""

from __future__ import annotations

import re

# 方向别名：bot 从截图/口语里读出来的可能是「卖出」「SELL」「卖掉」…
SIDE_ALIASES = {
    "buy": "buy", "b": "buy", "买入": "buy", "买": "buy", "买进": "buy", "建仓": "buy",
    "sell": "sell", "s": "sell", "卖出": "sell", "卖": "sell", "卖掉": "sell",
    "清仓": "sell", "减仓": "sell",
}

_CODE_RE = re.compile(r"^\d{4,6}$")
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def norm_side(side: str) -> str:
    """'卖出' / 'SELL' / 'sell' → 'sell'；认不出来返回空串（调用方要报错，别猜）。"""
    return SIDE_ALIASES.get(str(side or "").strip().lower(), "")


def norm_code(code: str) -> str:
    """代码归一：去空格与市场前缀（HK.00100 / SH600000），只留数字。"""
    s = str(code or "").strip().upper()
    s = re.sub(r"^(HK|SH|SZ|BJ)[.:]?", "", s)
    return re.sub(r"[^0-9]", "", s)


def build_payload(code: str, side: str, shares, price,
                  trade_date: str = "", note: str = "", img_name: str = "") -> tuple:
    """校验并拼出 POST /api/trades 的载荷。

    返回 (payload, "") 或 ({}, 错误原因)。**任何一项不对就报错**，不替用户补默认值。
    """
    c = norm_code(code)
    if not _CODE_RE.match(c):
        return {}, "代码格式不对：A股 6 位数字、港股 4-5 位数字（HK. 前缀要去掉）"
    sd = norm_side(side)
    if not sd:
        return {}, "方向不对：buy（买入）或 sell（卖出）"
    try:
        sh = int(shares)
    except (TypeError, ValueError):
        return {}, "股数必须是整数"
    if sh <= 0:
        return {}, "股数必须大于 0"
    try:
        pr = float(price)
    except (TypeError, ValueError):
        return {}, "成交价必须是数字"
    if pr <= 0:
        return {}, "成交价必须大于 0"
    d = str(trade_date or "").strip()
    if d and not _DATE_RE.match(d):
        return {}, "成交日期要用 YYYY-MM-DD（截图上只有日期就写日期）"
    return {"code": c, "side": sd, "shares": sh, "price": pr,
            "trade_date": d, "note": str(note or "").strip()[:200],
            "img_name": str(img_name or "").strip()}, ""


def row_day(row: dict) -> str:
    """从流水行取日期部分（trade_date 可能是 '2026-12-11 13:05:25' 或 ISO 串）。"""
    return str(row.get("trade_date") or "")[:10]


def find_duplicate(rows, payload: dict):
    """查重：同日 + 同方向 + 同股数 + 同价 → 认为是同一笔，别重复记。

    返回那一行（没有就 None）。**宁可漏判也不误判**：宁可让用户自己确认一次，
    也不要把他已经记过的成交再记一遍（那会让持仓/盈亏算错）。
    """
    day = str(payload.get("trade_date") or "")[:10]
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if str(r.get("code") or "") != payload["code"]:
            continue
        if row_day(r) != day:
            continue
        if str(r.get("side") or "").strip().lower() != payload["side"]:
            continue
        try:
            if int(r.get("shares") or 0) != int(payload["shares"]):
                continue
            if abs(float(r.get("price") or 0) - float(payload["price"])) > 1e-6:
                continue
        except (TypeError, ValueError):
            continue
        return r
    return None


def describe(payload: dict) -> str:
    """一句中文复述（bot 直接念给用户听）。"""
    side = "买入" if payload.get("side") == "buy" else "卖出"
    d = str(payload.get("trade_date") or "")[:10] or "今天"
    return "%s %s %s股@%s（%s）" % (payload.get("code"), side, payload.get("shares"),
                                    payload.get("price"), d)
