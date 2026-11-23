"""分钟级蜡烛K线：具体股票 × 具体日期（2026-11-23，用户裁决「获取过的落库」）。

数据链（2026-11-23 二次裁决「加开关：本地请求还是远程获取，默认远程」）：
    src=remote（默认）: 本机 app → 101 data_service /kline（klt=5/15/30/60，
                        source=sina 新浪 A 股）→ 滚动窗口 1023 根按日期过滤。
                        港股/1分钟：101 侧无源，明确报错。
    src=local:         本机 app 直连东财 push2his（用户裁决开关放开这一个用途；
                        101 出口东财被封锁、本机实测可用）。A+港均支持，任意
                        历史日期（klt=1 仍仅最近交易日，东财忽略 beg）。
    两种模式落同一张 sa_kline_minute（source 标 sina/em），历史日期库命中
    即回（不再请求）；当天/refresh=1 重拉 upsert 覆盖。

口径（勿改）：
    bars 每根 = {t:"HH:MM", o, h, l, c, v, amt}；f51 兼容 16/19 位两种时间戳。
    窗口（remote/sina）：5分钟≈1个月 / 15分钟≈3个月 / 30分钟≈半年 / 60分钟≈1年；
    local/em 更长（东财 beg/end 历史定位生效）。窗口外或非交易日 → 明确报错。

deps 注入（不 import app / psycopg2；conn 由调用方给）：
  "fetch": (code, klt, date, src) -> {"lines": [...], "source": "sina"|"em"}
  "names": (codes) -> {code: name}
  "conn":  psycopg2 连接或 None（None = 不落库，纯计算离线可测）
"""
from __future__ import annotations

import re
from datetime import datetime

# 分钟档白名单：1 分钟东财侧仅最近交易日（beg 被忽略），新浪无 1 分钟档
KLT_MINUTE = (5, 15, 30, 60)
SRC_MODES = ("remote", "local")

DDL = """
-- 分钟级蜡烛K线（2026-11-23）：新浪源（经101）拉取后落库，重复查看不再请求。
-- 当天日期每次重拉覆盖（盘中 bar 在变）；bar_time 用 TIMESTAMP（时间戳升级惯例）。
CREATE TABLE IF NOT EXISTS sa_kline_minute (
  code VARCHAR(8) NOT NULL,
  klt INTEGER NOT NULL,
  bar_time TIMESTAMP NOT NULL,
  open NUMERIC(14,4),
  high NUMERIC(14,4),
  low NUMERIC(14,4),
  close NUMERIC(14,4),
  volume NUMERIC(20,2),
  amount NUMERIC(20,2),
  source VARCHAR(8) NOT NULL DEFAULT 'sina',
  fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (code, klt, bar_time)
);
CREATE INDEX IF NOT EXISTS idx_sa_kline_minute_day ON sa_kline_minute (code, klt, bar_time);
"""

_CODE_RE = re.compile(r"\d{5,8}")


def parse_bars(lines, date: str) -> list[dict]:
    """101 /kline 的 "YYYY-MM-DD HH:MM,开,收,高,低,量,额" 行 → bars。

    日期不符的行丢弃（双保险：服务端已按日期过滤，这里防窗口漂移）；
    坏行跳过；f51 服务端已剥秒（16 位 "YYYY-MM-DD HH:MM"），若带秒也兼容。
    """
    bars: list[dict] = []
    for ln in lines or []:
        parts = str(ln).split(",")
        if len(parts) < 7:
            continue
        stamp = parts[0][:16]
        if len(stamp) == 19:                    # "YYYY-MM-DD HH:MM:SS" → 剥秒
            stamp = stamp[:16]
        if stamp[:10] != date:
            continue
        try:
            # EM CSV 字段序：f52开 f53收 f54高 f55低 —— 别按「开高低收」想当然
            o, c, h, l = (float(parts[1]), float(parts[2]),
                          float(parts[3]), float(parts[4]))
            v, amt = float(parts[5]), float(parts[6])
        except ValueError:
            continue
        if not (o > 0 and c > 0):
            continue
        bars.append({"t": stamp[11:], "o": o, "h": h, "l": l, "c": c,
                     "v": v, "amt": amt})
    bars.sort(key=lambda b: b["t"])
    return bars


# ---------------- 落库（conn 由调用方给，模块不碰 psycopg2） ----------------

_DB_COLS = ("bar_time", "open", "high", "low", "close", "volume", "amount")


