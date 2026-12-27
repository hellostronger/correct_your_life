# -*- coding: utf-8 -*-
"""事件日历（AI 模型：发布 / 开源 / 权重可下载 / 仓库上线）——**带原链接与原发稿时刻**。

为什么要有这张表（2026-12-28 用户定调「我们后面保留原链接把」）：
  事件日之前只散在报告和聊天里。库里只有 `sa_news` 的**聚合**新闻：
  url 是有的，但 (a) publish_time 曾经错 8 小时 / 错交易日；
  (b) **没有口径区分** —— 「官方宣布」「代码开源」「权重真能下载」
      「仓库先上线」被混成同一种事件。
  而这四种口径的**市场含义完全不同**（实测见 note）：
      · 仓库先上线（发布前兆）→ 股价当天就动（M4 +19.14%、H3-Image +10.11%）
      · 权重可下载 → 可能暴跌（H3-Image 量化版权重当天 -18.04%）
      · API 上线 → 当天 -5.93%（GLM-5.4）
      · 指数纳入 → 板块级行情，不是模型事件（12-21 Anthropic 入纳指 100）
  ⇒ 事件日历必须按口径分行存，且**每行带原链接**。

事件时刻 vs 反应日（必须分开记）：
  H3-Image —— 仓库 11-10 01:11 建、权重 11-10 22:50 提交、稿件 11-10 23:16 发，
  但股价 **11-10 当天**就 +10.11% ⇒ 市场交易的是「仓库出现」这个**预期**。
  所以 `event_time`（事件那一刻）与 `reaction_date`（股价反应日）是两列。

诚实性纪律（不编时刻）：
  · `event_time` 只在页面/仓库**给得出精确时刻**时填；只知道日期就留 NULL，
    由 `event_date` 承载 —— 宁可空着也不填一个猜的时刻。
  · `publish_raw` 存页面上的**原发稿时刻原文**（人可复核）。
  · `time_source` 说明这个时刻是从哪儿来的（正文 / JSON-LD / GitHub created_at /
    HF commit / 报道）。
  · `verified` = 已回原页核对过（不是从聚合站抄来的）。

纯逻辑模块：**不 import app**（app 在 import 期会跑 init_db，会连库），
也不在 import 期连库 —— 便于离线单测。
"""
from __future__ import annotations

import json
import os
import pathlib

TABLE = "sa_event_calendar"

# 事件口径（四种核心口径 + 若干辅助口径）
EVENT_TYPES = (
    "发布",        # 官方宣布（blog / 稿件）
    "开源",        # 代码/模型开放，但权重未必能下
    "权重可下载",   # HF 上真的能 pull 到权重
    "仓库上线",     # 仓库先出现 = 发布前兆
    "API上线",
    "纳入指数",     # 非模型事件（板块级）
    "报道",        # 媒体报道，不等于官方动作
)

IMPACTS = ("pos", "neg", "neutral", "")

