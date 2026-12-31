"""微信延迟出站队列（wx_outbox.py）—— **发不出去的消息不丢，等会话恢复后补发**。

## 为什么需要它（2026-12-26 实测 + 对照官方插件）

iLink 的出站资格是「**用户先说过话**」才有的：服务端给 bot 的每个用户维护一份
「会话上下文」（context_token），用户发一条入站消息才会生成/续期；闲久了服务端
收回这份上下文，出站就报 `sendmessage ret=-2 errmsg=prepare failed`。

官方插件（@tencent-weixin/openclaw-weixin）对这件事的处理是**两段式**：

1. 收不到就**不丢**：出站失败的消息进「延迟队列」（`_defer_outbound`，
   每个会话最多留 3 条）；
2. 用户下一次发消息进来时（入站 handler 里，缓存了新 context_token 之后），
   立刻 `_retry_deferred_messages` 把积压的补发出去（官方 runtime.py:1177）。

我们以前**直接丢**——日志里能看见「📰 公众号新文章」推送失败就没了，用户体感就是
「机器人老断、老丢消息」。本模块就是把「丢」改成「排队 + 补发」。

## 分工

本模块只管**排队**（落库 / 去重 / 过期），不管「怎么发」：
真正的发送由 `notifier.flush_wx_outbox()` 调 notifier 的单发函数完成，
依赖方向单一（notifier → wx_outbox），不反向依赖。

**不 import app**：DB 访问走传入的 conn，纯逻辑可离线测（wx_outbox_test.py）。
"""

import os
from datetime import datetime, timedelta, timezone

DDL = """
-- 微信延迟出站队列（2026-12-26）。出站被服务端收回时先排队，用户下次说话后补发。
CREATE TABLE IF NOT EXISTS sa_wx_outbox (
    id          BIGSERIAL PRIMARY KEY,
    uid         VARCHAR(64) NOT NULL,
    title       TEXT        NOT NULL DEFAULT '',
    content     TEXT        NOT NULL DEFAULT '',
    event       VARCHAR(32) NOT NULL DEFAULT '',
    status      VARCHAR(16) NOT NULL DEFAULT 'pending',  -- pending | sent | expired | dropped
    attempts    INT         NOT NULL DEFAULT 0,
    last_error  TEXT        NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ,
    sent_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_wx_outbox_pending ON sa_wx_outbox (status, created_at);
"""

MAX_PENDING = 200         # 队列上限：超出时挤掉**优先级最低**的最老几条。
                              # 2026-12-30 原为 50 —— 通道断 9 小时就撞顶，
                              # 靠后的消息（包括止损建议）被直接挤掉。
TTL_HOURS = 12            # 超过 12 小时还没发出去就作废
MAX_TITLE = 200
MAX_CONTENT = 4000

# ---------------- 补发优先级（2026-12-30 生产事故后加）----------------
# 微信 iLink **每条用户消息只放行约 10 条出站** ⇒ 队列顺序 = 用户先看到什么。
#
# 🔴 事故实况（2026-12-30）：通道断了 9 小时，积压 40 条。补发按入队时间排，
# 于是 20+ 条「⚡ 板块盘中异动」噪音排在前面，把 **2 条「🛑 止损 00136 中国儒意
# 卖 10 万股」**压在第 20 位之后 —— 用户收到一堆板块提醒，**没收到止损**。
# ⇒ 交易动作类消息必须排前面，资讯噪音排后面。
#
# P0 交易动作（迟到一分钟就多亏钱）→ P1 市场信息 → P2 资讯公告。
EVENT_PRIORITY = {
    "t_advisory": 0, "take_profit": 0, "price_watch": 0,
    "position_strategy": 0, "alerts_event": 0, "trade_reason": 0,
    "withdrawal": 0, "ipo_quota": 0,
    "market_volume": 1, "sector_intraday": 1, "global_markets": 1,
    "macro_rate": 1, "premarket_report": 1, "postmarket_report": 1,
    "calendar": 1, "strategy_daily": 1, "crypto_move": 1,
    "crypto_link": 1, "market_holiday": 1,
    "mp_article": 2, "ipo_listing": 2, "discover": 2,
    "wx_channels": 2, "paper_strategy": 2, "supply_calendar": 2,
}
DEFAULT_PRIORITY = 1       # 没登记的事件按 P1 算（市场信息级）


