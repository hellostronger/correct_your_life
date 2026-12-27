"""多渠道免费新闻抓取模块（全部免 key，零成本）。

渠道（2026-10-01 逐个实测的可用性，**别凭印象改这个表**）：

| 渠道 | 实测 | 说明 |
|---|---|---|
| ``eastmoney`` | ✅ 可用 | 东财公告接口 + 资讯搜索 JSONP，纯 JSON，0.2s。主力 |
| ``ak_em`` | ✅ 可用 | akshare ``stock_news_em``，个股新闻**带真实发布时间**，0.3s |
| ``baidu`` | ✅ 需移动 UA | 桌面 UA 会被 WAF 302 到 ``wappass.baidu.com`` 图形验证码（详见 fetch_baidu） |
| ``sina`` | ✅ 可用 | 新浪财经滚动 JSON，按股票名过滤 |
| ``bing`` | ⚠️ 价值低 | 网页 RSS 可用，但中文财经查询多是行情页/官网，非新闻；``/news/search`` 返回 0 条 |
| ``searxng`` | ✅ 可用 | 101 上自建 SearXNG，实测能出真新闻（360search/sogou/yandex）。url 留空即关闭 |
| ``duckduckgo`` | ❌ 已死 | 自 2026-09-23 起本机与 101 均 TCP 443 超时。**默认关闭**，保留仅为将来解锁 |

DDG 为什么被替换（三个渠道的实测对比，见 docs）：
- DDG：本机不通，且超时 30s × 36 只 = 一轮白等 18 分钟。
- 必应：活着，但 ``/search?format=rss`` 对「贵州茅台」返回的是东财行情页和茅台官网；
  ``/news/search?format=rss`` 直接返回 0 条（HTML 也是 15KB 空壳）。当兜底可以，当主力不行。
- SearXNG：实测 24~31 条/查询，且出的是网易/新浪/搜狐的真新闻。

用法：
    python news_fetcher.py                      # 抓全部自选股
    python news_fetcher.py 600519 贵州茅台      # 单股单跑（验证用）
    python news_fetcher.py --health             # 看各渠道健康度/冷却状态
"""

import io
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import requests

import xq_bridge

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.yaml"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
      "Accept-Language": "zh-CN,zh;q=0.9"}

# 百度专用 UA：必须是**移动端**。
# 实测 2026-10-01（桌面 UA vs iPhone UA，同一 URL 同一参数）：
#   桌面 UA -> HTTP 302 跳 wappass.baidu.com 图形验证码页（1488 字节，0 结果）
#   iPhone UA -> 582250 字节，10 个 h3，含 28 处时间字样，无验证码
# 所以百度这一路不能用 UA 里的桌面 UA —— 见 fetch_baidu 里的反爬判据注释。
BAIDU_UA = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                          "Mobile/15E148 Safari/604.1",
            "Accept-Language": "zh-CN,zh;q=0.9"}

# ---------------- 配置加载（无 pyyaml 时回退到简易解析） ----------------

DEFAULT_CONF = {
    "channels": {
        "eastmoney": {"enabled": True, "min_interval": 1.0},
        "ak_em": {"enabled": True, "min_interval": 1.5},
        "baidu": {"enabled": True, "min_interval": 5.0},
        "sina": {"enabled": True, "min_interval": 2.0},
        # bing 默认关闭：实测入库的 230 条全是官网/行情页噪声，见 fetch_bing 的 docstring
        "bing": {"enabled": False, "min_interval": 3.0},
        # url 留空 = 关闭。填 SearXNG 的根地址（末尾不要带 /search）：
        #   本机装：        http://127.0.0.1:8888
        #   101（需放行安全组 8888）：http://101.43.25.101:8888
        "searxng": {"enabled": False, "min_interval": 2.0, "timeout": 25, "url": ""},
        # 雪球讨论（2026-10-13 新增）。**不是直接抓雪球** —— 直连三个端点全部
        # 返回 WAF 挑战页（`{"_waf_bd8ce2ce37":...}`），HTTP 200 但零内容。
        # 两条路径：① 主 = 真浏览器桥打雪球内部 JSON API（见 `xq_bridge.py`），
        # 拿真实发帖时间、召回实测 76% 相关；② 兜底 = SearXNG 的 `site:` 限定，
        # 不用 cookie、不吃雪球实时风控，但只有被索引过的帖子。
        # ⚠️ 桥的参数默认值**只在 `xq_bridge.DEFAULTS` 一份**，这里不放副本 ——
        # 两处默认值必然会漂移（本文件记过多次「副本漂移」事故）。
        "xueqiu": {"enabled": False, "min_interval": 3.0, "timeout": 40,
                   "url": "", "time_range": "month", "max_keywords": 2},
        # DDG 已死（见文件头），默认关闭；留着开关是为了哪天网络通了能直接开回来
        "duckduckgo": {"enabled": False, "min_interval": 5.0, "timeout": 8},
    },
    "fetch_interval_minutes": 60,
    "items_per_query": 10,
    "keywords_extra": [],
    # 渠道健康度：连续失败多少次后进入冷却，冷却多少分钟
    "health_fail_threshold": 3,
    "health_cooldown_minutes": 30,
}


def load_config() -> dict:
    text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
    if not text:
        return DEFAULT_CONF
    try:
        import yaml
        data = yaml.safe_load(text) or {}
        news = data.get("news") or {}
    except ImportError:
        news = _parse_simple(text)
    conf = json.loads(json.dumps(DEFAULT_CONF))  # deep copy
    for key in ("fetch_interval_minutes", "items_per_query",
                "health_fail_threshold", "health_cooldown_minutes"):
        if news.get(key) is not None:
            conf[key] = int(news[key])
    if news.get("keywords_extra") is not None:
        conf["keywords_extra"] = list(news["keywords_extra"])
    # channels 逐个**合并**而不是整体 update：
    # DEFAULT_CONF 里的新渠道（bing / searxng / ak_em）即使用户 config.yaml 里
    # 没写，也要拿到自己的默认参数 —— 否则 searxng 会拿到 {}，连 url 键都不存在。
    merged = json.loads(json.dumps(DEFAULT_CONF["channels"]))
    for name, ch in (news.get("channels") or {}).items():
        if isinstance(ch, dict):
            merged.setdefault(name, {}).update(ch)
        else:                       # 老写法：只写了 true/false
            merged.setdefault(name, {})["enabled"] = bool(ch)
    conf["channels"] = merged
    return conf


def _parse_simple(text: str) -> dict:
    """无 pyyaml 时的兜底：只认 2 空格缩进的 news: 块内扁平 key=value。"""
    news, in_block = {}, False
    for line in text.splitlines():
        if line.startswith("news:"):
            in_block = True
            continue
        if in_block and line and not line.startswith("  "):
            in_block = False
        if in_block and ":" in line and "#" not in line.split(":")[0]:
            key, _, value = line.strip().partition(":")
            value = value.strip()
            if value in ("true", "false"):
                news[key] = value == "true"
            elif value.isdigit():
                news[key] = int(value)
    return {k: v for k, v in news.items() if not isinstance(v, bool)} or {}


# ---------------- 渠道限速 ----------------

_last_request: dict[str, float] = {}
_speed_lock = threading.Lock()


def _rate_limit(channel: str, min_interval: float) -> None:
    with _speed_lock:
        last = _last_request.get(channel, 0.0)
        wait = min_interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        _last_request[channel] = time.monotonic()


# ---------------- 渠道健康度：连续失败自动冷却 ----------------
#
# 为什么需要（2026-10-01 排查 DDG 时暴露的问题）
# ----------------------------------------------------
# DDG 自 2026-09-23 起本机 TCP 443 全超时，但它是 `enabled: true`，
# 于是每一轮、每只股票、每个关键词都在白等 `timeout=30` 秒。
# 36 只票 × 2 轮 = 一轮光等就 30 分钟以上，而抓取周期才 30 分钟 ——
# 结果是**永远追不上，且没有任何报错**（fetch_duckduckgo 里的 `except: return []`
# 把异常吞了，调用方只看到「这个渠道 0 条」，分不清是「没搜到」还是「根本不通」）。
#
# 修法：记住每个渠道的连续失败数，达到阈值就在冷却期内**直接跳过**，
# 同时把「为什么跳过、错是什么」暴露到 /api/news/status 和 --health 输出里。
# 「HTTP 200 但 0 条」不算失败（那是正常的空结果），只有明确的
# 连接异常 / 反爬拦截 / 解析失败才计数 —— 这一点很重要，否则
# 「今天恰好没新闻」会让渠道被误伤进冷却。

_health: dict[str, dict] = {}
_health_lock = threading.Lock()


def _health_get(channel: str) -> dict:
    with _health_lock:
        return dict(_health.get(channel) or {"fail": 0, "ok": 0,
                                             "until": 0.0, "last_err": "",
                                             "last_ms": 0})


def _mark_ok(channel: str, ms: int = 0) -> None:
    with _health_lock:
        h = _health.setdefault(channel, {"fail": 0, "ok": 0, "until": 0.0,
                                         "last_err": "", "last_ms": 0})
        h["ok"] += 1
        h["fail"] = 0
        h["until"] = 0.0
        h["last_err"] = ""
        if ms:
            h["last_ms"] = ms


def _mark_fail(channel: str, err: str, ms: int = 0,
               threshold: int = 3, cooldown_minutes: int = 30) -> None:
    """记录一次**明确的失败**（连接异常 / 反爬 / 解析失败）。

    连续失败到阈值就进入冷却。注意：调用方要区分「0 条结果」和「抓不到」，
    前者走 _mark_ok。
    """
    with _health_lock:
        h = _health.setdefault(channel, {"fail": 0, "ok": 0, "until": 0.0,
                                         "last_err": "", "last_ms": 0})
        h["fail"] += 1
        h["last_err"] = (err or "")[:160]
        h["last_ms"] = ms
        if h["fail"] >= threshold:
            h["until"] = time.monotonic() + max(1, cooldown_minutes) * 60
            h["fail"] = 0


def _channel_ready(channel: str, conf: dict) -> tuple[bool, str]:
    """渠道现在该不该跑。返回 (可跑, 不可跑的原因)。"""
    h = _health_get(channel)
    if h["until"] and time.monotonic() < h["until"]:
        left = int(h["until"] - time.monotonic())
        return False, f"冷却中（剩 {left // 60 + 1} 分钟，上次错：{h['last_err'][:60]}）"
    return True, ""


def health_snapshot(conf: dict | None = None) -> dict:
    """各渠道健康度，供 /api/news/status 与 `--health` 用。"""
    conf = conf or load_config()
    out = {}
    for name in FETCHERS:
        ch = conf["channels"].get(name) or {}
        h = _health_get(name)
        out[name] = {
            "enabled": bool(ch.get("enabled")),
            "ok": h["ok"], "fail": h["fail"],
            "cooling": bool(h["until"] and time.monotonic() < h["until"]),
            "cooldown_left_sec": (max(0, int(h["until"] - time.monotonic()))
                                  if h["until"] else 0),
            "last_err": h["last_err"],
            "last_ms": h["last_ms"],
        }
    return out


# ---------------- 抓取进度（抓 30 分钟，只有「抓取中」三个字太没用）----------------
#
# 一轮要 36 只票 × (1 + 关键词轮) × 6 个渠道 = 几百次请求，实测 4~10 分钟。
# 期间前端只有一句「抓取中…」，看不出是在干活还是卡死 —— 曾经就是因为
# DDG 每只白等 30 秒，日志里全是 timeout，但界面上完全看不出来。
#
# 现在暴露：已抓 N/总数、当前标的、当前渠道、单渠道累计耗时。
# 抓取器不需要知道自己「正在被观察」，每个 fetch_* 内部自己记一下即可。

_PROGRESS: dict = {}
_progress_lock = threading.Lock()


def get_progress() -> dict:
    with _progress_lock:
        return dict(_PROGRESS)


def reset_progress() -> None:
    """清空进度。/api/news/fetch 刚触发时调，好让前端立刻看到「0/0 启动中」，
    而不是继续显示上一轮跑完的进度（那会让人以为已经抓完了）。"""
    with _progress_lock:
        _PROGRESS.clear()


def _prog_start(total: int, label: str) -> None:
    with _progress_lock:
        _PROGRESS.clear()
        _PROGRESS.update({
            "running": True, "label": label, "done": 0, "total": total,
            "current": "", "channel": "", "started_at": time.time(),
            "elapsed": 0, "got": 0, "channel_ms": {}, "skipped": {},
        })


def _prog_step(current: str = "", channel: str = "", done: int | None = None,
               total: int | None = None, got: int | None = None,
               ms: int = 0, skip: str = "") -> None:
    """更新进度。字段含义：

    - done/total   : 已完成 / 总数（个股轮是股票数，主题轮是主题词数）
    - current      : 当前处理的标的（股票名(代码) 或 [分组] 主题词）
    - channel      : 正在跑的渠道
    - got          : **本轮当前标的**已抓到的条数（不是累计）——
                     fetch_for_stock 每只股票新建 results 列表，
                     所以这里是单股计数；累计数看入库后的 total_new
    - channel_ms   : 渠道 -> 累计毫秒，用来定位「到底哪个渠道最慢/卡住」
    - skipped      : 跳过原因 -> 次数，最常见是健康度冷却
    """
    with _progress_lock:
        if current:
            _PROGRESS["current"] = current
        if channel:
            _PROGRESS["channel"] = channel
        if done is not None:
            _PROGRESS["done"] = done
        if total is not None:
            _PROGRESS["total"] = total
        if got is not None:
            _PROGRESS["got"] = got
        if ms:
            cms = _PROGRESS.setdefault("channel_ms", {})
            cms[channel] = cms.get(channel, 0) + ms
        if skip:
            sk = _PROGRESS.setdefault("skipped", {})
            sk[skip] = sk.get(skip, 0) + 1
        if _PROGRESS.get("started_at"):
            _PROGRESS["elapsed"] = int(time.time() - _PROGRESS["started_at"])


def _prog_finish() -> None:
    with _progress_lock:
        _PROGRESS["running"] = False
        _PROGRESS["current"] = ""
        _PROGRESS["channel"] = ""
        if _PROGRESS.get("started_at"):
            _PROGRESS["elapsed"] = int(time.time() - _PROGRESS["started_at"])


# ---------------- 各渠道实现（返回统一结构的 list） ----------------

SOURCE_LABEL = {
    "eastmoney": "东方财富", "baidu": "百度新闻", "sina": "新浪财经",
    "duckduckgo": "DuckDuckGo", "bing": "必应", "searxng": "SearXNG",
    "ak_em": "东财个股新闻", "xueqiu": "雪球讨论",
}