# 建表 + 索引：**逐条**执行，幂等。
# 每条 DDL 之前必须 SET lock_timeout TO '20s'（AGENTS.md 铁律 ②）：
# init_db 是模块级执行的，一条 DDL 等不到锁 = 端口起不来 = 整服务下线。
# 丢一条 DDL 是安全的（幂等，下次启动补建）；端口起不来不安全。
_DDL = (
    """
    CREATE TABLE IF NOT EXISTS sa_event_calendar (
        id             BIGSERIAL PRIMARY KEY,
        event_key      VARCHAR(96)  NOT NULL,
        code           VARCHAR(16)  NOT NULL DEFAULT '',
        issuer         VARCHAR(32)  NOT NULL DEFAULT '',
        name           VARCHAR(64)  NOT NULL DEFAULT '',
        event_type     VARCHAR(24)  NOT NULL DEFAULT '',
        event_date     DATE         NOT NULL,
        event_time     TIMESTAMPTZ,
        publish_raw    TEXT         NOT NULL DEFAULT '',
        time_source    TEXT         NOT NULL DEFAULT '',
        source_url     TEXT         NOT NULL DEFAULT '',
        source_name    VARCHAR(96)  NOT NULL DEFAULT '',
        impact         VARCHAR(8)   NOT NULL DEFAULT '',
        reaction_date  DATE,
        close_price    NUMERIC(12,4),
        change_pct     NUMERIC(8,4),
        benchmark_pct  NUMERIC(8,4),
        excess_pct     NUMERIC(8,4),
        note           TEXT         NOT NULL DEFAULT '',
        verified       BOOLEAN      NOT NULL DEFAULT FALSE,
        created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
        UNIQUE (event_key, code)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sa_event_calendar_date "
    "ON sa_event_calendar (event_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sa_event_calendar_code "
    "ON sa_event_calendar (code, event_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_sa_event_calendar_key "
    "ON sa_event_calendar (event_key)",
    # 2026-12-28：描述类列一开始定窄了（publish_raw 96 / time_source 64），
    # 装种子时直接 StringDataRightTruncation ⇒ 放宽成 TEXT（幂等，ALTER 可重跑）。
    "ALTER TABLE sa_event_calendar ALTER COLUMN publish_raw TYPE TEXT",
    "ALTER TABLE sa_event_calendar ALTER COLUMN time_source TYPE TEXT",
    "ALTER TABLE sa_event_calendar ALTER COLUMN source_name TYPE VARCHAR(96)",
)

_COLUMNS = (
    "event_key", "code", "issuer", "name", "event_type", "event_date",
    "event_time", "publish_raw", "time_source", "source_url", "source_name",
    "impact", "reaction_date", "close_price", "change_pct", "benchmark_pct",
    "excess_pct", "note", "verified",
)


def root_dir() -> pathlib.Path:
    """仓库根（stock-advisor/）。"""
    return pathlib.Path(__file__).resolve().parent


def seed_path() -> pathlib.Path:
    """事件日历种子文件（人在这里改，不用碰代码）。

    两个位置，**后者兜底**：
      1. data/event_calendar.json —— 运行期可改（容器里 /opt/stock-advisor/data 是
         宿主 /opt/stock-advisor-data 的挂载 ⇒ 改完立刻生效，不用重建镜像）。
      2. event_calendar.seed.json —— **仓库里可被 git 跟踪的那一份**。
         为什么必须留副本：.gitignore 第 30 行把整个 stock-advisor/data/ 忽略了
         （那是运行态目录），种子只放那儿的话，一旦有人按 git 取文件构建镜像，
         种子就悄悄消失了 ⇒ 表还在、数据没了。
    """
    env = os.environ.get("SA_EVENT_CALENDAR_SEED")
    if env:
        return pathlib.Path(env)
    override = root_dir() / "data" / "event_calendar.json"
    if override.exists():
        return override
    return root_dir() / "event_calendar.seed.json"


def load_seed(path: str | os.PathLike | None = None) -> list[dict]:
    """读种子文件 → 事件字典列表。文件不存在返回空列表（不报错）。"""
    p = pathlib.Path(path) if path else seed_path()
    if not p.exists():
        return []
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("events") or []
    return list(data)


def ensure_table(conn) -> list[str]:
    """幂等建表。返回**成功执行**的语句数；等锁超时的那条跳过（不炸 import）。"""
    done = 0
    with conn.cursor() as cur:
        try:
            cur.execute("SET lock_timeout TO '20s'")
        except Exception:
            pass
        for stmt in _DDL:
            try:
                cur.execute(stmt)
                done += 1
            except Exception as exc:                       # noqa: BLE001
                name = exc.__class__.__name__
                if name in ("LockNotAvailable", "DuplicateTable",
                            "DuplicateObject"):
                    print("[event_calendar] 跳过一条 DDL: %s: %s"
                          % (name, " ".join(stmt.split())[:60]), flush=True)
                    continue
                raise
    conn.commit()
    return done


def upsert_events(conn, rows: list[dict]) -> int:
    """按 (event_key, code) upsert。返回写入行数。"""
    if not rows:
        return 0
    cols = ", ".join(_COLUMNS)
    ph = ", ".join(["%s"] * len(_COLUMNS))
    upd = ", ".join("%s = EXCLUDED.%s" % (c, c) for c in _COLUMNS
                    if c not in ("event_key", "code"))
    sql = ("INSERT INTO %s (%s) VALUES (%s) "
           "ON CONFLICT (event_key, code) DO UPDATE SET %s, updated_at = now()"
           % (TABLE, cols, ph, upd))
    payload = []
    for r in rows:
        vals = []
        for c in _COLUMNS:
            v = r.get(c)
            if c in ("event_date", "reaction_date") and v:
                v = str(v)[:10]
            if c == "verified":
                v = bool(v)
            if c in ("close_price", "change_pct", "benchmark_pct", "excess_pct"):
                v = None if v in (None, "") else float(v)
            if c == "event_time" and v:
                v = str(v)
            vals.append(v)
        payload.append(tuple(vals))
    with conn.cursor() as cur:
        cur.executemany(sql, payload)
    conn.commit()
    return len(payload)


def list_events(conn, code: str = "", issuer: str = "", limit: int = 200) -> list[dict]:
    """按日期倒序列出事件。"""
    sql = ("SELECT id, event_key, code, issuer, name, event_type, event_date, "
           "event_time, publish_raw, time_source, source_url, source_name, "
           "impact, reaction_date, close_price, change_pct, benchmark_pct, "
           "excess_pct, note, verified, updated_at "
           "FROM %s" % TABLE)
    params: list = []
    if code:
        sql += " WHERE code = %s"
        params.append(code)
    if issuer:
        sql += (" AND issuer = %s" if code else " WHERE issuer = %s")
        params.append(issuer)
    sql += " ORDER BY event_date DESC, event_time DESC NULLS LAST, id DESC LIMIT %s"
    params.append(max(1, min(int(limit), 1000)))
    with conn.cursor() as cur:
        cur.execute(sql, params)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def to_jsonable(rows: list[dict]) -> list[dict]:
    """行 → 可 JSON 序列化的字典（时间转**北京时区** ISO 字符串，数值转 float）。

    时区必须显式换算：PG 会话 TZ 是 UTC，直接 isoformat 会把
    「北京 19:21:22 的权重落地」显示成 11:21:22 ⇒ 看起来比实际早 8 小时，
    而这正是本轮修的那个 bug 的镜像版。
    """
    from datetime import timedelta, timezone as _tz
    bj = _tz(timedelta(hours=8))
    out = []
    for r in rows:
        d = dict(r)
        for k in ("event_time", "created_at", "updated_at"):
            if d.get(k) is not None and hasattr(d[k], "isoformat"):
                dt = d[k]
                try:
                    dt = dt.astimezone(bj)          # timestamptz → 北京墙钟
                except (ValueError, TypeError, OSError):
                    pass
                d[k] = dt.isoformat(timespec="seconds")
        for k in ("close_price", "change_pct", "benchmark_pct", "excess_pct"):
            if d.get(k) is not None:
                d[k] = float(d[k])
        for k in ("event_date", "reaction_date"):
            if d.get(k) is not None and hasattr(d[k], "isoformat"):
                d[k] = d[k].isoformat()
        out.append(d)
    return out