def _priority_case() -> str:
    """把 EVENT_PRIORITY 翻成 SQL 的 ORDER BY CASE 表达式（优先级小 = 先发）。"""
    tiers: dict = {}
    for ev, pr in EVENT_PRIORITY.items():
        tiers.setdefault(pr, []).append(ev)
    parts = []
    for pr in sorted(tiers):
        evs = ", ".join("'%s'" % str(e).replace("'", "") for e in sorted(tiers[pr]))
        parts.append("WHEN event IN (%s) THEN %d" % (evs, pr))
    return "CASE " + " ".join(parts) + " ELSE %d END" % DEFAULT_PRIORITY


def priority_of(row: dict) -> int:
    """一条待发消息的优先级（0 最高）。未知事件按 DEFAULT_PRIORITY。"""
    return int(EVENT_PRIORITY.get(str((row or {}).get("event") or ""),
                                 DEFAULT_PRIORITY))

_SQL_INSERT = """
-- OB:insert
INSERT INTO sa_wx_outbox (uid, title, content, event, status, created_at, expires_at)
VALUES (%s, %s, %s, %s, 'pending', %s, %s)
RETURNING id
"""

_SQL_SELECT_PENDING = (
    "-- OB:pending\n"
    "SELECT id, uid, title, content, event, attempts, created_at, expires_at\n"
    "FROM sa_wx_outbox\n"
    "WHERE status = 'pending'\n"
    "ORDER BY " + _priority_case() + ", created_at\n"
    "LIMIT %s\n"
)

_SQL_SELECT_SAME = """
-- OB:same
SELECT id FROM sa_wx_outbox
WHERE uid = %s AND title = %s AND content = %s AND status = 'pending'
LIMIT 1
"""

_SQL_MARK_SENT = """
-- OB:mark_sent
UPDATE sa_wx_outbox
SET status = 'sent', sent_at = %s, last_error = ''
WHERE id = %s AND status = 'pending'
RETURNING id
"""

_SQL_MARK_FAILED = """
-- OB:mark_failed
UPDATE sa_wx_outbox
SET attempts = attempts + 1, last_error = %s
WHERE id = %s AND status = 'pending'
RETURNING id
"""

_SQL_EXPIRE = """
-- OB:expire
UPDATE sa_wx_outbox
SET status = 'expired'
WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= %s
RETURNING id
"""

_SQL_DROP_STALE = """
-- OB:drop_stale
UPDATE sa_wx_outbox
SET status = 'dropped', last_error = %s
WHERE status = 'pending' AND created_at <= %s
RETURNING id
"""

_SQL_MARK_DROPPED = """
-- OB:mark_dropped
UPDATE sa_wx_outbox
SET status = 'dropped', last_error = %s
WHERE id = %s AND status = 'pending'
RETURNING id
"""

_SQL_TRIM = (
    "-- OB:trim\n"
    "-- 只保留**优先级最高 + 最新**的 MAX_PENDING 条：超出上限时挤掉最不重要的\n"
    "-- （2026-12-30：不能按时间挤，否则一条 P0 止损会被 P2 资讯挤掉）\n"
    "DELETE FROM sa_wx_outbox\n"
    "WHERE id IN (\n"
    "    SELECT id FROM sa_wx_outbox\n"
    "    WHERE status = 'pending'\n"
    "    ORDER BY " + _priority_case() + ", created_at DESC\n"
    "    OFFSET %s\n"
    ")\n"
)


def normalize_uid(raw) -> str:
    """收件人 id 归一：去空白、限长。"""
    return str(raw or "").strip()[:64]