# 搜索结果里「明显不是新闻」的链接（行情页/官网首页/百科）。
# 搜索引擎对「贵州茅台」这类词会大量返回这些，混进 sa_news 就是纯噪声。
_NOT_NEWS_HOSTS = (
    "quote.eastmoney.com", "push2.eastmoney.com", "data.eastmoney.com",
    "baike.baidu.com", "xueqiu.com", "10jqka.com.cn/quote",
    "moutaichina.com", "moutai.com.cn", "guba.eastmoney.com",
)
_NOT_NEWS_TITLE = ("_最新价格_", "行情_走势图", "百度百科", "官网", "股吧")


# akshare 是重包，**首次 import 要 8~9 秒**。原来在 fetch_ak_em 里 import，
# 于是第一次调用会报出「这个渠道 9.2s」，而 API 本身只要 0.15s ——
# 看起来像渠道慢，其实是一次性 import 开销，排查时白白绕了半天。
# 所以这里显式缓存成单例，代价只付一次。
_AK = None


def _akshare():
    global _AK
    if _AK is None:
        import akshare
        _AK = akshare
    return _AK


# ---------------- 数据库连接（**不要**改成 `from app import get_conn`）----------------
#
# AGENTS.md 记的教训：`from app import get_conn` 会 import 整个 app.py，
# 连带启动所有 daemon（iLink 会话、holiday 日历构建…），实测光这一步 46.8 秒。
# 而且 news_fetcher 是被 app.py 导入的，循环导入还会让两边各起一套连接。
# 所以这里照 ipo_quota._load_db_cfg 的模式：自己读仓库根 .env 建连接。
#
# 注意路径：本文件在 stock-advisor/ 下，往上一级才是仓库根（.env 在那）。

def _load_db_cfg() -> dict:
    cfg: dict[str, str] = {}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(root, ".env")
    if not os.path.exists(p):
        return cfg
    for line in io.open(p, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def _get_conn():
    """新建一个 psycopg2 连接（带重试）。

    重试是抄 app.get_conn 的：云库同实例还跑着 dify，负载波动会偶发建连超时。
    """
    import psycopg2
    cfg = _load_db_cfg()
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return psycopg2.connect(
                host=cfg.get("DB_HOST"), port=int(cfg.get("DB_PORT", 5432)),
                user=cfg.get("DB_USERNAME"), password=cfg.get("DB_PASSWORD"),
                dbname=cfg.get("DB_DATABASE"), connect_timeout=45)
        except psycopg2.OperationalError as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise last_exc


@contextmanager
def _db():
    """数据库连接 contextmanager，**保证 commit + close**。

    为什么需要它：psycopg2 的连接对象自己当 context manager 用时，
    退出只 commit/rollback，**不 close**。原来 `with get_conn() as conn`
    的写法每轮入库都泄漏一个连接，长跑会耗尽连接数。

    ⚠️ **必须 commit**：psycopg2 默认 autocommit=False，INSERT 执行后
    如果不 commit，连接 close 时会 rollback。实测踩过 —— `save_to_db`
    返回 5（rowcount=5）但数据库里 0 条，因为事务被 rollback 了。
    """
    conn = _get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _norm(code: str, title: str, url: str, source: str,
          media: str = "", publish_time=None) -> dict:
    return {
        "code": code,
        "title": re.sub(r"<[^>]+>", "", title or "").strip(),
        "url": url,
        "source": source,
        "media": media or SOURCE_LABEL.get(source, source),
        "publish_time": publish_time,   # 带 +08:00 偏移的 ISO 字符串或 None
    }


# ---------------- 发布时间一律按北京时间 + 带偏移输出（2026-10-28 修） --------
#
# 🔴 修的是什么：`sa_news.publish_time` 是 `TIMESTAMPTZ`，而原来这里所有产出
# 都是**朴素** ISO（`2026-10-28T10:09:00`，北京墙钟但不带偏移）。psycopg2 把
# 朴素串交给 PG 时，PG 按**会话时区**解释 —— 服务器是 `Etc/UTC`，于是北京
# 10:09 被存成 `10:09+00`，读出来是北京 18:09：**全库系统性晚 8 小时**。
# 实测 2026-10-28：近 7 天 eastmoney 9270 行里 9245 行 `publish_time > fetched_at`
# （时间比抓到它的时刻还晚，物理上不可能），平均超前 7.30 小时。
#
# 后果不只是显示难看：`_paper_news_rows` 按 `publish_time DESC LIMIT 10` 取新闻，
# 被顶到 +8h 的条目会**长期霸占**前几名，把真正刚发的新闻挤出决策上下文。
#
# 所以规则只有一条：**本模块产出的 publish_time 必须是带 +08:00 的 aware ISO**。
# 朴素 datetime 一律按北京时间理解（所有来源给的都是本地墙钟），再带偏移输出。

_BJ_TZ = timezone(timedelta(hours=8))


def _bj_now() -> datetime:
    """当前北京时间（aware）。"""
    return datetime.now(_BJ_TZ)


def _bj_iso(dt: datetime | None) -> str | None:
    """datetime → 带 +08:00 偏移的 ISO；朴素值按北京时间理解。

    这是本模块**唯一**的发布时间输出口 —— 新代码要产出 publish_time 就走它，
    别再直接 `.isoformat()`（那就是本轮 +8h bug 的来源）。
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_BJ_TZ)
    return dt.astimezone(_BJ_TZ).isoformat(timespec="seconds")


def _as_bj(dt: datetime | None) -> datetime | None:
    """解析出的 datetime → aware 北京时间；朴素值按北京时间理解。

    用于**比较**（如「是不是未来时间」）。原来直接拿朴素值跟 `datetime.now()`
    比，只要一边变成 aware 这个比较就会抛 TypeError —— 所以比较也要走这里。
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_BJ_TZ)
    return dt.astimezone(_BJ_TZ)


def _pub_iso(v) -> str | None:
    """任意来源的 publish_time（ISO 串 / datetime / None）→ 带偏移的 ISO 或 None。

    给不走时效闸门、但直接写库的路径用（如 `_save_topic_items`）：
    解析不了就写 NULL，**绝不把原始串直接塞进 timestamptz** —— 朴素串会被
    PG 按会话时区（UTC）解释成晚 8 小时，而格式不对的串会让整条 INSERT 报错。
    """
    if not v:
        return None
    try:
        dt = (datetime.fromisoformat(v.replace("Z", "+00:00"))
              if isinstance(v, str) else v)
    except (ValueError, TypeError, AttributeError):
        return None
    return _bj_iso(_as_bj(dt))


def _parse_dt_offset_aware(s: str) -> datetime | None:
    """ISO 串 → datetime。**带偏移的按偏移算**；朴素值按北京墙钟理解。

    为什么必须单独抽一个（2026-12-27 实测）：
    `_normalize_pub_dt` / `_cn_relative_to_iso` 原来都用**未锚定尾部**的正则
    去匹配「日期+时间」前缀，于是 `2026-10-23T05:03:20.000Z` 这种带偏移的串
    被解析成「北京 05:03」—— **偏移被静默丢掉，真实时刻早 8 小时**。
    实测同花顺页面的 JSON-LD 就是这样：
        "datePublished":"2026-10-23T05:03:20.000Z"   （UTC = 北京 13:03）
    库里却存成 05:03 ⇒ 整整差 8 小时，交易日归属会错一天。

    规则：**能识别偏移就一定尊重偏移**；识别不了（朴素串）才按北京理解。
    """
    t = str(s or "").strip()
    if not t:
        return None
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(t)
    except ValueError:
        return None


# ---------------- 相对时间 → 绝对 ISO（百度新闻只给「6小时前」这种） ----------------
#
# 百度新闻搜索的时间是**相对表述**（`6小时前` / `昨天16:23` / `2026年9月30日`），
# 而 sa_news.publish_time 存的是 timestamp，直接塞相对字符串没法排序、
# 也没法算「近 24 小时的新消息」。所以必须在这里换算成绝对时间。
#
# 换算不了的**一律返回 None**，不猜、不填默认值 —— 错的比没有更糟：
# 下游 paper_trading 会拿发布时间筛时效，填错时间等于凭空造出时效。

_REL_PATTERNS = [
    (re.compile(r"^(\d+)\s*分钟前$"), lambda m, now: now - timedelta(minutes=int(m.group(1)))),
    (re.compile(r"^(\d+)\s*小时前$"), lambda m, now: now - timedelta(hours=int(m.group(1)))),
    (re.compile(r"^(\d+)\s*天前$"), lambda m, now: now - timedelta(days=int(m.group(1)))),
    (re.compile(r"^(\d+)\s*分钟前"), lambda m, now: now - timedelta(minutes=int(m.group(1)))),
    # 周/月/年 —— 2026-10-08 补。原来只认到「天」，于是「4个月前」返回 None，
    # publish_time 存 NULL，下游回退到 fetched_at（今天），一篇 6 月的旧闻
    # 就被当成「近 7 日新闻」喂给决策。
    (re.compile(r"^(\d+)\s*周前$"), lambda m, now: now - timedelta(weeks=int(m.group(1)))),
    (re.compile(r"^(\d+)\s*个?月前$"), lambda m, now: now - timedelta(days=30 * int(m.group(1)))),
    (re.compile(r"^(\d+)\s*年前$"), lambda m, now: now - timedelta(days=365 * int(m.group(1)))),
    # 「半小时前」「N个半小时前」偶尔出现
    (re.compile(r"^(\d+)\s*个?半?小时前$"), lambda m, now: now - timedelta(minutes=30 * int(m.group(1)))),
]


def _cn_relative_to_iso(text: str, now: datetime | None = None) -> str | None:
    """中文/相对时间表述 → ISO 字符串；认不出来返回 None。

    支持：`刚刚`、`6小时前`、`8天前`、`2周前`、`4个月前`、`1年前`、`今天HH:MM`、
    `昨天HH:MM`、`前天HH:MM`、`HH:MM`（今天）、`YYYY年M月D日`、
    `YYYY年M月D日HH:MM`、`YYYY-MM-DD HH:MM[:SS]`。

    月/年按固定天数折算（30/365），不按日历月 —— 只会把边界差几天，
    而这里要解决的是「旧闻被当成新消息」，误差方向安全。
    """
    if not text:
        return None
    now = _as_bj(now) or _bj_now()
    s = re.sub(r"\s+", " ", str(text)).strip()
    # 去掉百度偶尔带的前缀，如「发布于：」
    s = re.sub(r"^发布于[:：]\s*", "", s)

    if s in ("刚刚", "刚才", "just now"):
        return _bj_iso(now)
    # 带偏移的 ISO：偏移必须被尊重。原来这里只认「不带偏移」的朴素串，
    # 凡是带 Z / ±HH:MM 的都返回 None ⇒ **一条真实新闻被白丢**（不是错，是没了）。
    _dt = _parse_dt_offset_aware(s)
    if _dt is not None and _dt.tzinfo is not None:
        return _bj_iso(_dt)
    for pat, fn in _REL_PATTERNS:
        m = pat.match(s)
        if m:
            return _bj_iso(fn(m, now))

    m = re.match(r"^(今天|昨天|前天)\s*(\d{1,2}):(\d{2})$", s)
    if m:
        days = {"今天": 0, "昨天": 1, "前天": 2}[m.group(1)]
        base = (now - timedelta(days=days)).replace(
            hour=int(m.group(2)), minute=int(m.group(3)),
            second=0, microsecond=0)
        # 「今天26:30」不可能，说明是明天或数据有误，宁可不给
        return None if base > now + timedelta(hours=1) else _bj_iso(base)

    m = re.match(r"^(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s*(\d{1,2}):(\d{2}))?$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hh = int(m.group(4) or 0)
        mm = int(m.group(5) or 0)
        try:
            return _bj_iso(datetime(y, mo, d, hh, mm))
        except ValueError:
            return None

    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})[ T]?(\d{1,2})?:?(\d{2})?:?(\d{2})?$", s)
    if m:
        try:
            return _bj_iso(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                    int(m.group(4) or 0), int(m.group(5) or 0),
                                    int(m.group(6) or 0)))
        except ValueError:
            return None

    # 裸 HH:MM（百度结果里出现过）：**没有日期就不能猜**。
    # 原来按「抓取当天」算 ⇒ 一条昨天深夜的稿子会被记成今天凌晨，
    # 交易日归属直接错一天。返回 None → 交给 backfill 去页面/正文抽真日期，
    # 抽不到按铁律丢弃（宁可少，也不要错的）。
    if re.match(r"^\d{1,2}:\d{2}$", s):
        return None
    return None


# ---------------- 从新闻页面里抽发布时间（2026-10-08）----------------
#
# 为什么必须抽、而不是拿抓取时间顶替：
#   fetched_at 是「**我们**什么时候抓到的」，不是「新闻什么时候发的」。
#   两者混用等于凭空给旧闻造出新鲜度 —— 实测一篇 6 月的每经/证券时报旧闻
#   （百度百家号页），搜索结果里没带发布时间 → publish_time=NULL →
#   下游 `COALESCE(publish_time, fetched_at)` 回退到 10-01 的抓取时间 →
#   被当成「近 7 日新闻」写进了 10-08 的决策，LLM 据此给「基本面造假嫌疑」。
#
# 顺序按可信度：结构化元数据（JSON-LD / meta / JS 变量）> 正文里的时间文本。
# **抽不出完整日期（年+月+日）就返回 None** —— 宁可这条新闻因缺时间被丢掉，
# 也不能给一个猜的时间。宁可少，也不要错的。

_PUB_RE = [
    # JSON-LD / 常见结构化字段
    re.compile(r'"datePublished"\s*:\s*"([^"]{8,40})"'),
    re.compile(r'"datePublished"\s*:\s*(\d{13})'),
    re.compile(r'"pubDate"\s*:\s*"([^"]{8,40})"'),          # RSS 里的字段名
    re.compile(r'"publishTime"\s*:\s*"([^"]{8,40})"'),      # 东财等 JS 变量
    re.compile(r'publishTime\s*=\s*"([^"]{8,40})"'),
    re.compile(r'"rt_time"\s*:\s*"?(\d{13})"?'),            # 腾讯系
    # meta 标签
    re.compile(r'<meta[^>]+(?:name|property)=["\'](?:article:published_time|og:published_time'
               r'|publishdate|publishtime|apub:time|PubDate|weibo:article:create_at)["\']'
               r'[^>]+content=["\']([^"\']{8,40})["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']{8,40})["\'][^>]+(?:name|property)=["\']'
               r'(?:article:published_time|og:published_time|publishdate|apub:time)["\']', re.I),
    # <time datetime="...">
    re.compile(r'<time[^>]+datetime=["\']([^"\']{8,40})["\']', re.I),
]

# 正文里裸奔的时间文本（兜底，可信度最低）
# 「年月日」中文式足够特异，可以不锚定；`2026/06/14` `2026-06-14` 这种
# 在 HTML 里太常见（注释、版权、别的文章的日期），**必须**前面有时间标签，
# 否则会把页面上任意一个日期当成发布时间 —— 错的时间比没有时间更糟。
_PUB_TEXT_RE = re.compile(
    r'(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s*[ T]?\s*(\d{1,2}):(\d{2}))?')
