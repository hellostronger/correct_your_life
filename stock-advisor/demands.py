"""需求池：nanobot 提出的对项目的不满 / 改进需求，人回家后拉取迭代。

为什么需要
----------
nanobot（跑在 stock-advisor 容器内的对话 agent）干活时最清楚项目哪里别扭：
某个接口要等 20s、某条报错信息看不懂、某个流程要重复说一遍。这些是它自己的
真实体感，写下来比事后回忆准。落在数据库里而不是 MEMORY.md，是因为：

- MEMORY.md 是 agent 自己的记忆，人不一定看得到、也不会被迭代流程读到；
- 需求要跨进程、跨重启、跨「人不在家 / 人在家」两个阶段传递，文件容易被覆盖；
- 需求需要**状态**（open / 已排期 / 已修 / 已否决），纯文本笔记表达不了。

设计边界
--------
- **DDL 由 app.init_db 拼接执行**（幂等），本模块自带 DDL 常量；
- **不 import app**：DB 连接工厂由 app 启动时注入（configure_db(get_conn)），
  未注入即用文件后端（离线测试用），生产走 DB；
- **只存需求本身**，不做任何自动修复。改代码、构建镜像、部署是人的决策，
  本模块只负责「记下来 → 拉出来 → 标记状态」；
- 一条需求 = 一行，来源 agent 自由文本 + 结构化字段（严重度/模块/类型）。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

STORE_VERSION = 1
DEFAULT_STORE = Path(__file__).resolve().parent / "data" / "demands.json"
_LOCK = threading.Lock()

# 需求状态：open=待处理，planned=已排期，fixed=已修复，rejected=已否决（附理由）
STATUSES = ("open", "planned", "fixed", "rejected")
# 严重度：blocker=功能不可用，major=明显影响，minor=体验类
SEVERITIES = ("blocker", "major", "minor")
# 来源类型：agent=nanobot 自述，human=人手写
SOURCES = ("agent", "human")

DDL = """
-- 需求池（2026-12-10 用户需求：nanobot 记录对项目的不满，人回家后拉取迭代）
-- 一条需求一行：agent 自由文本 complaint + 结构化字段（严重度/模块/类型/状态）
CREATE TABLE IF NOT EXISTS sa_demands (
  id          BIGSERIAL PRIMARY KEY,
  source      VARCHAR(16) NOT NULL DEFAULT 'agent' 
              CHECK (source IN ('agent', 'human')),
  severity    VARCHAR(16) NOT NULL DEFAULT 'minor' 
              CHECK (severity IN ('blocker', 'major', 'minor')),
  category    VARCHAR(32) NOT NULL DEFAULT 'general',
  module      VARCHAR(64) NOT NULL DEFAULT '',
  title       VARCHAR(255) NOT NULL,
  detail      TEXT NOT NULL DEFAULT '',
  status      VARCHAR(16) NOT NULL DEFAULT 'open' 
              CHECK (status IN ('open', 'planned', 'fixed', 'rejected')),
  resolution  TEXT NOT NULL DEFAULT '',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 常用查询：按状态拉未处理需求、按严重度排序
CREATE INDEX IF NOT EXISTS idx_sa_demands_status_created
  ON sa_demands (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sa_demands_severity
  ON sa_demands (severity, created_at DESC);
"""

_DB_FACTORY = None      # 由 app 启动时注入；None = 纯文件后端（离线测试）


def configure_db(conn_factory) -> None:
    """注入生产 DB 连接工厂（无参、返回 psycopg2 连接）。不注入即保持文件后端。"""
    global _DB_FACTORY
    _DB_FACTORY = conn_factory


def db_enabled(path=None) -> bool:
    """显式传 path 一律走文件；未传 path 且已注入工厂才走 DB。"""
    return path is None and _DB_FACTORY is not None


def _db_rows() -> list[dict]:
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, source, severity, category, module, title, detail, "
            "status, resolution, created_at, updated_at FROM sa_demands "
            "ORDER BY created_at DESC, id DESC")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _db_insert(item: dict) -> dict:
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_demands "
            " (source, severity, category, module, title, detail, status) "
            " VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id, created_at",
            (item["source"], item["severity"], item["category"], item["module"],
             item["title"], item["detail"], item["status"]))
        rid, created = cur.fetchone()
    item = dict(item)
    item["id"] = rid
    item["created_at"] = created
    return item


def _db_update(did: int, fields: dict) -> dict | None:
    if not fields:
        return None
    sets = ", ".join(f"{k}=%s" for k in fields)
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute(
            f"UPDATE sa_demands SET {sets}, updated_at=now() WHERE id=%s "
            "RETURNING id, source, severity, category, module, title, detail, "
            "status, resolution, created_at, updated_at",
            (*fields.values(), did))
        row = cur.fetchone()
        if row is None:
            return None
        cols = ["id", "source", "severity", "category", "module", "title", "detail",
                "status", "resolution", "created_at", "updated_at"]
    return dict(zip(cols, row))


def _file_rows(path=None) -> list[dict]:
    p = Path(path) if path else DEFAULT_STORE
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(data, dict):
        data = data.get("items", [])
    return list(data)


def _file_write(items: list[dict], path=None) -> None:
    p = Path(path) if path else DEFAULT_STORE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(items, ensure_ascii=False, indent=2),
                 encoding="utf-8")


def _norm(value: str, allowed: tuple[str, ...], default: str) -> str:
    v = (value or "").strip().lower()
    return v if v in allowed else default


def submit(title: str, detail: str = "", severity: str = "minor",
           category: str = "general", module: str = "",
           source: str = "agent", path=None) -> dict:
    """记一条需求。返回落库后的记录（含 id）。

    title 不能为空 —— 一条没有标题的需求等于没记。detail 是自由文本，
    写清楚「哪里别扭、当时在做什么、影响了什么」，人回家才看得懂。

    path 显式传入 = 文件后端（离线测试用）；不传且已注入 DB 工厂 = 生产落库。
    """
    title = (title or "").strip()
    if not title:
        raise ValueError("title 不能为空")
    item = {
        "source": _norm(source, SOURCES, "agent"),
        "severity": _norm(severity, SEVERITIES, "minor"),
        "category": (category or "general").strip()[:32] or "general",
        "module": (module or "").strip()[:64],
        "title": title[:255],
        "detail": (detail or "").strip(),
        "status": "open",
    }
    with _LOCK:
        if db_enabled() and path is None:
            return _db_insert(item)
        rows = _file_rows(path)
        item["id"] = (max([int(r.get("id", 0)) for r in rows]) + 1) if rows else 1
        rows.append(item)
        _file_write(rows, path)
        return item


def list_demands(status: str = "", severity: str = "",
                 limit: int = 50, path=None) -> list[dict]:
    """拉需求列表（默认按时间倒序）。status/severity 留空 = 不过滤。"""
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 50
    st = (status or "").strip().lower()
    sv = (severity or "").strip().lower()
    if db_enabled() and path is None:
        rows = _db_rows()
    else:
        rows = _file_rows(path)
    if st:
        rows = [r for r in rows if str(r.get("status", "")).lower() == st]
    if sv:
        rows = [r for r in rows if str(r.get("severity", "")).lower() == sv]
    rank = {"blocker": 0, "major": 1, "minor": 2}
    rows.sort(key=lambda r: (rank.get(str(r.get("severity", "")).lower(), 3),
                             -_ts(r.get("created_at"))))
    return rows[:limit]


def _ts(v) -> float:
    """created_at 可能是 datetime / ISO 串 / 空，统一成可排序的 float。"""
    if v is None:
        return 0.0
    if hasattr(v, "timestamp"):
        try:
            return float(v.timestamp())
        except Exception:
            return 0.0
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v)).timestamp()
    except Exception:
        return 0.0


def set_status(did: int, status: str, resolution: str = "",
               path=None) -> dict | None:
    """更新需求状态（open/planned/fixed/rejected）与处理说明。"""
    st = (status or "").strip().lower()
    if st not in STATUSES:
        raise ValueError(f"status 必须是 {STATUSES} 之一")
    try:
        did = int(did)
    except (TypeError, ValueError):
        raise ValueError("id 必须是整数")
    fields = {"status": st, "resolution": (resolution or "").strip()}
    with _LOCK:
        if db_enabled() and path is None:
            return _db_update(did, fields)
        rows = _file_rows(path)
        for r in rows:
            if int(r.get("id", -1)) == did:
                r.update(fields)
                _file_write(rows, path)
                return r
        return None


def migrate_file_to_db() -> tuple[int, int]:
    """把文件后端的存量需求导入 DB（仅当表为空时），返回 (新增, 跳过)。

    与其他模块同惯例：**只在库为空时导入**，避免用户删掉的记录下次启动
    被侧车「复活」。生产第一次启动时表是空的，这次导入把早期文件后端
    写下的需求带进 DB；之后一律走 DB。
    """
    if not db_enabled():
        return (0, 0)
    with _LOCK:
        with _DB_FACTORY() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM sa_demands")
            existing = int(cur.fetchone()[0])
        if existing > 0:
            return (0, existing)
        rows = _file_rows()
        added = 0
        for r in rows:
            try:
                _db_insert({
                    "source": _norm(str(r.get("source", "agent")), SOURCES, "agent"),
                    "severity": _norm(str(r.get("severity", "minor")), SEVERITIES, "minor"),
                    "category": str(r.get("category", "general"))[:32] or "general",
                    "module": str(r.get("module", ""))[:64],
                    "title": str(r.get("title", ""))[:255],
                    "detail": str(r.get("detail", "")),
                    "status": _norm(str(r.get("status", "open")), STATUSES, "open"),
                })
                added += 1
            except Exception:
                continue
        return (added, 0)

def summary(path=None) -> dict:
    """按状态/严重度统计，用于一眼看需求池概况。"""
    rows = list_demands(limit=500, path=path)
    by_status: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    for r in rows:
        by_status[str(r.get("status", "open"))] = by_status.get(str(r.get("status", "open")), 0) + 1
        sv = str(r.get("severity", "minor"))
        by_severity[sv] = by_severity.get(sv, 0) + 1
    return {"total": len(rows), "by_status": by_status, "by_severity": by_severity}