def load_db_bars(conn, code: str, klt: int, date: str) -> list[dict] | None:
    """库里的某日 bars（升序）；无连接/无行返回 None（None=需要去拉）。"""
    if conn is None:
        return None
    with conn.cursor() as cur:
        cur.execute(
            "SELECT bar_time::text, open::float8, high::float8, low::float8,"
            " close::float8, volume::float8, amount::float8, source"
            " FROM sa_kline_minute WHERE code = %s AND klt = %s"
            " AND bar_time::date = %s::date ORDER BY bar_time",
            (code, int(klt), date))
        rows = cur.fetchall()
    if not rows:
        return None
    return [{"t": str(r[0])[11:16], "o": r[1], "h": r[2], "l": r[3], "c": r[4],
             "v": r[5], "amt": r[6], "_src": r[7]} for r in rows]


def save_db_bars(conn, code: str, klt: int, bars: list[dict],
                 source: str = "sina") -> int:
    """upsert 某日的 bars（当天重拉覆盖）。返回写入行数；conn None = 跳过。"""
    if conn is None or not bars:
        return 0
    n = 0
    with conn.cursor() as cur:
        for b in bars:
            cur.execute(
                "INSERT INTO sa_kline_minute (code, klt, bar_time,"
                " open, high, low, close, volume, amount, source)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (code, klt, bar_time) DO UPDATE SET"
                " open = EXCLUDED.open, high = EXCLUDED.high,"
                " low = EXCLUDED.low, close = EXCLUDED.close,"
                " volume = EXCLUDED.volume, amount = EXCLUDED.amount,"
                " source = EXCLUDED.source, fetched_at = now()",
                (code, int(klt), f"{b['_date']} {b['t']}:00",
                 b["o"], b["h"], b["l"], b["c"], b["v"], b["amt"], source))
            n += 1
    return n


# ---------------- 主流程 ----------------

def build_candle(deps: dict, code: str, klt: int, date: str,
                 today: str | None = None, refresh: bool = False,
                 conn=None, src: str = "remote") -> dict:
    """分钟K线主入口。历史日期库命中即回；当天/refresh 重拉并落库。"""
    bad = {"ok": False, "code": code, "date": date, "klt": klt, "bars": []}
    code = str(code or "").strip()
    if not _CODE_RE.fullmatch(code):
        return {**bad, "error": "代码格式不对（5~8 位数字）"}
    src = str(src or "remote").strip().lower()
    if src not in SRC_MODES:
        return {**bad, "error": "src 只能是 remote（经101新浪）或 local（直连东财）"}
    try:
        klt = int(klt)
    except (TypeError, ValueError):
        return {**bad, "error": "klt 必须是整数"}
    if klt not in KLT_MINUTE:
        return {**bad, "error": "klt 只支持 5/15/30/60（分钟）。"
                                "新浪无 1 分钟档，秒级分笔无公开通道"}
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return {**bad, "error": "date 格式应为 YYYY-MM-DD"}
    today = today or date

    from_cache = False
    fetched_source = "sina" if src == "remote" else "em"
    if date < today and not refresh:
        rows = load_db_bars(conn, code, klt, date)
        if rows:
            from_cache = True
            bars = rows
    if not from_cache:
        try:
            res = deps["fetch"](code, klt, date, src) or {}
            lines, fetched_source = res.get("lines") or [], res.get("source") or fetched_source
        except Exception as exc:
            return {**bad, "error": f"{src} 取数失败: {exc}"}
        bars = parse_bars(lines, date)
        if not bars:
            return {**bad, "error":
                    "该日期在数据窗口之外或非交易日"
                    "（remote/新浪窗口随周期：5分钟≈最近1个月/15分钟≈3个月/"
                    "30分钟≈半年/60分钟≈1年；local/东财窗口更长；"
                    "1 分钟档两源都仅最近交易日）"}
        for b in bars:
            b["_date"] = date
        try:
            save_db_bars(conn, code, klt, bars, source=fetched_source)
        except Exception as exc:            # 落库失败不影响展示，只打日志由调用方兜
            return {**bad, "error": f"落库失败（展示不受影响）: {exc}"}

    names = {}
    try:
        names = deps["names"]([code]) or {}
    except Exception:
        names = {}
    return {
        "ok": True, "code": code, "name": names.get(code, code),
        "date": date, "klt": klt, "bars": bars,
        "from_cache": from_cache, "source": "db" if from_cache else fetched_source,
        "src_mode": src,
    }