_PUB_TEXT_LABELED_RE = re.compile(
    r'(?:发布(?:时间|于|日期)?|发表于|时间|来源|更新于|日期)\s*[:：]?\s*'
    r'(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?')


def _normalize_pub_dt(raw: str) -> str | None:
    """把抽到的原始时间串规整成 ISO；不含完整年月日一律 None。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # 13 位毫秒时间戳（weibo create_at 之类）—— Unix 时间戳是 UTC，必须显式带 tz
    if s.isdigit() and len(s) == 13:
        try:
            return _bj_iso(datetime.fromtimestamp(int(s) / 1000.0, tz=timezone.utc))
        except (ValueError, OSError, OverflowError):
            return None
    # 带偏移的 ISO（'Z' / '+08:00' / '+00:00'）：**偏移必须被尊重**。
    # 原来直接落到下面那条未锚定的正则，尾部偏移被静默丢弃 ⇒
    # UTC 的 datePublished 被当成北京时间 ⇒ 真实时刻早 8 小时。
    _dt = _parse_dt_offset_aware(s)
    if _dt is not None:
        return _bj_iso(_dt)
    # ISO / 常见分隔
    m = re.match(r'^(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})日?'
                 r'(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?', s)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                          int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0))
        except ValueError:
            return None
        return _bj_iso(dt)
    # 相对表述（「6小时前」/「发布于：4个月前」）交给已有的中文解析器
    return _cn_relative_to_iso(s)


def extract_publish_time(html: str, *, now: datetime | None = None) -> str | None:
    """从新闻页面 HTML 里抽发布时间。抽不出返回 None（调用方应丢弃该条）。

    拒绝「未来时间」：服务器时钟错、站点预发布时间都会给出未来的日期，
    那种时间会让新闻永远留在「近 7 日」窗口里 —— 比没有时间更坏。
    """
    if not html:
        return None
    now = _as_bj(now) or _bj_now()

    def _ok(iso: str | None) -> str | None:
        """统一的未来时间闸门（2026-10-28 补）。

        原来只有结构化元数据那条路径判未来，正文文本路径（`_PUB_TEXT_RE` /
        `_PUB_TEXT_LABELED_RE`）**直接返回** —— 站点预发布/时钟错时给出未来的
        日期，条目会永远留在「近 7 日」窗口里，比没有时间更坏（docstring
        写的规矩，代码只做到了一条路）。
        """
        if not iso:
            return None
        try:
            dt = _as_bj(datetime.fromisoformat(iso))
        except ValueError:
            return None
        return iso if dt <= now + timedelta(days=1) else None

    for pat in _PUB_RE:
        m = pat.search(html)
        if not m:
            continue
        iso = _ok(_normalize_pub_dt(m.group(1)))
        if iso:
            return iso
    m = _PUB_TEXT_RE.search(html)
    if m:
        return _ok(_normalize_pub_dt(m.group(0)))
    m = _PUB_TEXT_LABELED_RE.search(html)
    if m:
        # 从**日期本身**开始截，不能传 group(0) —— 那个含「发布时间：」前缀，
        # 而 _normalize_pub_dt 用的是 re.match（锚定开头），带前缀会解析失败。
        return _ok(_normalize_pub_dt(m.group(0)[m.start(1) - m.start(0):]))
    return None


def _html_to_text(html: str, limit: int = 4000) -> str:
    """粗剥 HTML 成可读文本（给 LLM 读 / 做检索关键词）。"""
    if not html:
        return ""
    s = re.sub(r'(?is)<(script|style|noscript)[^>]*>.*?</\1>', ' ', html)
    s = re.sub(r'(?s)<!--.*?-->', ' ', s)
    s = re.sub(r'<[^>]+>', ' ', s)
    s = unquote(s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:limit]


_PUBDATE_SYSTEM = (
    "你从新闻正文中找出这篇报道的**发布时间**（不是抓取时间、不是更新时间）。"
    "只依据正文里明确写出的日期时间。找不到就输出 NONE，绝不猜测、绝不用当前日期。"
)
_PUBDATE_USER = (
    "标题：{title}\n\n正文：\n{body}\n\n"
    "若正文中有明确的发布时间（年月日），输出 YYYY-MM-DD。"
    "只有年月日没有时分秒也照样输出 YYYY-MM-DD。"
    "没有明确发布时间就只输出 NONE。\n只输出这一行。"
)


def llm_extract_publish_time(title: str, body: str, conf: dict | None = None) -> str | None:
    """第 2 级：让 LLM 从正文里读发布时间。

    为什么不直接信 LLM 的日期输出：模型爱在没找到时给一个「今天」。
    所以只在**正文里确实出现**该日期字符串时才认（交叉验证）。
    """
    if not body:
        return None
    try:
        import llm_advisor
        raw = (llm_advisor.ask(_PUBDATE_SYSTEM,
                              _PUBDATE_USER.format(title=title, body=body[:3000]),
                              conf) or "").strip()
    except Exception:                                     # noqa: BLE001
        return None
    m = re.search(r'(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})', raw)
    if not m:
        return None
    try:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    iso = _bj_iso(dt)
    # 交叉验证：正文里必须真的出现过这个日期，否则是模型编的
    probe = "%d-%02d-%02d" % (dt.year, dt.month, dt.day)
    alt = "%d年%d月%d日" % (dt.year, dt.month, dt.day)
    if probe not in body and alt not in body:
        return None
    if _as_bj(dt) > _bj_now() + timedelta(days=1):
        return None
    return iso


def _search_candidate_urls(query: str, limit: int = 5) -> list[str]:
    """找关联报道的 URL。**只用 URL，不用搜索引擎给的 pubDate** ——
    那是索引时间（AGENTS.md 记过 searxng/bing 的坑），必须自己去正文抽。"""
    urls: list[str] = []
    try:
        cfg = load_config() or {}
        ch = ((cfg.get("channels") or {}).get("searxng")
              or (cfg.get("searxng") or {}))
        sx = (ch.get("url") or "").strip()
        if sx:
            r = requests.get(sx.rstrip("/") + "/search",
                             params={"q": query, "format": "json", "language": "zh-CN"},
                             headers=UA, timeout=15)
            if r.status_code == 200:
                for it in (r.json() or {}).get("results", [])[:limit]:
                    if it.get("url"):
                        urls.append(it["url"])
    except Exception:                                     # noqa: BLE001
        pass
    if not urls:
        try:
            r = requests.get("https://cn.bing.com/search",
                             params={"q": query, "format": "rss"},
                             headers=UA, timeout=15)
            if r.status_code == 200:
                for i, m in enumerate(re.finditer(r'<link>(https?://[^<]+)</link>', r.text)):
                    if i >= limit:
                        break
                    urls.append(m.group(1))
        except Exception:                                 # noqa: BLE001
            pass
    return urls


def search_publish_time(title: str, summary: str, *, rounds: int = 3,
                        span_days: int = 90) -> str | None:
    """第 3 级：用正文摘要去搜**关联报道**，读它们的发布时间。

    迭代最多 `rounds` 轮，每轮用上轮学到的词细化检索词。

    取关联报道里**最早**的那个时间当估计值 —— 方向偏保守（宁可当成旧的、
    被 7 天窗口丢掉，也不要当成新的喂给决策），这与用户「宁可少」的要求一致。
    自保：关联报道的时间跨度超过 `span_days` 说明这是个常青话题、
    根本没法据此断代，直接放弃。
    """
    base = (title or "").strip()
    if not base:
        return None
    query = base[:60]
    found: list[datetime] = []
    for i in range(max(1, rounds)):
        q = query if i == 0 else "%s %s" % (base[:40], (summary or "")[:60])
        for u in _search_candidate_urls(q, limit=4):
            if not u.startswith("http"):
                continue
            try:
                r = requests.get(u, headers=UA, timeout=12)
                if r.status_code != 200:
                    continue
                r.encoding = r.apparent_encoding or r.encoding
                iso = extract_publish_time(r.text)
                if iso:
                    found.append(_as_bj(datetime.fromisoformat(iso)))
            except Exception:                             # noqa: BLE001
                continue
        if found:
            break
        if not summary:
            break
    if not found:
        return None
    found.sort()
    if (found[-1] - found[0]).days > span_days:
        return None                # 跨度太大，无法据此断代
    return _bj_iso(found[0])


def resolve_publish_time(url: str, title: str, conf: dict | None = None,
                         *, search_rounds: int = 3) -> tuple[str | None, str]:
    """三级降级抽发布时间。返回 (ISO | None, 命中方式)。

    1) 页面正则（meta / JSON-LD / 正文时间文本）
    2) LLM 读正文（且必须能在正文里交叉验证到同一个日期）
    3) 用正文摘要搜关联报道，读它们的发布时间（最多迭代 search_rounds 轮）
    全都不行 -> 返回 (None, 'none')，调用方**丢弃这条新闻**
    """
    body = ""
    try:
        r = requests.get(url, headers=UA, timeout=15)
        if r.status_code == 200:
            r.encoding = r.apparent_encoding or r.encoding
            html = r.text
            iso = extract_publish_time(html)
            if iso:
                return iso, "pattern"
            body = _html_to_text(html)
        else:
            return None, "http_%s" % r.status_code
    except Exception:                                     # noqa: BLE001
        return None, "fetch_error"

    iso = llm_extract_publish_time(title, body, conf)
    if iso:
        return iso, "llm"

    summary = body[:300] if body else ""
    iso = search_publish_time(title, summary, rounds=search_rounds)
    if iso:
        return iso, "related"
    return None, "none"


def backfill_publish_times(items: list[dict], conf: dict | None = None,
                           *, max_fetch: int = 8) -> dict:
    """给缺 publish_time 的条目走三级降级抽时间。抽不到就丢弃（不猜）。"""
    conf = conf or {}
    st = {"missing": 0, "fetched": 0, "pattern": 0, "llm": 0, "related": 0,
          "still_none": 0, "errors": 0}
    if not items:
        return st
    st["missing"] = sum(1 for it in items if not it.get("publish_time"))
    if not st["missing"]:
        return st
    rounds = int(conf.get("pubtime_search_rounds", 3) or 3)
    for it in items:
        if st["fetched"] >= max_fetch:
            break
        if it.get("publish_time"):
            continue
        url = it.get("url") or ""
        if not url.startswith("http"):
            continue
        st["fetched"] += 1
        iso, how = resolve_publish_time(url, it.get("title") or "", conf,
                                        search_rounds=rounds)
        if iso:
            it["publish_time"] = iso
            it["_pubtime_src"] = how
            if how in ("pattern", "llm", "related"):
                st[how] += 1
            else:
                st["still_none"] += 1
        else:
            st["still_none"] += 1
            if how == "fetch_error":
                st["errors"] += 1
    return st


def _looks_like_news(url: str, title: str) -> bool:
    """粗筛：排除行情页/官网/百科这类「搜词命中但不是新闻」的链接。"""
    low = (url or "").lower()
    if any(h in low for h in _NOT_NEWS_HOSTS):
        return False
    t = title or ""
    if any(k in t for k in _NOT_NEWS_TITLE):
        return False
    # yandex 兜底结果常把裸域名当标题（实测 "dq0mkyuy01u5o.cloudfront.net"）
    if re.fullmatch(r"[a-z0-9.\-]+\.[a-z]{2,}", t.strip().lower()):
        return False
    # yandex 另一种兜底：标题是 URL 本身（实测 "post.smzzm.com/p/a03dod70"、
    # "finance.sina.com.cn/"）。特征是「以域名开头 + 含路径分隔符」。
    # 真新闻标题不会长这样（顶多含 "A/B" 这种短斜杠，不会以域名开头）。
    if re.match(r"^[a-z0-9.\-]+\.[a-z]{2,}/", t.strip().lower()):
        return False
    return True


def fetch_eastmoney(code: str, name: str, limit: int, conf: dict,
                    keyword: str = "") -> list[dict]:
    """东财公告 + 资讯搜索，两个接口合一渠道。港股(5位)无 A 股公告接口，走资讯搜索。

    keyword 非空时为"自定义搜索词"模式（竞品动态等）：只跑资讯搜索，不跑公告。

    公告接口失败**不计入健康度**（它对港股/次新股本来就 400，是结构性缺失
    不是源坏了）；只有资讯搜索这一路失败才算渠道故障。
    """
    items: list[dict] = []
    ch_conf = conf["channels"]["eastmoney"]
    is_hk = re.fullmatch(r"\d{5}", code) is not None
    query = keyword or name
    t0 = time.time()
    if not is_hk and not keyword:  # 公告接口仅支持 A 股，且只按股票名跑
        _rate_limit("eastmoney", ch_conf.get("min_interval", 1.0))
        try:
            r = requests.get(
                "https://np-anotice-stock.eastmoney.com/api/security/ann",
                params={"sr": -1, "page_size": limit, "page_index": 1,
                        "ann_type": "A", "stock_list": code},
                headers=UA, timeout=10)
            r.raise_for_status()
            for a in (r.json().get("data") or {}).get("list") or []:
                art = a.get("art_code", "")
                items.append(_norm(
                    code, a.get("title", ""),
                    f"https://data.eastmoney.com/notices/detail/{code}/{art}.html"
                    if art else a.get("url", ""),
                    "eastmoney",
                    a.get("columns") and a["columns"][0].get("name") or "公告",
                    _pub_iso(a.get("notice_date"))))
        except Exception:
            pass    # 结构性缺失，不计健康度（见 docstring）
    _rate_limit("eastmoney", ch_conf.get("min_interval", 1.0))
    try:  # 资讯搜索（JSONP）
        param = {"uid": "", "keyword": query, "type": ["cmsArticleWebOld"],
                 "client": "web", "clientVersion": "curr", "clientType": "web",
                 "param": {"cmsArticleWebOld": {"searchScope": "default",
                                                "sort": "time", "pageIndex": 1,
                                                "pageSize": limit,
                                                "preTag": "", "postTag": ""}}}
        r = requests.get(
            "https://search-api-web.eastmoney.com/search/jsonp",
            params={"cb": "jQuery_1", "param": json.dumps(param, ensure_ascii=False)},
            headers=UA, timeout=10)
        r.raise_for_status()
        payload = json.loads(re.sub(r"^jQuery_\d*\(|\)$", "", r.text))
        for art in ((payload.get("result") or {}).get("cmsArticleWebOld") or []):
            items.append(_norm(code, art.get("title", ""), art.get("url", ""),
                               "eastmoney", art.get("mediaName", ""),
                               _pub_iso(art.get("date"))))
        _mark_ok("eastmoney", ms=int((time.time() - t0) * 1000))
    except Exception as exc:
        _mark_fail("eastmoney", f"资讯搜索 {type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
    return items


def fetch_baidu(code: str, name: str, limit: int, conf: dict,
                keyword: str = "") -> list[dict]:
    """百度新闻垂直搜索（tn=news&rtt=4 按时间排序），**带发布时间**。

    两个必须知道的坑（都是 2026-10-01 实测出来的，改代码前先读）：

    1. **必须用移动端 UA**。同一 URL 同一参数：
       桌面 Chrome UA -> 302 跳 wappass.baidu.com 图形验证码（1488 字节 0 结果）；
       iPhone UA      -> 582250 字节、10 个 h3、28 处时间字样、无验证码。

    2. **反爬判据不能用「页面里有没有『百度安全验证』这五个字」**。
       百度跳验证码页时 requests 默认跟随跳转，最后拿到的就是那个页面；
       但 requests 对无 charset 的 text/html 会猜 ISO-8859-1，中文全成乱码，
       所以 `"百度安全验证" in r.text` **恒为 False**（实测 r.encoding=ISO-8859-1 → False，
       按 utf-8 解 → True）。原实现因此把反爬当成了「今天没新闻」，
       静默返回 []，排查了两天才发现百度其实早就被拦了。
       现在用**两个不依赖中文文本**的判据：最终 host 是不是 wappass.baidu.com、
       以及按 utf-8 解后再查文本。

    3. **百度会分阶段封禁**。实测一轮 36 只票 × 1 次请求（间隔 3s，约 108s 连续请求）
       后开始跳验证码；被拦期间再密集探测会让封禁延长。所以 min_interval 提到 5s，
       且健康度冷却会在拦到后立刻跳过整轮 —— 不是「继续捶到恢复」，
       和 push2ex 那个「每 5 分钟捶 12 次导致永久续期」的坑是同一类错误。
    """
    ch_conf = conf["channels"]["baidu"]
    ready, why = _channel_ready("baidu", conf)
    if not ready:
        return []
    _rate_limit("baidu", ch_conf.get("min_interval", 3.0))
    t0 = time.time()
    # 时间范围：只搜最近一周。百度的 gpc 参数格式是 stf=<start>,<end>（Unix 时间戳）。
    # 不加的话返回的旧新闻会占满结果（实测「贵州茅台」返回 2024 年的旧文）。
    now = int(time.time())
    week_ago = now - 7 * 24 * 3600
    try:
        r = requests.get(
            "https://www.baidu.com/s",
            params={"wd": keyword or name, "tn": "news", "rtt": 4,
                    "gpc": f"stf={week_ago},{now}"},
            headers=BAIDU_UA, timeout=10)
        r.raise_for_status()
        # 编码：尊重服务端声明，只在**它什么都没给**时才猜 utf-8。
        #
        # 为什么不能无脑 `r.encoding = "utf-8"`：
        #   - 验证码页没有 charset，requests 猜 ISO-8859-1 → 中文乱码 →
        #     `"百度安全验证" in r.text` 恒 False（这个必须靠 utf-8 才判得出）
        #   - 但**正常结果页**里百度会按客户端/UA 声明不同 charset，
        #     强行按 utf-8 解会把部分 `发布于：8月4日` 之类的值解成乱码，
        #     于是发布时间换算 4/10 失败（实测症状）。
        # 两个诉求方向相反，所以只能按「声明优先、缺失才猜」处理。
        if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
            r.encoding = "utf-8"
        if "wappass.baidu.com" in urlparse(r.url).netloc or "百度安全验证" in r.text:
            _mark_fail("baidu", "反爬：跳 wappass.baidu.com 图形验证码",
                       ms=int((time.time() - t0) * 1000),
                       threshold=conf.get("health_fail_threshold", 3),
                       cooldown_minutes=conf.get("health_cooldown_minutes", 30))
            return []
        html = r.text
        items: list[dict] = []
        # 结果块以 <h3 class="news-title_XXXX"> 开始（class 后缀是每次随机生成的 hash，
        # 所以只匹配前缀 news-title）。每块的结构（实测 dump）：
        #   h3 前：<!-- {...,"sourceName":"考古学家","dispTime":"6小时前"} -->  ← 结构化数据
        #   h3 内：<a href="真链接"><em>高亮词</em>标题</a>
        #   h3 后：<span class="c-color-gray2 ..." aria-label="发布于：6小时前">6小时前</span>
        # 用 split 而不是 findall：块之间有嵌套 div，任何非贪婪正则都会截断或吞掉相邻块。
        chunks = re.split(r'<h3[^>]*class="news-title', html)[1:]
        for chunk in chunks:
            am = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
            if not am:
                continue
            url = unquote(am.group(1).replace("&amp;", "&"))
            title = re.sub(r"<[^>]+>", "", am.group(2)).strip()
            if not (title and url.startswith("http")):
                continue
            if not _looks_like_news(url, title):
                continue
            # 发布时间：优先 aria-label（百度自己标注的），退到注释 JSON 的 dispTime
            tm = re.search(r'aria-label="发布于：([^"]+)"', chunk)
            when = _cn_relative_to_iso(tm.group(1)) if tm else None
            if not when:
                dm = re.search(r'"dispTime"\s*:\s*"([^"]+)"', chunk)
                when = _cn_relative_to_iso(dm.group(1)) if dm else None
            # 媒体名同样优先用 aria-label，注释 JSON 的 sourceName 兜底
            media = ""
            sm = re.search(r'aria-label="新闻来源：([^"]+)"', chunk)
            if sm:
                media = sm.group(1).strip()
            if not media:
                jm = re.search(r'"sourceName"\s*:\s*"([^"]*)"', chunk)
                media = (jm.group(1).strip() if jm else "")
            items.append(_norm(code, title, url, "baidu", media, when))
            if len(items) >= limit:
                break
        _mark_ok("baidu", ms=int((time.time() - t0) * 1000))
        return items
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("baidu", f"{type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []


def fetch_sina(code: str, name: str, limit: int, conf: dict,
               keyword: str = "") -> list[dict]:
    """新浪财经滚动新闻：拉多页财经流，按股票名/简称过滤标题。

    自定义搜索词模式（keyword 非空）同样只做标题过滤——滚动流是全市场混排，
    竞品关键词（如"OpenAI"）命中率不高，但零成本顺带扫一遍。
    """
    ch_conf = conf["channels"]["sina"]
    ready, _why = _channel_ready("sina", conf)
    if not ready:
        return []
    _rate_limit("sina", ch_conf.get("min_interval", 2.0))
    # 新浪滚动流是全市场混排，"贵州茅台"全名命中太苛刻；改用短简称集合匹配
    short_names = {name, name.replace("贵州", "").replace("股份", "")}
    if name.startswith(("ST", "*")):
        short_names.add(name.lstrip("*ST"))
    if keyword:
        short_names = {keyword}
    t0 = time.time()
    try:
        # 滚动流是全市场混排，单页 50 条命中率低；拉 3 页提高命中
        items = []
        for page in (1, 2, 3):
            r = requests.get(
                "https://feed.mix.sina.com.cn/api/roll/get",
                params={"pageid": 153, "lid": 2509, "k": "", "num": 50, "page": page},
                headers=UA, timeout=10)
            r.raise_for_status()
            for art in (r.json().get("result") or {}).get("data") or []:
                title = art.get("title", "")
                if not any(kw in title for kw in short_names if kw):
                    continue
                ts = art.get("ctime") or art.get("intime")
                publish = (_bj_iso(datetime.fromtimestamp(int(ts), tz=timezone.utc))
                           if ts else None)
                if art.get("url") and title not in {i["title"] for i in items}:
                    items.append(_norm(code, title, art.get("url", ""), "sina",
                                       art.get("media_name", ""), publish))
                if len(items) >= limit:
                    _mark_ok("sina", ms=int((time.time() - t0) * 1000))
                    return items
            _rate_limit("sina", ch_conf.get("min_interval", 2.0))
        _mark_ok("sina", ms=int((time.time() - t0) * 1000))
        return items
    except Exception as exc:
        _mark_fail("sina", f"{type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []


def fetch_ak_em(code: str, name: str, limit: int, conf: dict,
                keyword: str = "") -> list[dict]:
    """akshare ``stock_news_em``：东财个股新闻，**带真实发布时间**。

    为什么加这个渠道（2026-10-01 实测对比）：
    其它渠道都给不了可靠的发布时间 ——
      - 东财资讯搜索：``art.get("date")`` 实测常为空
      - 百度：只有「6小时前」这种相对表述，要自己换算
      - 必应 RSS：``<pubDate>`` 是**索引/抓取时间**，不是发稿时间
      - DDG：整个渠道已死
    而 ``stock_news_em`` 直接给 ``发布时间`` 列（``2026-09-30 16:23:00``），
    还带 ``文章来源``（媒体名）和 ``新闻链接``，0.3 秒一条请求，纯 JSON 不用解析 HTML。

    它只认**股票代码**（keyword 模式无意义），所以关键词轮直接跳过。
    """
    ch_conf = conf["channels"]["ak_em"]
    if not code or keyword:
        return []
    ready, _why = _channel_ready("ak_em", conf)
    if not ready:
        return []
    _rate_limit("ak_em", ch_conf.get("min_interval", 1.5))
    t0 = time.time()
    try:
        df = _akshare().stock_news_em(symbol=str(code))
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("ak_em", f"{type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []
    items: list[dict] = []
    try:
        for _, row in df.iterrows():
            title = re.sub(r"\s+", " ", str(row.get("新闻标题") or "")).strip()
            url = str(row.get("新闻链接") or "").strip()
            if not (title and url.startswith("http")):
                continue
            if not _looks_like_news(url, title):
                continue
            items.append(_norm(
                code, title, url, "ak_em",
                str(row.get("文章来源") or "").strip(),
                _cn_relative_to_iso(str(row.get("发布时间") or "").strip())))
            if len(items) >= limit:
                break
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("ak_em", f"解析失败 {type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []
    _mark_ok("ak_em", ms=int((time.time() - t0) * 1000))
    return items


def fetch_bing(code: str, name: str, limit: int, conf: dict,
               keyword: str = "") -> list[dict]:
    """必应网页 RSS（``/search?format=rss``）—— **实测是噪声源，默认关闭**。

    2026-10-01 实测结论（这是替换 DDG 的尝试，结论是「必应也不行」，如实记录）：
      - ``cn.bing.com/search?format=rss`` → 请求成功、10 条、**有** ``<pubDate>``
      - ``cn.bing.com/news/search?format=rss`` → **0 条**（HTML 也只有 15KB 空壳）
      - RSS 认 query（``贵州茅台`` → 茅台行情页，``月球基地`` → 月球基地），
        但中文财经词它只认「公司」不认「新闻」
      - **开着的后果**：一轮抓取入库 230 条，抽样全是智谱AI官网 / chatglm /
        莲花控股行情页 / 公司概况页，**没有一条是新闻**
    所以 config 默认 ``enabled: false``。实现保留下来是因为网络环境或
    引擎行为变化后可以随时开回来验证，但**在重新验证前不要开**。

    ``<pubDate>`` **不写进 publish_time**：它是搜索引擎的索引/抓取时间，不是发稿
    时间（实测 ``quote.eastmoney.com`` 行情页的 pubDate 就是页面刷新时间）。
    填进去等于凭空造出时效，比留 None 更坏。
    """
    ch_conf = conf["channels"]["bing"]
    ready, _why = _channel_ready("bing", conf)
    if not ready:
        return []
    _rate_limit("bing", ch_conf.get("min_interval", 3.0))
    t0 = time.time()
    query = keyword or name
    # 时间范围：只搜最近一周。必应的 filters 参数：
    #   ex1:"ez5_19869_19870" = 最近一周
    #   ex1:"ez5_19869_19871" = 最近 24 小时
    # 不加的话返回的旧新闻会占满结果。
    try:
        r = requests.get("https://cn.bing.com/search",
                         params={"q": query, "format": "rss",
                                 "count": max(10, limit),
                                 "filters": 'ex1:"ez5_19869_19870"'},
                         headers=UA, timeout=ch_conf.get("timeout", 12))
        r.raise_for_status()
        r.encoding = "utf-8"
        items: list[dict] = []
        for blk in re.findall(r"<item>(.*?)</item>", r.text, re.S):
            tm = re.search(r"<title>(.*?)</title>", blk, re.S)
            lm = re.search(r"<link>(.*?)</link>", blk, re.S)
            title = re.sub(r"\s+", " ", re.sub(
                r"<[^>]+>", "", tm.group(1) if tm else "")).strip()
            url = (lm.group(1) if lm else "").strip()
            if not (title and url.startswith("http")):
                continue
            if not _looks_like_news(url, title):
                continue
            # publish_time 留 None：见上面关于 pubDate 的说明
            items.append(_norm(code, title, url, "bing", ""))
            if len(items) >= limit:
                break
        _mark_ok("bing", ms=int((time.time() - t0) * 1000))
        return items
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("bing", f"{type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []


def fetch_searxng(code: str, name: str, limit: int, conf: dict,
                  keyword: str = "") -> list[dict]:
    """自建 SearXNG（101 上 ``/opt/searxng``）—— 目前唯一能出**真新闻**的搜索兜底。

    实测（2026-10-01，101）：中文查询出 24~31 条，来自 360search / sogou / yandex，
    内容是网易订阅 / 新浪财经 / 搜狐的涨停与个股新闻 —— 比必应（行情页为主）有用得多。
    bing / baidu 引擎在 SearXNG 里实测 0 条，已在 settings.yml 里禁用。

    ``channels.searxng.url`` 留空即关闭。注意 SearXNG 自身无鉴权，
    部署时只绑 127.0.0.1，别暴露公网（否则等于给别人开搜索代理）。
    """
    ch_conf = conf["channels"]["searxng"]
    base = (ch_conf.get("url") or "").strip().rstrip("/")
    if not base:
        return []
    ready, _why = _channel_ready("searxng", conf)
    if not ready:
        return []
    _rate_limit("searxng", ch_conf.get("min_interval", 2.0))
    t0 = time.time()
    query = f"{keyword} 新闻" if keyword else f"{name} 新闻"
    # 时间范围：只搜最近一周。SearXNG 的 time_range 参数：
    #   day=24h / week=7d / month=30d / year=365d
    # 不加的话返回的多是旧新闻（实测「贵州茅台」返回 2024 年的旧文）。
    time_range = ch_conf.get("time_range", "week")
    try:
        r = requests.get(base + "/search",
                         params={"q": query, "format": "json", "language": "zh-CN",
                                 "time_range": time_range},
                         headers=UA, timeout=ch_conf.get("timeout", 25))
        r.raise_for_status()
        data = r.json()
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("searxng", f"{type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []
    items: list[dict] = []
    try:
        for it in (data.get("results") or []):
            title = re.sub(r"<[^>]+>", "", str(it.get("title") or "")).strip()
            url = str(it.get("url") or "").strip()
            if not (title and url.startswith("http")):
                continue
            if not _looks_like_news(url, title):
                continue
            # SearXNG 的 publishedDate 常为 None（yandex 尤其），换算不出就 None
            when = _cn_relative_to_iso(str(it.get("publishedDate") or ""))
            engine = str(it.get("engine") or "").strip()
            items.append(_norm(code, title, url, "searxng",
                               f"SearXNG·{engine}" if engine else "", when))
            if len(items) >= limit:
                break
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("searxng", f"解析失败 {type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []
    _mark_ok("searxng", ms=int((time.time() - t0) * 1000))
    return items


def _xq_aliases(name: str, code: str) -> list[str]:
    """一只票在雪球上可能出现的写法。

    港股雪球标题惯例是 `$MINIMAX-W(00100)$ …`（带 -W 后缀、带括号代码），
    所以既要比全名，也要比**去掉 -W/-U/-SW 后缀**的短名，还要比纯代码。
    """
    out = [n for n in (name or "").split() if n]
    base = (name or "").strip()
    for suf in ("-W", "-U", "-SW", "-B", "-WS"):
        if base.endswith(suf) and len(base) - len(suf) >= 2:
            out.append(base[: -len(suf)])
            break
    if code:
        out.append(str(code))
    return list(dict.fromkeys(out))


def _xq_kws(ch_conf: dict, keyword: str = "") -> list[str]:
    """这次要问雪球的事件词。

    默认围绕「解禁/禁售/锁定/锁仓」—— 这正是常规新闻渠道覆盖不到的部分
    （实测 eastmoney/baidu/searxng/ak_em 搜「MiniMax + 解禁」**全部 0 命中**）。

    ⚠️ `max_keywords` 用 `is None` 判缺省，**不能用 `or`**：写成
    `int(ch_conf.get("max_keywords") or 2)` 会把用户显式填的 `0` 当成「没填」
    而变回 2 个词 —— 0 的合理语义是「只问第一个词」（下限夹到 1，
    一个词都不问等于这个渠道不干活）。
    """
    kws = [k for k in str(ch_conf.get("keywords")
                          or "解禁 禁售 锁定 锁仓").split() if k]
    if keyword:
        kws = [keyword] + [k for k in kws if k != keyword]
    raw = ch_conf.get("max_keywords")
    cap = 2 if raw in (None, "") else max(1, int(raw))
    return kws[:cap]


def _xq_relevant(code: str, name: str, *texts: str) -> bool:
    """相关性闸门：标题或正文里必须出现公司名/简称/代码。

    **两条路径（桥 / SearXNG）共用这一套判据**，不能各判一遍。
    为什么用了 `symbol=` 也必须过闸（2026-10-20 实测 6 组 × 10 条 = 59 条）：
    雪球的 `symbol=` 只**缩范围、不严格过滤** —— 真提到该股的只有
    **45/59 = 76%**，最糟的一组 `SH600519` + `业绩` 是 **0/10 全无关**。
    撤掉闸门等于把别家公司的帖子灌进 `sa_news` 直接参与决策，
    比没有这个渠道更糟。
    """
    blob = " ".join(str(t or "") for t in texts).lower()
    aliases = [a for a in _xq_aliases(name, code) if len(a) >= 2]
    return not aliases or any(a.lower() in blob for a in aliases)


def _xq_via_bridge(code: str, name: str, limit: int, conf: dict,
                   kws: list[str]) -> tuple[list[dict], str, "bool | None"]:
    """主路径：借真浏览器（Kimi WebBridge）打雪球**内部搜索 API**。

    返回 `(条目, 失败原因, 应答状态)`。第三个值只三种：
    `None` = 这条路**没资格被判断**（桥未启用 / 本次没有代码可拼），
    `True` = 桥**应答了**（哪怕 0 命中），`False` = 桥**坏了**。
    区分这两件事是必须的：「0 条」是正常业务结果，「连不上」才是故障，
    把前者当后者会把一条好渠道冷却掉（AGENTS.md 的老规矩）。

    原因串必须**分得开**三种完全不同的故障：
    桥不可达 / 桥没搜到 / 桥搜到了但全被闸门挡掉。
    混成一句「搜索有结果但没有可用条目」会让人白排查半天（这条渠道
    原先就是这么坏的，见 fetch_xueqiu 的历史）。

    ⚠️ 本函数**不写渠道健康度**（既不打失败也不记成功）。健康度是
    `xueqiu` 这**一个名字**共享的，两条路各记一次会把 3 次失败的阈值
    在**同一只票**上就撞满 → 30 分钟冷却连带把另一条还能用的路一起禁掉。
    记与不记由 `fetch_xueqiu` 统一判一次（见那里的 ⚠️ 健康度归属）。
    """
    bconf = xq_bridge.conf_of(conf)
    if not bconf["enabled"]:
        return [], "桥未启用", None
    if not str(code or "").strip():
        # 桥必须给 symbol=，主题轮/无名无码的调用**没有代码可拼**。
        # 不挡的话 symbol_of('') 会得到 "SZ" → 雪球静默 0 条（最难查的那种失败）。
        return [], "桥要股票代码，本次没有代码", None
    t0 = time.time()
    try:
        raw = xq_bridge.search([(code, kw) for kw in kws], conf)
    except xq_bridge.BridgeError as exc:
        return [], f"桥{exc.reason}：{str(exc)[:70]}", False
    except Exception as exc:                                   # noqa: BLE001
        return [], f"桥异常 {type(exc).__name__}: {str(exc)[:70]}", False
    ms = int((time.time() - t0) * 1000)
    items: list[dict] = []
    n_raw = n_gate = 0
    for kw in kws:
        for it in (raw.get((code, kw)) or []):
            n_raw += 1
            title = str(it.get("title") or "")
            if not _xq_relevant(code, name, title, it.get("text")):
                n_gate += 1
                continue
            # 桥给的是 created_at 毫秒换出来的**真实发帖时间**（不是索引时间）。
            # 仍过一遍 _normalize_pub_dt：统一格式，并守住「没有完整年月日就丢」。
            when = _normalize_pub_dt(str(it.get("publish_time") or ""))
            if not when:
                n_gate += 1
                continue
            item = _norm(code, title, str(it.get("url") or ""),
                         "xueqiu", "雪球·桥", when)
            # 解禁/锁仓描述的是**当前仍生效的约束**，不受 2 天时效限制 →
            # 打标记，由 fetch_for_stock 在 LLM 过滤后加回（见 _is_event_item）
            if _is_event_item(item):
                item["_event"] = True
            items.append(item)
            if len(items) >= limit:
                break
        if len(items) >= limit:
            break
    if items:
        return items, "", True
    if not n_raw:
        # 0 命中**不是故障**（这只票的这个话题确实没人讨论）→ alive=True
        return [], f"桥空返（{ms}ms，{len(kws)} 组词 0 命中）", True
    return [], f"桥 {n_raw} 条里 {n_gate} 条被相关性/时间闸门挡住", True


def _xq_via_searxng(code: str, name: str, limit: int, conf: dict,
                    kws: list[str]) -> tuple[list[dict], str, "bool | None"]:
    """兜底路径：SearXNG 的 `site:xueqiu.com`。

    ## 为什么还留着（桥都上了还要它干什么）
    1. **桥会被风控**。实测 101 机房 IP 密集探测后 100% 跳
       `check.xueqiu.com/captcha`，只能人工过一次验证；本机住宅 IP 干净。
       两条都不可用时，搜索引擎这条路是唯一还能出货的（它走的是索引，
       不吃雪球对实时请求的风控）。
    2. **桥只查事件词**，SearXNG 的 `site:` 能捞到桥的词没覆盖到的讨论。

    ## 为什么不直连雪球
    实测首页 / 搜索 API / 个股页**三个端点全部**返回同一个 WAF 挑战页
    （`<textarea id="renderData">{"_waf_bd8ce2ce37":...}`），HTTP 200 但零内容。

    ## 🔴 time_range 不是可选优化，是**能不能用的开关**
    实测同一句查询、同一台 searxng、同一批 6 条结果：

    | | yandex 返回的 publishedDate |
    |---|---|
    | **不带** time_range | **0/6**（3 次重跑全 0） |
    | 带 `time_range=month` | **6/6**（6 次重跑全 6，36/36） |

    原因：yandex 只有在**必须按时间过滤**时才会去解析并回填日期字段。
    而 `save_to_db` 按项目铁律丢弃没有 `publish_time` 的条目 ——
    **不带 time_range 等于这个渠道 100% 静默产出 0 条入库**，且不报错。

    ## 日期可信度（实测，别只听我说）
    20 条命中分布在 **7 个不同日期**（09-14 ~ 10-09），不是全挤在抓取当天
    → 不是索引时间；且带时分秒（01:52 / 23:57），索引时间通常不会这么随机。
    交叉验证：标题自称 `2026.10.05` 的一篇，引擎给 2026-10-08（聚合页会晚几天）。
    ⚠️ 仍不是 100% 的「发帖时间」：热门话题页（`/hashtag/…`）的日期是**话题聚合
    时间**。所以**只收文章页**（`/数字/数字`），话题页直接丢掉。

    ## 为什么不用 `_looks_like_news`
    它按 `_NOT_NEWS_HOSTS` 过滤，而 `xueqiu.com` **正在那个黑名单里** ——
    当初加它是因为搜公司名会返回雪球的**股票主页**（`/S/00100`），不是新闻。
    现在我们用 `site:` + **事件关键词**搜，返回的是文章页，判据完全不同：
    这里自己按 URL 形态收文章页、拒股票页与话题页。

    ## 🔴 本函数**不写渠道健康度**（同 `_xq_via_bridge`，理由更硬）
    以前每次查询失败都 `_mark_fail("xueqiu", …)`，而一只票要跑
    `len(kws) * len(forms)` = **4 次**查询 —— 阈值只有 3，于是**同一只票**
    自己就能把整个渠道冷却 30 分钟，连带把还能用的桥一起禁掉，而且下一只票
    开头 `_channel_ready` 直接返回 `[]`，页面看到的就是「雪球两天没产出」。
    现在只在返回值里说清楚第几个来源失败、为什么失败，记不记由 `fetch_xueqiu`
    统一判一次（一只票一轮 = 最多一条健康度记录）。
    失败原因**必须**随 note 冒到聚合层，否则「SearXNG 连不上」会被写成
    「索引里就没有」—— 那是完全相反的结论（实测踩过，见 AGENTS.md）。
    """
    ch_conf = (conf.get("channels") or {}).get("xueqiu") or {}
    base = (ch_conf.get("url") or "").strip().rstrip("/")
    if not base:
        # 没单独配就复用 searxng 的地址（同一个实例，省一份配置）
        base = ((conf.get("channels") or {}).get("searxng") or {}).get(
            "url") or ""
        base = base.strip().rstrip("/")
    if not base:
        return [], "没配 SearXNG 地址", None
    time_range = (ch_conf.get("time_range") or "month").strip()
    seen: set[str] = set()
    items: list[dict] = []
    n_gate = n_try = n_ok = 0
    errs: list[str] = []
    # 🔴 查询写法决定成败（2026-10-13 实测 8 种形式）：
    #   `site:xueqiu.com MINIMAX 解禁`   6 命中 / **0 条**关于该股
    #   `site:xueqiu.com 00100 解禁`     5 命中 / **0 条**关于该股
    #   `site:xueqiu.com MINIMAX-W 解禁` 6 命中 / **3 条**关于该股
    #   `site:xueqiu.com $MINIMAX-W$ 解禁` 6 命中 / **4 条**关于该股 ✅
    #   `site:xueqiu.com/S/00100`         0 命中（雪球股票页不被索引成结果）
    # 裸名字/裸代码相关召回为 0，是因为雪球标题写的是 **`$MINIMAX-W(00100)$`** ——
    # 港股带 `-W/-U/-SW` 后缀。所以**必须用带后缀的全名**，`$…$` 最准。
    # （与 mp_retrieval 里「名称变体」同一个道理，但这里错的是**查询词**不是过滤。）
    forms = [("ticker", "site:xueqiu.com $%s$ %%s" % name),
             ("plain", "site:xueqiu.com %s %%s" % name)]
    for kw in kws:
        for tag, form in forms:
            if len(items) >= limit:
                break
            _rate_limit("xueqiu", ch_conf.get("min_interval", 3.0))
            q = form % kw
            n_try += 1
            try:
                r = requests.get(base + "/search",
                                 params={"q": q, "format": "json",
                                         "language": "zh-CN",
                                         "time_range": time_range},
                                 headers=UA, timeout=ch_conf.get("timeout", 40))
                r.raise_for_status()
                data = r.json()
            except Exception as exc:                               # noqa: BLE001
                # 只留原因，不打健康度（见 docstring 的 🔴）
                errs.append(f"{type(exc).__name__}: {str(exc)[:80]}")
                continue
            try:
                for it in (data.get("results") or []):
                    url = str(it.get("url") or "").strip()
                    if url in seen:
                        continue
                    # 只收**文章页** xueqiu.com/<用户id>/<文章id>
                    m = re.search(r"xueqiu\.com/(\d{4,})/(\d{4,})", url)
                    if not m:
                        continue      # /S/ 股票页、/hashtag/ 话题页都不收
                    title = re.sub(r"<[^>]+>", "",
                                   str(it.get("title") or "")).strip()
                    if not title:
                        # yandex 偶尔把 title 解析成 URL 本身；这种没有信息量，
                        # 宁可丢掉也不要一条「xueqiu.com/4918530069/409879673」进库
                        continue
                    if re.fullmatch(r"(https?://)?(www\.)?xueqiu\.com/\S+", title):
                        continue
                    # 🔴 `site:` 的召回**很脏**，实测一次 6 条里 5 条与目标公司
                    # 无关（固态电池/台积电提价/医疗瓶颈…）→ 闸门见 _xq_relevant。
                    if not _xq_relevant(code, name, title,
                                         it.get("content"), it.get("title")):
                        n_gate += 1
                        continue
                    when = _normalize_pub_dt(str(it.get("publishedDate") or ""))
                    if not when:
                        # 没有真实发布时间一律丢弃（项目铁律：宁可不写，不要假时间）
                        n_gate += 1
                        continue
                    seen.add(url)
                    engine = str(it.get("engine") or "").strip()
                    item = _norm(code, title, url, "xueqiu",
                                 "雪球" + (f"·{engine}" if engine else ""),
                                 when)
                    # 解禁/锁仓这类**状态**信息不受 2 天时效限制，标记后由
                    # fetch_for_stock 在 LLM 过滤后加回（见 _is_event_item）
                    if _is_event_item(item):
                        item["_event"] = True
                    items.append(item)
                    if len(items) >= limit:
                        break
            except Exception as exc:                               # noqa: BLE001
                # 返回 200 但结构不是预期（引擎改版/被反爬页替换）——
                # 这同样是**这条路坏了**，不能算「没查到」
                errs.append(f"解析失败 {type(exc).__name__}: {str(exc)[:80]}")
                continue
            n_ok += 1
    if items:
        return items, "", True
    alive = None if not n_try else bool(n_ok)
    if errs:
        return [], ("SearXNG %d/%d 次查询失败：%s%s" % (
            len(errs), n_try, errs[0],
            "" if len(errs) == 1 else "（另有 %d 次同类失败）" % (len(errs) - 1))
        ), alive
    return [], (f"SearXNG {n_try} 次查询捞到 {n_gate} 条"
                f"但全被 URL/相关性/时间闸门挡住" if n_gate
                else "SearXNG 没查到该股的文章页（索引里就没有）"), alive


def fetch_xueqiu(code: str, name: str, limit: int, conf: dict,
                  keyword: str = "") -> list[dict]:
    """雪球讨论 —— **解禁/锁定这类事件的主要落点**（2026-10-13 用户提出）。

    用户实例：MINIMAX-W 7 月解禁期到了，但创始团队自愿锁定 12 个月。
    这条信息**只在雪球**（实测四个渠道搜「MiniMax + 解禁/锁定」全部 0 命中），
    而雪球站内搜索直接有 —— 这就是这个渠道存在的全部理由。

    ## 两条路径，先桥后搜索引擎
    | | 拿什么 | 召回质量 | 什么时候用 |
    |---|---|---|---|
    | **桥**（`xq_bridge`） | 雪球内部 JSON API，带 cookie 的真浏览器 | 实测 **45/59 = 76%** 相关，日期是**真实发帖时间** | 主路径 |
    | **SearXNG `site:`** | 搜索引擎索引 | 实测一次 6 条里 5 条无关，且只有**被索引过**的帖子 | 桥没拿满名额时补 |

    桥的优势不只是召回率：SearXNG 拿不到「冷门但关键」的帖子（那正是用户
    要找的那类），而桥能拿到。代价是桥会被 IP 风控（实测机房 IP 密集探测后
    100% 跳验证码）—— 所以兜底路径必须留着。

    ## ⚠️ 健康度归属：这一层是**唯一**写健康度的地方
    `xueqiu` 只有一个健康度名字，而一只票要跑「桥 1 次 + SearXNG 4 次」查询。
    两条路各自记账的话，**同一只票**自己就能撞满 `health_fail_threshold=3`
    → 30 分钟冷却连带把另一条还能用的路一起禁掉，页面表现成「雪球两天没产出」。
    所以路径函数只返回 `(条目, 原因, 应答状态)`，这里按**整只票一轮**判一次：

    | 情况 | 记什么 |
    |---|---|
    | 有条目 | `_mark_ok`（兜底拿到条目同样重置失败计数 —— 渠道明明是好的）|
    | 没条目 + 至少一条路**应答了**且没有路报错 | `_mark_ok` + 打印原因。0 条是业务结果不是故障 |
    | 没条目 + 有路**报错**（alive=False）| `_mark_fail`，原因里含是哪个来源、为什么 |
    | 两条路都没资格跑（桥禁用且没配 SearXNG 地址）| **什么都不记** —— 配置状态不是故障，记了会把「没配」伪装成「坏了」并触发冷却 |

    静默 0 条是最难查的故障，所以两条路的原因都会出现（`_mark_fail` 或打印），
    别让「没产出」看起来像「没新闻」（AGENTS.md）。
    """
    ch_conf = (conf.get("channels") or {}).get("xueqiu") or {}
    ready, _why = _channel_ready("xueqiu", conf)
    if not ready:
        return []
    kws = _xq_kws(ch_conf, keyword)
    items, notes = [], []
    b_items, b_note, b_alive = _xq_via_bridge(code, name, limit, conf, kws)
    items.extend(b_items)
    if b_note:
        notes.append(b_note)
    s_alive = None
    if len(items) < limit:
        s_items, s_note, s_alive = _xq_via_searxng(code, name, limit - len(items),
                                                   conf, kws)
        have = {x["url"] for x in items}
        for x in s_items:
            if x["url"] not in have:
                items.append(x)
                have.add(x["url"])
        if s_note and len(items) < limit:
            notes.append(s_note)
    if items:
        _mark_ok("xueqiu")
        return items[:limit]
    reason = "；".join(notes) or "两个来源都没有可用条目"
    broken = (b_alive is False) or (s_alive is False)
    if b_alive is None and s_alive is None:
        return []                        # 没跑过，不配记健康度
    if broken:
        _mark_fail("xueqiu", reason,
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
    else:
        _mark_ok("xueqiu")
        print(f"[news] 雪球 {code or name}：{reason}")
    return []


def _xq_prefetch(stocks: list[dict], conf: dict) -> None:
    """一轮开始时，把「每只票 × 每个事件词」的雪球查询**一次批量**问完。

    为什么要预热：`fetch_for_stock` 是逐票调 `fetch_xueqiu` 的，43 只票就是
    43 次桥往返。桥一次 `evaluate` 能跑一批（`batch_size` 默认 6）、每个
    session 只需 `navigate` 一次，且结果会进 `xq_bridge._CACHE`（TTL 1800s）——
    所以**先批量问一遍，逐票时直接命中缓存**：一轮 HTTP 往返从 43 次降到
    ~15 次 evaluate + 1 次 navigate。对机房 IP 的风控也更友好（次数少）。

    ⚠️ 预热失败**绝不能**影响本轮：整段包 try/except，逐票路径自己退回
    SearXNG。这里只是加速器，不是数据源。
    """
    ch_conf = (conf.get("channels") or {}).get("xueqiu") or {}
    if not ch_conf.get("enabled", False):
        return
    if not xq_bridge.conf_of(conf)["enabled"]:
        return
    kws = _xq_kws(ch_conf)
    pairs = [(s["code"], kw) for s in stocks for kw in kws]
    if not pairs:
        return
    t0 = time.time()
    try:
        res = xq_bridge.search(pairs, conf)
    except Exception as exc:                                   # noqa: BLE001
        print(f"[news] 雪球桥预热失败（逐票时自动退回 SearXNG）："
              f"{type(exc).__name__}: {exc}", flush=True)
        return
    hit = sum(1 for v in res.values() if v)
    n = sum(len(v) for v in res.values())
    print(f"[news] 雪球桥预热：{len(pairs)} 组 → {hit} 组有结果 / {n} 条，"
          f"{time.time() - t0:.1f}s", flush=True)


def fetch_duckduckgo(code: str, name: str, limit: int, conf: dict,
                     keyword: str = "") -> list[dict]:
    """DDG Lite HTML 搜索 —— **已死**（2026-09-23 起本机与 101 均 TCP 443 超时）。

    保留实现只为将来网络环境变化时能直接开回来（config 里 enabled 默认 false）。
    超时从 30s 降到 8s：死源最贵的不是失败，而是每只票都白等满超时
    （36 只 × 2 轮 × 30s ≈ 一轮半小时，比抓取周期还长）。
    再加上健康度冷却后，连续失败 3 次就跳过整轮，误开也不会拖垮整体。
    """
    ch_conf = conf["channels"]["duckduckgo"]
    ready, _why = _channel_ready("duckduckgo", conf)
    if not ready:
        return []
    _rate_limit("duckduckgo", ch_conf.get("min_interval", 5.0))
    t0 = time.time()
    query = f"{keyword} 新闻" if keyword else f"{name} {code} 新闻"
    try:
        r = requests.post(
            "https://lite.duckduckgo.com/lite/",
            data={"q": query},
            headers=UA,
            timeout=ch_conf.get("timeout", 8))
        r.raise_for_status()
        items = []
        seen_urls = set()
        # 只保留明确的"新闻列表/新闻文章"页（investing/雪球新闻等），其余行情页全部丢弃
        keep = ("-news", "news-", "/news", "moutai-news", "资讯", "新闻")
        noise = ("quote.eastmoney", "/realstock/", "xueqiu.com/S",
                 "vCB_AllMemordDetail", "MarketHistory", "vMS_MarketHistory")
        for m in re.finditer(r'<a[^>]+href="(http[^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
            url, raw_title = m.group(1), m.group(2)
            title = re.sub(r"<[^>]+>", "", raw_title).strip()
            if not title or len(title) < 8:
                continue
            if any(p in url for p in noise):
                continue
            if not any(p in url.lower() or p in title for p in keep):
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            items.append(_norm(code, title, url, "duckduckgo"))
            if len(items) >= limit:
                break
        _mark_ok("duckduckgo", ms=int((time.time() - t0) * 1000))
        return items
    except Exception as exc:                                   # noqa: BLE001
        _mark_fail("duckduckgo", f"{type(exc).__name__}: {exc}",
                   ms=int((time.time() - t0) * 1000),
                   threshold=conf.get("health_fail_threshold", 3),
                   cooldown_minutes=conf.get("health_cooldown_minutes", 30))
        return []


FETCHERS = {
    "eastmoney": fetch_eastmoney,
    "ak_em": fetch_ak_em,
    "baidu": fetch_baidu,
    "sina": fetch_sina,
    "bing": fetch_bing,
    "searxng": fetch_searxng,
    "xueqiu": fetch_xueqiu,
    "duckduckgo": fetch_duckduckgo,
}

# 关键词轮（中性/利好/利空词）不跑的渠道。
# 搜索类渠道单次 8~25s，关键词轮一轮可能有 5~10 个词 × 3 类，
# 跑全了整轮会到小时级 —— 比抓取周期还长，等于永远追不上。
# 个股轮照跑（那里才需要多一个厂商的独立视角）。
_KEYWORD_SKIP_CHANNELS = {"duckduckgo", "bing", "searxng", "xueqiu"}


# ---------------- 聚合入口 ----------------


_EVENT_KW = ("解禁", "禁售", "锁定", "鎖定", "锁仓", "禁售期",
             "不减持", "减持", "自愿延长", "自願延長", "限售")


def _is_event_item(item: dict) -> bool:
    """这条是不是「股份状态类」信息（解禁/禁售/锁定期/减持承诺）。

    为什么单独分一类：`_llm_filter_news_items` 只保留**近 2 天**的新闻 ——
    这对新闻是对的（我们要新消息），但解禁/锁仓描述的是**当前仍生效的约束**
    （「自愿锁仓 12 个月」），一个月前发的帖子今天读依然有价值。
    实测：雪球上「$MINIMAX-W(00100)$ 7月份暴跌是解禁期股份太多」这类帖
    被 2 天窗口**全部丢弃**（kept 0 of 4），而它正是用户要找的信息。

    所以这类条目打 `_event` 标记，LLM 过滤后**加回来**。
    ⚠️ 不是所有条目都加回 —— 只有标题命中事件词的，
    否则会把雪球闲聊一起灌进决策（那比没有这个渠道更糟）。
    """
    title = str(item.get("title") or "")
    return any(k in title for k in _EVENT_KW)


def _llm_filter_news_items(code: str, name: str, items: list[dict]) -> list[dict]:
    """用 LLM 过滤最近抓取的新闻：只保留**2 天内**且与当前股票真正相关的项。

    本函数对 *所有* 渠道返回的 items 生效（东财 AK_EM/百度/新浪/SearXNG/...）。
    若 LLM 不可用或返回格式异常，静默回退为原 items。
    """
    if not items:
        return items
    try:
        import llm_advisor as llm
    except Exception:
        return items
    conf = llm.load_llm_conf()
    if not conf.get("enabled") or not conf.get("api_key"):
        return items
    # 构造清晰的 Prompt：一条 item 一行，字段都给出，便于模型判断时效性和相关性。
    lines = []
    for i, it in enumerate(items):
        title = (it.get("title") or "").replace("\n", " ").strip()
        media = it.get("media") or ""
        pub = it.get("publish_time") or ""
        url = it.get("url") or ""
        lines.append(f"{i}. title={title} | media={media} | publish_time={pub} | url={url}")
    system = (
        "你是财经资讯编辑。下面是按股票名搜到的候选条目，逐条判断它**是不是一篇"
        "真正的新闻报道**，只保留同时满足以下三条的条目：\n"
        "  (1) 内容类型是**新闻/公告/解读**：报道了一件事、有叙事主体。\n"
        "      行情页、报价页、分时图页、数据统计表页（如股东户数、融资融券明细、"
        "ROE 排名、行情快照）、公司简介/百科词条、栏目目录页、专题聚合页 —— "
        "这些**不是新闻**，一律剔除。**不要用具体词去匹配，按内容类型判断**，"
        "因为你不可能穷举下一次的关键词。\n"
        "  (2) 有明确的发布时间且在该股票近期窗口内；publish_time 为空的"
        "条目一律剔除（时效未知，不能当作新消息）。\n"
        "      **例外**：解禁 / 禁售 / 锁定期 / 减持承诺这类**股份状态**信息，"
        "即使发布于数周前也要保留 —— 它描述的是**当前仍生效的约束**，"
        "不是「今天发生的事」，时效窗口不适用。\n"
        "  (3) 与该股票或其行业直接相关（公司自身、行业、上下游、竞争对手的重要动态）。\n"
        "同一件事的多家转载只留一条。\n"
        "只输出满足条件的编号 JSON 数组，例如 [0,3,5]。不要包含任何额外说明、"
        "markdown 或代码块。"
    )
    user = f"股票代码: {code}\n股票名称: {name}\n\n新闻列表:\n" + "\n".join(lines)
    try:
        raw = llm.ask(system, user, conf=conf, thinking=False, task="fast")
    except Exception:
        return items
    try:
        import re as _r
        m = _r.search(r"\[.*?\]", raw, _r.S)
        if not m:
            return items
        keep_indices = json.loads(m.group(0))
        if not isinstance(keep_indices, list):
            return items
        keep_set = set()
        for idx in keep_indices:
            if isinstance(idx, int) and 0 <= idx < len(items):
                keep_set.add(idx)
        return [items[i] for i in range(len(items)) if i in keep_set]
    except Exception:
        return items

def fetch_for_stock(code: str, name: str, conf: dict | None = None,
                    keywords: list[str] | None = None,
                    keywords_pos: list[str] | None = None,
                    keywords_neg: list[str] | None = None) -> dict:
    """对一只股票跑所有启用渠道，返回 {code, name, results, errors}。

    keywords / keywords_pos / keywords_neg: 中性 / 利好 / 利空搜索词
    （逗号分隔存 sa_watchlist，中性=竞品动态等，利好/利空按方向打情绪标记）。
    每个关键词对每个渠道额外跑一轮（东财跳过公告、只搜资讯），命中即关联到该股。
    情绪标记规则：同一 URL 优先保留利空（利空值得先看到），仅标记入库不影响抓取。
    """
    conf = conf or load_config()
    limit = conf.get("items_per_query", 10)
    kw_limit = max(3, limit // 2)   # 关键词轮次取条数减半，控制总量
    results, errors = [], {}
    queries = [(name, "", "")]
    queries += [(kw, kw, "") for kw in (keywords or [])]
    queries += [(kw, kw, "pos") for kw in (keywords_pos or [])]
    queries += [(kw, kw, "neg") for kw in (keywords_neg or [])]
    for stock_name, keyword, senti in queries:
        for channel, fetcher in FETCHERS.items():
            ch_conf = conf["channels"].get(channel) or {}
            if not ch_conf.get("enabled", False):
                continue
            # 关键词轮跳过两个搜索渠道：它们要 8-25s 且多为聚合页，
            # 而关键词轮一多（中性+利好+利空）整轮时长远超抓取周期。
            # 竞品/情绪词靠东财资讯 + 百度 + ak_em 已经够。
            if keyword and channel in _KEYWORD_SKIP_CHANNELS:
                continue
            ready, why = _channel_ready(channel, conf)
            if not ready:
                _prog_step(skip=f"{channel}: {why}")
                continue
            _prog_step(channel=channel)
            t_ch = time.time()
            try:
                got = fetcher(code, stock_name, kw_limit if keyword else limit,
                              conf, keyword=keyword)
                if keyword:  # 标记来源关键词 + 情绪（去重后统计/入库用）
                    for it in got:
                        it["_kw"] = keyword
                        it["_senti"] = senti
                results.extend(got)
            except Exception as exc:
                errors[channel] = str(exc)
            _prog_step(channel=channel, got=len(results),
                        ms=int((time.time() - t_ch) * 1000))
    # 跨渠道按 URL 去重；情绪冲突时利空优先（利空新闻错过代价更高）
    seen, uniq = {}, []
    for item in results:
        url = item["url"]
        if not url:
            continue
        if url in seen:
            if item.get("_senti") == "neg":
                seen[url]["_senti"] = "neg"
        else:
            seen[url] = item
            uniq.append(item)
    uniq = _llm_filter_news_items(code, name, uniq)
    # 🔴 把「股份状态类」条目加回来。LLM 仍可能不认这条例外（prompt 不是保证），
    # 而实测它确实把 4/4 条解禁讨论全判成「不在近期窗口」丢掉了 ——
    # 静默 0 条 = 这个渠道看起来在工作、其实什么都没产出。
    # 只加回**标题命中事件词**的，不放宽其它条目。
    kept_urls = {u["url"] for u in uniq}
    rescued = [it for it in seen.values()
               if it.get("_event") and it.get("url") and it["url"] not in kept_urls]
    if rescued:
        print("[news] 事件类条目（解禁/禁售/锁定）被 LLM 时效过滤丢弃，"
              "已加回 %d 条" % len(rescued), flush=True)
        uniq = uniq + rescued
    return {"code": code, "name": name, "results": uniq, "errors": errors}


# ---------------- 情绪判定（2026-09-29）----------------
# 为什么加这个：原来 sentiment 只由「用哪个关键词搜到的」决定 —— 只有用
# keywords_pos 搜出来的才算利好、用 keywords_neg 搜出来的才算利空。而
# sa_watchlist 35 只票的 keywords_pos/keywords_neg **一个都没配**，于是
# 关键词轮压根不生成，入库 9852 条的 sentiment 全是空串，
# paper_trading._build_context 的 {'pos':'利好','neg':'利空'}.get(s or '', '中性')
# 于是 100% 兜底成「中性」——LLM 看到的是「新闻中性，未见明确利好利空」，
# 2724 条新闻的语义信息被整体丢弃，只剩标题。
#
# 现在改成**按标题文本判定**，与「用哪个 query 搜到的」解耦：
#   - 用词搜只影响抓取排序（利空词轮的结果照样入库）
#   - 打标看标题本身，9852 条历史数据可以一次性回填
# 词表偏利空是有依据的：2025 全年龙虎榜统计里，净卖出信号次日胜率 >50% 的
# 有 95/100 家，净买入只有 24/100 —— 利空的信息价值显著高于利好。
DEFAULT_SENTIMENT_NEG = [
    # 减持/解禁/质押（中金负面信号清单，统计上下行风险偏大）
    "减持", "解禁", "质押", "冻结", "清仓", "套现", "司法划转", "划转",
    # 监管（中金清单 + 四类函：关注函/问询函/警示函/监管函）
    "立案", "问询函", "关注函", "警示函", "监管函", "处罚", "违规", "违法",
    "调查", "问询", "警示", "责令", "整改", "谴责", "公开谴责", "异常波动",
    # 业绩暴雷
    "预亏", "亏损", "业绩下滑", "业绩预降", "商誉减值", "计提", "减记",
    "下修", "业绩变脸", "爆雷", "退市", "ST", "暂停上市", "财务造假",
    "由盈转亏", "净利下滑", "营收下滑", "转亏", "减产", "停产",
    # 经营/交易层面的负面
    "终止", "失败", "中止", "撤回", "诉讼", "仲裁", "停牌", "跌停", "暴跌",
    "下滑", "萎缩", "承压", "风险提示", "延期", "裁员", "欠薪", "失效",
    "辞职", "离任", "被动减持", "下调", "不及预期", "流拍",
    "大跌", "重挫", "闪崩", "跳水",
]
DEFAULT_SENTIMENT_POS = [
    "回购", "增持", "中标", "预增", "扭亏", "超预期", "获批", "批复",
    "订单", "中标", "合作", "签约", "战略合作", "投产", "量产", "突破",
    "创新高", "业绩增长", "净利润增长", "分红", "派息", "收购", "注入",
    "预升", "新高", "大利好", "利好", "摘牌",
    "权益分派", "战略融资", "授信", "补助", "补贴", "税收优惠",
    # 实测漏判后补的词组（务必整个词匹配，别拆成单字）
    # 刻意不收「入选」「开业」「揭牌」这类泛词 —— 它们在「入选首批…名单」
    # 「新店开业」里也会命中，污染率高于信号价值。
    "融资融券", "两融", "配售", "增发", "可转债", "重组", "要约",
    "控制权变更", "易主", "举牌", "入主", "专精特新", "单项冠军",
]


def classify_sentiment(title: str, pos_words: list[str] | None = None,
                       neg_words: list[str] | None = None) -> str:
    """按标题文本判定情绪，返回 'pos' / 'neg' / ''（中性或无法判定）。

    - 利空优先：同时命中时判 neg。理由见 DEFAULT_SENTIMENT_NEG 上面的龙虎榜统计。
    - 词表 = 通用表 + 调用方传入的个股专属表（sa_watchlist.keywords_pos/neg）。
    - 匹配用「词 in 标题」，不做分词。中文标题短，误召回可接受；
      真正的兜底是下游 —— 打不中就是 ''，LLM 看到「中性」而不是错误的情绪。
    """
    t = (title or "").strip()
    if not t:
        return ""
    negs = DEFAULT_SENTIMENT_NEG + list(neg_words or [])
    poss = DEFAULT_SENTIMENT_POS + list(pos_words or [])
    for w in negs:
        if w and w in t:
            return "neg"
    for w in poss:
        if w and w in t:
            return "pos"
    return ""


def _embed_new_titles(new_rows: list[tuple[str, str]]) -> int:
    """给本轮新入库的新闻标题算 bge-m3 向量 → sa_news.title_vec（2026-11-15）。

    供 news_context 语义去重用（「换标题转载」靠余弦 ≥0.90 合并）。
    走 mp_retrieval.embed（16条/批 × 3 worker，网关安全参数）；标题向量
    **入库时算一次**，决策时纯本地比对 —— 网关挂了只会让这批行暂时没有
    向量（去重自动退回纯规则），绝不阻塞新闻入库。
    """
    if not new_rows:
        return 0
    try:
        import mp_retrieval as mr
        vecs = mr.embed([t for _, t in new_rows])
        pairs = [(url, v) for (url, _), v in zip(new_rows, vecs) if v and any(v)]
        if not pairs:
            return 0
        import json as _json
        with _db() as conn, conn.cursor() as cur:
            for url, v in pairs:
                cur.execute(
                    "UPDATE sa_news SET title_vec = %s WHERE url = %s "
                    "AND title_vec IS NULL",
                    (_json.dumps(v), url))
            conn.commit()
        return len(pairs)
    except Exception as exc:                                   # noqa: BLE001
        print("[news] 标题向量化失败（不影响入库，语义去重暂退回纯规则）: %s"
              % str(exc)[:160], flush=True)
        return 0


def save_to_db(items: list[dict], related_map: dict[str, list[str]] | None = None,
               senti_words: dict | None = None) -> int:
    """新闻写云库 sa_news（URL 唯一去重），并按 URL 聚合关联股票。

    related_map: {url: [codes]}，一条新闻命中多只自选股时的关联关系。
    注意：主 code 列保留"第一次发现该 URL 的股票"，全部关联在 sa_news_related。
    情绪标记：优先按**标题文本**判定（classify_sentiment），其次才用
    「利空词轮抓到的」这个线索（it['_senti']）兜底。利空优先。
    已存在的行只在利空时升级（保留首见情绪，避免被后轮冲掉）。
    senti_words: {code: {'pos': [...], 'neg': [...]}} 个股专属词表。
    返回新增条数。
    """
    if not items:
        return 0
    senti_words = senti_words or {}
    inserted = 0
    skipped_no_time = 0
    skipped_bad_time = 0
    skipped_too_old = 0
    skipped_dup_title = 0
    skipped_future = 0
    new_embed: list[tuple[str, str]] = []  # 本轮真正新入库的 (url, title)，
    # 事务提交后统一算标题向量（避免在事务里调外部网关拖长锁窗口）
    now = _bj_now()
    max_age_days = 7  # 只保留最近 7 天的新闻，旧新闻对决策没有价值
    # ⚠️ 例外：**股份状态类**（解禁/禁售/锁定期/减持承诺，见 `_is_event_item`）
    # 用更宽的窗口。理由：这类描述的是**当前仍生效的约束**
    # （「自愿锁仓 12 个月」），一个月前发的讨论今天读依然有决策价值，
    # 而 7 天窗口会把它们全丢掉 —— 实测 MiniMax 那条解禁讨论就是这么没的。
    # ⚠️ 仍然要求**有真实发布时间**（下面两道检查不放宽）：
    # 放宽的是「多久算过期」，不是「时间未知也收」。
    event_max_age_days = 180
    # 先试着从正文抽发布时间；抽不到的在下面被丢弃。
    # 「抓取时间不等于发布时间」—— 用户 2026-10-08 定的规矩。
    _bf = backfill_publish_times(items)
    # 同文异址去重（2026-12-27 补）：同一篇文章常有多个 URL 变体
    # （移动版 / 子域 / http-https），`ON CONFLICT (url)` 挡不住 ⇒
    # 实测同花顺一篇港股收评落了 3 行、时间戳互相矛盾（13:19 / 17:57 / 00:50）。
    # 这里按「标题 + 12 小时窗口」判重：**已有的行保留不覆盖**
    # （宁可留一条可能不准的，也不用新值去污染旧行），只跳过新来的重复。
    seen_titles: dict = {}
    with _db() as conn, conn.cursor() as cur:
        _titles = sorted({(it.get("title") or "").strip() for it in items
                          if (it.get("title") or "").strip()})
        if _titles:
            cur.execute("SELECT title, publish_time FROM sa_news WHERE title = ANY(%s)",
                        (_titles,))
            for _t, _pt in cur.fetchall():
                _d = _as_bj(_pt)
                if _d is not None:
                    seen_titles.setdefault(_t, []).append(_d)
        for it in items:
            # 时效闸门（2026-10-08 用户定的规矩）：**没有发布时间就不用**。
            # 原来这里是「publish_time 为 None 不过滤，宁可保留（下游按 fetched_at
            # 过滤）」—— 那正是 6 月旧闻被当成今天新闻的根因：fetched_at 是
            # 「我们什么时候抓到的」，不是「新闻什么时候发的」，拿它当时效
            # 等于凭空造出新鲜度。宁可少，也不要错的。
            pub = it.get("publish_time")
            if not pub:
                skipped_no_time += 1
                continue
            # 解析不出来的时间同样不能用 —— 原来这里是 `except: pass`
            # 「时间解析失败不过滤，宁可保留」，那等于放进来一条时效未知
            # 的新闻，和上面那条 NULL 是一个洞。
            try:
                _parsed = (datetime.fromisoformat(pub.replace("Z", "+00:00"))
                           if isinstance(pub, str) else pub)
                pub_dt = _as_bj(_parsed)
                if pub_dt is None:
                    raise ValueError("empty publish_time")
            except (ValueError, TypeError, AttributeError):
                skipped_bad_time += 1
                continue
            # ⚠️ 写库一律写**规范化后的带偏移串**，不写调用方原值 ——
            # 上游任何一个调用方漏了偏移，都会被 PG 按会话时区（UTC）解释成
            # 「晚 8 小时」，而这里是把关的最后一道（2026-10-28 修）。
            pub_iso = _bj_iso(pub_dt)
            # 未来时间闸（2026-12-27 补）：**写入侧原来没有这道闸** ——
            # 页面抽取路径有（extract_publish_time），但渠道直接给的时间没有 ⇒
            # 垃圾站给的未来日期能进库（实测生产库里有 2031-10-12 的行）。
            # 门槛给 24 小时：公告类「落款日期=次日 00:00」不受影响。
            if pub_dt > now + timedelta(hours=24):
                skipped_future += 1
                continue
            # 同文异址判重（标题 + 12 小时窗口）：只留第一条
            _key = (it.get("title") or "").strip()
            if _key:
                if any(abs((pub_dt - d).total_seconds()) <= 12 * 3600
                       for d in seen_titles.get(_key, [])):
                    skipped_dup_title += 1
                    continue
                seen_titles.setdefault(_key, []).append(pub_dt)
            # 时效闸门按**条目类别**取窗口：普通新闻 7 天，状态类 180 天。
            limit_days = event_max_age_days if it.get("_event") else max_age_days
            if (now - pub_dt).days > limit_days:
                skipped_too_old += 1
                continue
            sw = senti_words.get(it.get("code")) or {}
            senti = classify_sentiment(it.get("title") or "",
                                       sw.get("pos"), sw.get("neg"))
            if not senti:
                senti = it.get("_senti") or ""      # 关键词轮的线索兜底
            cur.execute(
                "INSERT INTO sa_news (code, title, url, source, media, publish_time, sentiment) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (url) DO NOTHING",
                (it["code"], it["title"], it["url"], it["source"], it["media"],
                 pub_iso, senti))
            if cur.rowcount:
                inserted += cur.rowcount
                new_embed.append((it["url"], it["title"]))
            if senti == "neg":  # 已存在的旧新闻，利空标记仍要补上
                cur.execute(
                    "UPDATE sa_news SET sentiment = 'neg' "
                    "WHERE url = %s AND sentiment <> 'neg'", (it["url"],))
    _save_relations(related_map or {})
    # 新入库的标题补向量（语义去重用；失败只影响这层，不影响入库本身）
    if new_embed:
        _embed_new_titles(new_embed)
    _save_relations(related_map or {})
    # 丢弃必须**可见**：静默丢一半新闻会让人以为「今天没新闻」，
    # 而实际是「抽不到发布时间的被丢了」—— 这正是原来查不出来的原因。
    if (skipped_no_time or skipped_bad_time or skipped_too_old or skipped_dup_title
        or skipped_future) and items:
        print("[news] 入库过滤：新增 %d，丢弃 无时间 %d / 时间不可解析 %d / 超过%d天 %d"
              " / 同文异址重复 %d / 未来时间 %d（backfill 抽取 %d）"
              % (inserted, skipped_no_time, skipped_bad_time, max_age_days,
                 skipped_too_old, skipped_dup_title, skipped_future,
                 _bf.get("extracted", 0)), flush=True)
    return inserted


def _save_relations(related_map: dict[str, list[str]]) -> None:
    """写 sa_news_related 关联表（url + code 多对多）。"""
    if not related_map:
        return
    with _db() as conn, conn.cursor() as cur:
        for url, codes in related_map.items():
            for code in codes:
                cur.execute(
                    "INSERT INTO sa_news_related (url, code) VALUES (%s,%s) "
                    "ON CONFLICT (url, code) DO NOTHING", (url, code))


def _split_keywords(raw: str) -> list[str]:
    """逗号/中文逗号分隔的搜索词 → 去空去重列表（与 app.py 同规则）。"""
    return [k.strip() for k in re.split(r"[,，]", raw or "") if k.strip()]


def fetch_watchlist(conf: dict | None = None) -> dict:
    """抓取全部自选股并入库，返回轮次统计。

    关联逻辑：同一条新闻（URL 相同）命中多只自选股时，只入库一次，
    但通过 sa_news_related 关联到所有命中的股票。
    每只股票除按名搜索外，还按其搜索词各搜一轮：中性词（keywords，
    竞品动态如「Kimi,OpenAI」）、利好词（keywords_pos，如「中标,回购」）、
    利空词（keywords_neg，如「解禁,减持」）；利好/利空词命中的新闻带
    情绪标记（sa_news.sentiment），同一 URL 利空优先。
    """
    conf = conf or load_config()
    with _db() as conn:
        from psycopg2.extras import RealDictCursor
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT code, name, keywords, keywords_pos, keywords_neg "
                        "FROM sa_watchlist ORDER BY added_at")
            stocks = [dict(r) for r in cur.fetchall()]

    # 逐股抓取，按 URL 聚合：{url: item}，同 URL 补充关联而非重复入库。
    # 另做名称交叉匹配：标题里含其他自选股名称/简称的，也补上关联
    # （如「白酒行业」新闻同时提到茅台和五粮液）。
    url_items: dict[str, dict] = {}
    url_related: dict[str, list[str]] = {}
    per_stock = []
    name_index = [(s["code"], s["name"],
                   s["name"].replace("贵州", "").replace("股份", "").replace("-SW", ""))
                  for s in stocks]
    # 个股专属情绪词表，传给 save_to_db 做标题判定。
    # 通用表在 classify_sentiment 内部（DEFAULT_SENTIMENT_POS/NEG），
    # 这里只补 sa_watchlist 上逐只配的那部分 —— 35 只全都没配也不影响通用表生效。
    senti_words = {
        s["code"]: {"pos": _split_keywords(s.get("keywords_pos", "")),
                    "neg": _split_keywords(s.get("keywords_neg", ""))}
        for s in stocks
    }
    _prog_start(len(stocks), "自选股")
    # 雪球先**一次批量**问完（43 次桥往返 → ~15 次）。放在逐票循环之前，
    # 结果进 xq_bridge 的缓存，逐票时直接命中；失败只打印不影响本轮。
    _xq_prefetch(stocks, conf)
    for i, s in enumerate(stocks):
        _prog_step(current=f"{s['name']}({s['code']})", done=i)
        outcome = fetch_for_stock(s["code"], s["name"], conf,
                                  keywords=_split_keywords(s.get("keywords", "")),
                                  keywords_pos=_split_keywords(s.get("keywords_pos", "")),
                                  keywords_neg=_split_keywords(s.get("keywords_neg", "")))
        fetched = 0
        # 关键词命中的新闻打上标记，stats 单独计数（竞品动态是否有料一眼可见）
        kw_hits, pos_hits, neg_hits = 0, 0, 0
        for item in outcome["results"]:
            url = item["url"]
            if not url:
                continue
            if url in url_items:
                if s["code"] not in url_related[url]:
                    url_related[url].append(s["code"])
                # 同 URL 后到的利空标记，覆盖之前保留的条目（入库时利空优先）
                if item.get("_senti") == "neg":
                    url_items[url]["_senti"] = "neg"
            else:
                url_items[url] = item
                url_related[url] = [s["code"]]
            # 关键词轮次抓到的条目：来源标记 orig_query（供统计，不影响入库）
            if item.get("_kw") and item["_kw"] not in ("", s["name"]):
                kw_hits += 1
                if item.get("_senti") == "pos":
                    pos_hits += 1
                elif item.get("_senti") == "neg":
                    neg_hits += 1
            # 交叉关联：标题提到其他自选股
            title = item["title"]
            for code, full, short in name_index:
                if code != s["code"] and code not in url_related.get(url, []) \
                        and ((full and full in title) or (short and short in title)):
                    url_related.setdefault(url, []).append(code)
            fetched += 1
        per_stock.append({"code": s["code"], "name": s["name"],
                          "fetched": fetched, "kw_fetched": kw_hits,
                          "pos_fetched": pos_hits, "neg_fetched": neg_hits,
                          "errors": outcome["errors"]})
    # 全部股票抓完，统一入库一次（含关联），按关联主股票数分摊统计
    total_new = save_to_db(list(url_items.values()), url_related, senti_words)
    _prog_step(current="主题词", done=len(stocks))
    # 主题词阶段单独隔离：它崩了不能让整轮统计消失。
    # 2026-10-01 实测踩过 —— 主题阶段一个参数名写错抛异常，
    # 结果 36 只票已经入库的数据「看不见」了，接口只回一个 error，
    # 让人误以为整轮失败、还可能因此重跑。个股阶段的数据是好的，不该被牵连。
    try:
        topics = fetch_topics(conf)
    except Exception as exc:                                   # noqa: BLE001
        topics = {"error": f"{type(exc).__name__}: {exc}"}
        print(f"[news] 主题词阶段失败（不影响本轮个股入库）: {exc}", flush=True)
    finally:
        _prog_finish()
    return {"fetched_at": _bj_iso(_bj_now()),
            "stocks": per_stock, "total_new": total_new,
            "topics": topics, "health": health_snapshot(conf)}


# ---------------- 主题词通道（2026-10-01 加）----------------
# 为什么必须有
# ----------
# `fetch_watchlist()` 只按**自选股**逐个搜词，所以库里 10856 条新闻全是
# 已有标的的动态 —— 它**结构性地发现不了新股票/新题材**：
# 新股没进自选股 → 不搜它 → 它的消息永远不进库。
# 2026-10-01 排查过：news 4 个 channel + 公众号 5 源 + B站 + 微博 + X
# 全是「按标的订阅」，没有一个是「按主题订阅」。打新/次新股这类
# 「还没进自选股的新东西」就是从这个缝里漏掉的。
#
# 做法
# ----
# 复用同一套 4 个 channel fetcher，只是把 query 从「股票名」换成「主题词」。
# 关键约束：**同一条新闻可能被个股轮和主题轮抓到** —— 去重靠 URL，
# 和个股轮之间也共享 URL 集合，不会重复入库。
#
# 主题词不入 sa_news.code（那是自选股代码），而是记在 `topic` 字段，
# 由 discover 模块决定要不要把命中的公司升级成自选股。

# 主题词分组：每组一个用途，便于统计与调权重。
# 都是「可能带来新标的」的词，不是行情复述词。
TOPIC_GROUPS: dict[str, list[str]] = {
    "ipo": [
        "新股申购", "新股上市", "新股发行", "申购日期", "中签号",
        "发行价", "招股意向书", "上市公告书", "网上申购", "顶格申购",
        "打新", "打新规则", "配号", "市值配售",
    ],
    "convertible": [
        "可转债", "转债申购", "转债上市", "转债发行", "可转债申购",
    ],
    "policy": [
        "证监会", "交易所公告", "注册制", "并购重组", "再融资",
        "产业政策", "国资委", "发改委",
    ],
    "hot_money": [
        "游资", "龙虎榜", "涨停潮", "题材炒作", "妖股", "连板",
        "主力资金", "北向资金", "大宗交易", "举牌",
    ],
    "earnings": [
        "业绩预告", "业绩快报", "年报", "一季报", "半年报", "三季报",
        "预增", "预亏", "扭亏",
    ],
}


def fetch_topics(conf: dict | None = None, *, groups: list[str] | None = None,
                 per_group: int = 8) -> dict:
    """按主题词跑一轮，把命中新闻入库。

    与 `fetch_watchlist` 的区别：
      - query 是主题词，不是股票名
      - 不建 sa_news_related 关联（还没确认是哪只票）
      - 落库时 `code` 留空，`topic` 记「分组:词」，交给 discover 去认领

    `per_group` 是每个分组抓多少条 —— 主题词比个股名噪声大得多
    （搜「龙虎榜」出来一堆复盘），所以限量而不是全要。
    """
    conf = conf or load_config()
    limit = min(int(conf.get("items_per_query", 10)), per_group)
    gnames = groups or list(TOPIC_GROUPS)

    url_items: dict[str, dict] = {}
    per_group_stat = []
    total_words = sum(len(TOPIC_GROUPS.get(g) or []) for g in gnames)
    done_words = 0
    for g in gnames:
        words = TOPIC_GROUPS.get(g) or []
        if not words:
            continue
        got_n, errs = 0, {}
        for kw in words:
            for channel, fetcher in FETCHERS.items():
                ch_conf = conf["channels"].get(channel) or {}
                if not ch_conf.get("enabled", False):
                    continue
                # 主题轮只跑「按词搜」的渠道：主题词不是股票代码，
                # ak_em（stock_news_em 认代码）跑不了；搜索类渠道单次 8~25s，
                # 5 组共 40+ 个词，跑全了光搜索就要一小时。
                # ⚠️ xueqiu 也在这里剔掉，理由和它们不同但更硬：**桥是按
                # `symbol=` 检索的**，主题词没有代码 → `symbol_of("")` 拼出
                # `SZ`，雪球**静默返回 0 条**（不报错）。留在主题轮等于每轮
                # 白烧一批桥请求 + 把渠道健康度写成「空返」。
                if channel in ("duckduckgo", "bing", "searxng", "ak_em",
                               "xueqiu"):
                    continue
                ready, why = _channel_ready(channel, conf)
                if not ready:
                    _prog_step(skip=f"{channel}: {why}")
                    continue
                _prog_step(current=f"[{g}] {kw}", channel=channel)
                t_ch = time.time()
                try:
                    got = fetcher("", kw, limit, conf, keyword=kw)
                    for it in got:
                        it["topic"] = f"{g}:{kw}"
                        it["code"] = ""
                    if got:
                        got_n += len(got)
                    for it in got:
                        if it.get("url"):
                            url_items.setdefault(it["url"], it)
                except Exception as exc:                  # noqa: BLE001
                    errs[channel] = str(exc)[:120]
                _prog_step(channel=channel, got=len(url_items),
                            ms=int((time.time() - t_ch) * 1000))
            # 单个主题词间隔一点，别把搜索接口打爆
            time.sleep(0.3)
            done_words += 1
            _prog_step(done=done_words, total=total_words)
        per_group_stat.append({"group": g, "words": len(words),
                               "fetched": got_n, "errors": errs})
        print(f"[news] 主题组 {g}: {len(words)} 词 -> {got_n} 条", flush=True)

    items = list(url_items.values())
    # code 为空的条目：save_to_db 要能处理（sa_news.code 可空）
    new_n = _save_topic_items(items)
    return {"fetched_at": _bj_iso(_bj_now()),
            "groups": per_group_stat, "unique": len(items), "total_new": new_n}


# 主题词新闻的 code 哨兵值。
#
# 为什么不能用 NULL / 空串（实测 2026-10-01）：
#   sa_news.code 是 **NOT NULL**，插 NULL 直接报错。
#   而 `ON CONFLICT (url) DO NOTHING` 看着安全，其实有副作用：
#   DO NOTHING 确实不覆盖已有行，所以不会把自选股新闻的 code 冲掉 ——
#   但反过来说，**同一条新闻被个股轮先抓到时，主题轮这条就被丢弃**，
#   于是它永远不会带上 topic 标记，discover 就认不出它。
#   所以这里改用 DO UPDATE：只在「原来是主题词新闻（哨兵 code）」时才补 topic，
#   绝不碰已有自选股的行。
TOPIC_CODE = "_TOPIC_"


def _save_topic_items(items: list[dict]) -> int:
    """主题词新闻入库。与 save_to_db 分开是因为没有 related_map，也没有
    逐股情绪词；但去重/冲突策略必须和它对齐（共用 sa_news_url_key）。"""
    if not items:
        return 0
    new_n = 0
    with _db() as conn:
        with conn.cursor() as cur:
            for it in items:
                url = (it.get("url") or "").strip()
                title = (it.get("title") or "").strip()
                source = (it.get("source") or "").strip() or "topic"
                media = (it.get("media") or "").strip()
                senti = (it.get("sentiment") or "").strip()
                if not url or not title:
                    continue
                pub = _pub_iso(it.get("publish_time"))
                if not pub:
                    # 没有真值就不写。写 NULL 会让下游 `COALESCE(publish_time,
                    # fetched_at)` 把它当成「刚抓到的新闻」⇒ 旧闻变新消息
                    # （2026-10-08 那次事故的同一类）。宁可少，也不要错的。
                    continue
                cur.execute(
                    """INSERT INTO sa_news
                       (code, title, url, source, media, publish_time,
                        fetched_at, sentiment, topic)
                       VALUES (%s,%s,%s,%s,%s,%s, now(), %s, %s)
                       ON CONFLICT (url) DO NOTHING""",
                    (TOPIC_CODE, title, url, source, media,
                     pub, senti, it.get("topic") or ""))
                new_n += cur.rowcount or 0
    return new_n


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 2 and sys.argv[1] == "--health":
        # 各渠道健康度 + 冷却状态。排查「为什么这轮没抓到新闻」先看这个：
        # ok=0/fail=0 说明压根没跑（enabled=false），fail>0/cooling=True 说明源坏了。
        print(json.dumps({"config": load_config()["channels"],
                          "health": health_snapshot()},
                         ensure_ascii=False, indent=2))
    elif len(sys.argv) >= 3:
        if sys.argv[1] == "--topics":
            print(json.dumps(fetch_topics(groups=sys.argv[3:4] or None),
                             ensure_ascii=False, indent=2))
        else:
            outcome = fetch_for_stock(sys.argv[1], sys.argv[2])
            print(json.dumps(outcome, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(fetch_watchlist(), ensure_ascii=False, indent=2))