def dedupe_key(uid: str, title: str, content: str) -> str:
    """去重键 = 收件人 + 标题 + 正文。

    为什么要去重：出站断了之后，守护线程/定时任务会**反复**推同一条
    （公众号文章、价格监控提醒），不��重的话队列里会堆几十条一样的。
    """
    return "%s|%s|%s" % (normalize_uid(uid),
                         str(title or "").strip()[:MAX_TITLE],
                         str(content or "").strip()[:MAX_CONTENT])


LATE_THRESHOLD_S = 120        # 超过 2 分钟才算「补发」


# ---------------- 历史积压丢弃（2026-12-31 用户拍板）----------------
# 用户原话：「改成历史积压消息丢弃发送吧，不然一直新消息发不出来」。
#
# 为什么必须丢：微信 iLink 的出站额度只在「用户刚发来消息」之后存在，约 10 条/次。
# 通道一断，几十条消息全堆在延迟队列里（原来 TTL 12 小时）；通道一恢复，
# flush 一次把它们**全部**补发出去 ⇒ 额度被历史噪音吃光 ⇒
# 当下最该知道的新消息反而发不出去（2026-12-31 实测：10:29 收到的全是
# 09:48 / 09:58 / 09:59 的三条历史补发）。
#
# 口径：**积压超过 N 分钟 = 历史消息，直接丢弃，不再补发。**
# N 默认 15 分钟（盘中建议的有效期以分钟计，晚 15 分钟的价格已经没意义）；
# 0 = 关闭丢弃（回到旧行为）。优先级：环境变量 > config.yaml > 默认值。
STALE_MAX_AGE_MIN = 15
ENV_MAX_AGE_KEY = "WX_OUTBOX_MAX_AGE_MIN"


def stale_max_age_min(default: int = STALE_MAX_AGE_MIN,
                       config_value=None) -> int:
    """积压多久算「历史」并丢弃（分钟）。0 = 不丢弃（保持旧行为）。

    优先级：环境变量 WX_OUTBOX_MAX_AGE_MIN > config_value（notify.wx.outbox_max_age_min）
    > default。环境变量是应急闸门 —— 线上要立刻止血时不用改 yaml、不用重启。
    """
    raw = os.environ.get(ENV_MAX_AGE_KEY)
    if raw is not None and str(raw).strip() != "":
        try:
            return max(0, int(str(raw).strip()))
        except (TypeError, ValueError):
            pass
    if config_value is not None:
        try:
            return max(0, int(config_value))
        except (TypeError, ValueError):
            pass
    return max(0, int(default))


def _local_tz():
    """本机时区（服务器是 +08:00；库里 created_at 是 TIMESTAMPTZ）。"""
    return datetime.now().astimezone().tzinfo or timezone.utc


def _aware(dt):
    """把 naive datetime 当**本地时间**补上时区。

    为什么必须做：库里取出来的 created_at 是 aware（TIMESTAMPTZ），
    而调用方传的 now 常常是 naive 的 datetime.now() —— 直接相减会抛
    TypeError，被 except 吞掉后**前缀静默消失**（用户要的时间戳就没了）。
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_local_tz())
    return dt


def delivery_prefix(row: dict, now=None) -> str:
    """补发时给消息加一行「原定时间」（**晚到的提醒必须标时间**）。

    为什么必须带：晚到的「🔔 价格到了」如果不标时间，用户会以为是刚刚才
    触发的 —— 那时价格可能早就不是那个价了（甚至已经错过买点），
    一条不带时间戳的迟到提醒比不提醒更害人。
    """
    created = (row or {}).get("created_at")
    if not created:
        return ""
    try:
        created = _aware(created)
        base = _aware(now) if now is not None else datetime.now(_local_tz())
        age = (base - created).total_seconds()
    except Exception:
        return ""
    if age < LATE_THRESHOLD_S:
        return ""
    try:
        stamp = created.astimezone().strftime("%m-%d %H:%M")
    except Exception:
        stamp = str(created)
    return "【补发 · 原定 %s】\n" % stamp


def is_expired(row: dict, now=None) -> bool:
    """这条排队消息过期了吗（超期发出去也没意义）。"""
    now = _aware(now) if now is not None else datetime.now(_local_tz())
    exp = (row or {}).get("expires_at")
    if not exp:
        return False
    try:
        # 同样要统一时区：库里的 expires_at 是 aware，now 常是 naive，
        # 直接比会 TypeError → 被吞成「永不过期」（过期消息会被反复补发）
        return _aware(exp) <= now
    except TypeError:
        return False


def age_seconds(row: dict, now=None) -> float | None:
    """这条消息在队列里躺了多久（秒）。算不出来返回 None（宁可当新的，别误杀）。

    时区：库里的 created_at 是 aware（TIMESTAMPTZ），调用方传的 now 常是 naive
    的本地墙钟 —— 直接相减会 TypeError，被 except 吞掉后**年龄永远算不出来**
    ⇒ 丢弃逻辑形同虚设（和 2026-12-26 那个「前缀静默消失」是同一类坑）。
    """
    created = (row or {}).get("created_at")
    if not created:
        return None
    try:
        created = _aware(created)
        base = _aware(now) if now is not None else datetime.now(_local_tz())
        return (base - created).total_seconds()
    except Exception:
        return None


def is_stale(row: dict, now=None, max_age_min=None) -> bool:
    """历史积压（超过阈值）→ 该丢弃，不再补发。

    max_age_min=None 时按 stale_max_age_min() 取阈值（环境变量 > 配置 > 默认 15）；
    0 = 不丢弃（回到旧行为）。
    """
    limit = stale_max_age_min() if max_age_min is None else int(max_age_min or 0)
    if limit <= 0:
        return False
    age = age_seconds(row, now)
    if age is None:
        return False
    return age > limit * 60


def mark_dropped(exec_sql, outbox_id: int, reason: str = "历史积压丢弃") -> bool:
    """把一条待发消息标记为已丢弃（不再补发）。返回是否真的改动了那一行。"""
    try:
        rows = exec_sql(_SQL_MARK_DROPPED,
                        (str(reason or "")[:200], int(outbox_id)), "all") or []
        return len(rows) > 0
    except Exception:
        return False


def drop_stale(exec_sql, now=None, max_age_min=None) -> int:
    """把历史积压（超过阈值）的待发消息**直接丢弃**，返回条数。

    为什么丢弃而不是照发：微信出站额度约 10 条/次用户消息。历史噪音补发出去
    就把额度吃光 ⇒ 当下最该收的新消息反而发不出去（2026-12-31 用户原话：
    「改成历史积压消息丢弃发送吧，不然一直新消息发不出来」）。
    """
    limit = stale_max_age_min() if max_age_min is None else int(max_age_min or 0)
    if limit <= 0:
        return 0
    now = _aware(now) if now is not None else datetime.now(_local_tz())
    cutoff = now - timedelta(minutes=limit)
    try:
        rows = exec_sql(_SQL_DROP_STALE,
                        ("历史积压（超过 %d 分钟）丢弃" % limit, cutoff), "all") or []
        return len(rows)
    except Exception:
        return 0


def default_expires_at(now=None, hours: int = TTL_HOURS):
    now = now or datetime.now()
    return now + timedelta(hours=max(1, int(hours or TTL_HOURS)))


def enqueue(exec_sql, uid: str, title: str = "", content: str = "", event: str = "",
            now=None, ttl_hours: int = TTL_HOURS) -> dict:
    """把一条发不出去的消息放进队列。返回 {"ok", "id", "already", "error"}。

    幂等：同收件人 + 同标题 + 同正文已在队列里 → 不重复入队（already=True）。

    `exec_sql` 形如 notifier._db_exec(sql, params, fetch) —— **不直接拿 conn**，
    这样单测可以打桩，不必 import app（闸门纪律：单测不许 import app）。
    """
    uid = normalize_uid(uid)
    if not uid:
        return {"ok": False, "id": None, "already": False, "error": "收件人为空"}
    # ⚠️ 必须传**带时区**的时刻（绝对时刻，AGENTS.md 红线「时间列按绝对时刻存取」）：
    # naive 的本地墙钟被 PG 按会话时区（生产是 Etc/UTC）解读 ⇒ 存成未来 8 小时
    # ⇒ age 算成负数 ⇒ 补发前缀永不显示、过期也永不触发（2026-12-26 生产实测抓到）。
    now = now or datetime.now(_local_tz())
    title = str(title or "").strip()[:MAX_TITLE]
    content = str(content or "").strip()[:MAX_CONTENT]
    try:
        dup = exec_sql(_SQL_SELECT_SAME, (uid, title, content), "one")
        if dup:
            rid = dup["id"] if isinstance(dup, dict) else dup[0]
            return {"ok": True, "id": rid, "already": True, "error": ""}
        row = exec_sql(_SQL_INSERT, (uid, title, content,
                                    str(event or "")[:32], now,
                                    default_expires_at(now, ttl_hours)), "one")
        rid = row["id"] if isinstance(row, dict) else row[0]
        # 先插再裁：裁掉超出上限的最老几条，裁完总数正好 = MAX_PENDING
        exec_sql(_SQL_EXPIRE, (now,), "all")
        exec_sql(_SQL_TRIM, (MAX_PENDING,))
        return {"ok": True, "id": rid, "already": False, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "id": None, "already": False,
                "error": "%s: %s" % (type(exc).__name__, exc)}


def pending(exec_sql, limit: int = 20) -> list[dict]:
    """待补发的消息。

    🔴 排序 = **优先级**，不再按入队时间（2026-12-30 事故）：
    微信每条用户消息只放行约 10 条 ⇒ 谁排在前面决定用户先看到谁。
    旧口径按时间排，20+ 条「板块异动」把 2 条「🛑 止损」压在后面 ⇒ 用户没收到止损。
    这里在 SQL 之外**再排一次**（防御性：老的执行器/测试桩可能忽略 SQL 的 ORDER BY）。
    """
    try:
        rows = exec_sql(_SQL_SELECT_PENDING, (int(limit or 20),), "all") or []
    except Exception:
        return []
    out = []
    for r in rows:
        out.append(r if isinstance(r, dict) else {
            "id": r[0], "uid": r[1], "title": r[2], "content": r[3],
            "event": r[4], "attempts": r[5], "created_at": r[6],
            "expires_at": r[7]})
    out.sort(key=lambda r: (priority_of(r), str((r or {}).get("created_at") or "")))
    return out


def mark_sent(exec_sql, outbox_id: int, now=None) -> bool:
    """标记已补发成功。返回是否**真的**改动了那一行。

    返回 False = 这条已经不在 pending 状态（重复标记 / 已被裁掉），
    调用方据此知道「这一条其实没被处理」。
    """
    now = now or datetime.now(_local_tz())
    try:
        rows = exec_sql(_SQL_MARK_SENT, (now, int(outbox_id)), "all") or []
        return len(rows) > 0
    except Exception:
        return False


def mark_failed(exec_sql, outbox_id: int, error: str = "") -> bool:
    """补发失败：留在队列里等下一轮（attempts+1）。"""
    try:
        rows = exec_sql(_SQL_MARK_FAILED,
                        (str(error or "")[:500], int(outbox_id)), "all") or []
        return len(rows) > 0
    except Exception:
        return False


def expire_due(exec_sql, now=None) -> int:
    """把过期的待发消息置为 expired，返回条数。"""
    now = now or datetime.now(_local_tz())
    try:
        rows = exec_sql(_SQL_EXPIRE, (now,), "all") or []
        return len(rows)
    except Exception:
        return 0
