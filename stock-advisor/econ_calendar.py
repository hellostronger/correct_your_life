"""财经日历：固定规则宏观/交割事件自动生成 + 手动事件 + 盘前微信提醒。

为什么用规则生成而不是接口：东财/金十的经济日历接口未验证且随时可能变，
而这类事件里最影响盘面的几个本身就是日历规则，可以纯本地算——

| 事件 | 规则 | 影响 |
|---|---|---|
| 美国非农就业 | 每月第一个周五（北京 20:30 夏/21:30 冬） | 当晚美股剧烈波动，隔天 A/港情绪 |
| 四巫日 Quad Witching | 季月（3/6/9/12）第三个周五 | 美股期货期权到期 + 富时罗素/标普季调生效，被动资金调仓砸盘/拉尾盘高发 |
| 股指期货交割日 | 每月第三个周五（非季月单列） | A股期现收敛，尾盘易波动 |
| ETF期权到期 | 每月第四个周三 | 标的（50/300/500ETF 等）临近行权价磁吸/甩离 |
| LPR 报价 | 每月 20 日（遇周末顺延下一工作日）9:15 | 利率敏感板块（银行/地产）异动 |

FOMC 议息：源站不提供、也无法用规则推算，**内置 2026/2027 全年日程**（FOMC_MEETINGS，
日期记美东会议第二天、北京时间次日凌晨公布；2027-10-27 那场只讨论框架、不出利率决议）。
其它不固定的事件走 sa_calendar_events 手动/脚本添加（UI 上有入口），同样参与每日提醒。

国内外重大数据的公布时间**不用手动**：从百度经济日历自动同步（见「宏观数据白名单」一节，
2026-10-17 加 CPI，2026-12-14 扩成白名单）。**不能只按重要性星级筛**——百度一天 100~130 行，
2 星里约 8 成是噪音（上期所仓单、SPDR 黄金持仓、API/EIA 库存、国债竞拍…），所以按系列名白名单收：
中国（GDP/PMI/CPI/PPI/M2/社融/新增贷款/社零/工业增加值/固投/失业率/进出口/工业利润/外储）、
美国（CPI/PCE/零售/非农/失业率/ISM/ADP/耐用品/PPI/GDP）、欧元区 CPI、日本 CPI，约 30 类；
同一 (code, 期次) 的分项合并成 1 条。缓存到 data/econ_sync.json，只读展示、**不进数据库**。

提醒策略（_calendar_loop，交易日早 8:47 盘前）：
- 今天/明天发生的事件合并一条推微信
- level=high（非农/四巫）额外提前 3 天预告一次
- 提醒键记在 data/calendar_state.json，同键只推一次
"""

import json
import re
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import holiday_calendar

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "data" / "calendar_state.json"

EVENT_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS sa_calendar_events (
    id          BIGSERIAL PRIMARY KEY,
    event_date  DATE NOT NULL,
    time_hint   VARCHAR(16) NOT NULL DEFAULT '',
    title       VARCHAR(128) NOT NULL,
    note        VARCHAR(255) NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sa_calendar_date ON sa_calendar_events (event_date);
"""


def ensure_tables(conn):
    with conn.cursor() as cur:
        for stmt in [s.strip() for s in EVENT_TABLE_DDL.split(";") if s.strip()]:
            cur.execute(stmt)
        for stmt in [s.strip() for s in IMPACTS_DDL.split(";") if s.strip()]:
            cur.execute(stmt)


# ---------------- 日期规则工具 ----------------

def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """当月第 n 个星期 weekday（0=周一 … 4=周五 5=周六 6=周日）。"""
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7, weeks=n - 1)
    return d


def _next_weekday(d: date) -> date:
    """顺延到下一个**工作日**（含调休上班的周六/周日）。

    原来只判 `weekday() >= 5`：像 LPR「每月 20 日遇周末顺延」这类规则，
    遇到调休上班的周末会顺延错一天 —— 2026-10-10(周六) 就是国庆的调休上班日。
    日历不可用时退回「周一~周五」，不改变原行为。
    """
    for _ in range(30):                      # 最多顺延一个月，防御性上限
        if holiday_calendar.is_work(d):
            return d
        d += timedelta(days=1)
    return d


def _us_midterm(year: int) -> date:
    """美国中期选举日：**偶数年 11 月第一个周一之后的周二**（联邦法律固定规则）。

    2026 年 = 11 月 3 日（435 个众院席位 + 35 个参院席位全部改选，
    结果决定第 120 届国会格局，2027-01 履职）。不是「11 月第一个周二」——
    那在 2016 年就出过错（11/1 撞万圣节投票日，实际推迟到 11/8）。
    """
    if year % 2:
        return None
    return _nth_weekday(year, 11, 0, 1) + timedelta(days=1)


# ---------------- 两会开幕日：从《政府工作报告》正文抽取 ----------------

_LH_STATE = BASE_DIR / "data" / "lianghui.json"
_LH_SYSTEM = (
    "你从中国政府网的《政府工作报告》全文里抽取全国人民代表大会会议的开幕日期。"
    "报告开头一句形如「政府工作报告 —— 2026年3月5日在第十四届全国人民代表大会"
    "第四次会议上」。只认这句话里的日期，**不要**用报告里的其它日期"
    "（如公布 GDP 增速的日期、提及上年会议日期）。"
)
_LH_SCHEMA = '{"opening": "2026-03-05", "session": "第十四届全国人民代表大会第四次会议", "quote": "原文里那句"}'


def lianghui_opening(year: int, *, llm_conf: dict | None = None,
                     force: bool = False) -> dict:
    """全国两会开幕日。优先从《政府工作报告》正文 LLM 抽取，取不到用惯例估算。

    为什么这么绕：全国人大会议的**闭幕日不固定**（会期 10~15 天，按议程走），
    而开幕日虽惯例是 3 月 5 日但偶尔顺延（2020 年因疫情延到 5 月 22 日）。
    《政府工作报告》第一句是国家公布的权威记载，抽它比拍脑袋准。

    返回 {date, level: 'exact'|'estimated', source_url, quote}。level 一定带上，
    页面上要能看出「这天是抽出来的」还是「按惯例估的」。
    """
    try:
        cached = json.loads(_LH_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = {}
    if not force and str(year) in cached:
        return cached[str(year)]

    out = {"date": None, "level": "estimated", "source_url": "", "quote": "",
           "note": ""}
    try:
        import notice_parser as np
        import requests
        r = requests.get("https://sousuo.www.gov.cn/search-gov/data",
                         params={"t": "zhengcelibrary", "q": f"{year}年政府工作报告",
                                 "p": 1, "n": 10, "sort": "score", "sortType": 1,
                                 "searchfield": "title"},
                         headers={"User-Agent": np.DEFAULT_UA}, timeout=20)
        items = []
        for g in ((r.json().get("searchVO") or {}).get("catMap") or {}).values():
            if isinstance(g, dict):
                items.extend(g.get("listVO") or [])
        import re
        url = ""
        for it in items:
            title = re.sub(r"<[^>]+>", "", it.get("title") or "")
            if str(year) in title and "政府工作报告" in title and it.get("url"):
                url = it["url"]
                break
        if url:
            res = np.parse_notice(
                url, system_prompt=_LH_SYSTEM, schema_hint=_LH_SCHEMA,
                llm_conf=llm_conf,
                must_contain=["全国人民代表大会", str(year)])
            d = res.data if isinstance(res.data, dict) else {}
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", str(d.get("opening") or ""))
            if m:
                out = {"date": m.group(0), "level": "exact",
                       "source_url": url, "quote": str(d.get("quote") or "")[:200],
                       "note": str(d.get("session") or "")}
            else:
                out["note"] = "抽到页面但没解析出日期"
    except Exception as exc:
        out["note"] = f"抽取失败（{type(exc).__name__}: {str(exc)[:120]}）"

    if not out["date"]:                      # 惯例估算：3 月 5 日，遇非工作日顺延
        est = _next_weekday(date(year, 3, 5))
        suffix = "顺延至最近工作日" if est != date(year, 3, 5) else ""
        out["date"] = est.isoformat()
        out["level"] = "estimated"
        out["note"] = ((out["note"] + "；") if out["note"] else "") + \
            f"按惯例估算（3月5日{suffix}）"
    _LH_STATE.parent.mkdir(exist_ok=True)
    _LH_STATE.write_text(json.dumps({**cached, str(year): out}, ensure_ascii=False),
                         encoding="utf-8")
    return out


# ---------------- 自动生成事件 ----------------

AUTO_EVENT_TYPES = {
    "nfp":   {"title": "美国非农就业数据", "market": "us", "level": "high"},
    "quad":  {"title": "四巫日：美股期货期权到期 + 富时罗素/标普季调生效", "market": "us", "level": "high"},
    "future": {"title": "股指期货交割日（A股期现收敛，尾盘易波动）", "market": "cn", "level": "mid"},
    "option": {"title": "ETF期权到期日（第四个周五，行权价磁吸效应）", "market": "cn", "level": "low"},
    "lpr":   {"title": "LPR贷款市场报价利率公布", "market": "cn", "level": "mid"},
    # 政治事件（2026-10-01 加）。这两类的影响不在于数据本身，而在于政策/关税/
    # 财政路径的重新定价窗口，所以都按 high 级提前 3 天预告。
    "midterm": {"title": "美国中期选举日（众院435席+参院35席全改选）", "market": "us", "level": "high"},
    "lianghui": {"title": "全国两会开幕（政府工作报告/预算/赤字率等政策定调）", "market": "cn", "level": "high"},
}


# FOMC 议息会议（2026-12-14 补：用户要「国外重大事情也要记录」）。
# 日期取自美联储公开日历；记的是**美东会议第二天**（决议与发布会当天），
# 对应北京时间次日凌晨，所以时间栏写清楚，别让用户按日期直接等 21:30。
# 2027-10-26/27 是货币政策战略会议，不公布利率决议 —— 单独标注，不当作降息节点。
FOMC_MEETINGS = {
    2026: ["2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
           "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09"],
    2027: ["2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
           "2027-07-28", "2027-09-15", "2027-10-27", "2027-11-17"],
}
_FOMC_STRATEGY = {"2027-10-27"}      # 只讨论框架、不出利率决议的那场

def generate_events(from_date: date | None = None, months: int = 3) -> list[dict]:
    """生成 from_date 起 months 个月内的规则事件（按日期升序）。"""
    today = from_date or date.today()
    y, m = today.year, today.month
    events: list[dict] = []

    def add(d: date, code: str, time_hint: str, note: str = ""):
        meta = AUTO_EVENT_TYPES[code]
        events.append({"date": d.isoformat(), "code": code,
                       "title": meta["title"], "time": time_hint,
                       "market": meta["market"], "level": meta["level"],
                       "note": note, "source": "auto"})

    for _ in range(months + 1):
        # 非农：第一个周五（数据北京时间周六凌晨发布，周五晚行情先抢跑）
        nfp = _nth_weekday(y, m, 4, 1)
        add(nfp, "nfp", "北京周六凌晨公布",
            "当晚美股剧烈波动，关注对下周一 A/港情绪传导")
        # 交割：每月第三个周五；季月升级为四巫日
        third_fri = _nth_weekday(y, m, 4, 3)
        if m in (3, 6, 9, 12):
            add(third_fri, "quad", "全天（美收盘为调仓生效点）",
                "被动基金集中换仓，尾盘波动放大；A股同期指期货交割")
        else:
            add(third_fri, "future", "尾盘")
        # ETF期权：第四个周五（2024-12 起由周三改到周五）
        add(_nth_weekday(y, m, 4, 4), "option", "收盘")
        # LPR：20 日遇周末顺延，9:15
        lpr = _next_weekday(date(y, m, 20))
        add(lpr, "lpr", "09:15", "1 年期/5 年期品种价，银行地产敏感")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    out = [e for e in events if e["date"] >= today.isoformat()]
    out.sort(key=lambda e: (e["date"], e["code"]))
    return out


def yearly_events(year: int, *, llm_conf: dict | None = None) -> list[dict]:
    """年度政治事件：中期选举（规则）+ 全国两会开幕（抽取，附 level 标注）。

    与月度规则事件分开，因为它们的生成方式不同：中期选举是纯规则（法律固定），
    两会是「抽取优先、惯例兜底」，后者的日期可信度要如实标出来。
    """
    events: list[dict] = []
    mid = _us_midterm(year)
    if mid:
        events.append({"date": mid.isoformat(), "code": "midterm",
                       "title": AUTO_EVENT_TYPES["midterm"]["title"],
                       "time": "北京当日 13:00 起陆续开票（美东 11 月第一个周二）",
                       "market": "us", "level": "high", "source": "auto",
                       "note": "结果决定第 120 届国会两院归属；选后美股/黄金/美债"
                               "波动放大，次日 A 股/港股情绪受传导"})
    lh = lianghui_opening(year, llm_conf=llm_conf)
    if lh.get("date"):
        note = lh.get("note") or ""
        if lh.get("level") != "exact":
            note = "⚠️ 开幕日为惯例估算（" + note + "），闭幕日不固定"
        events.append({"date": lh["date"], "code": "lianghui",
                       "title": AUTO_EVENT_TYPES["lianghui"]["title"],
                       "time": "09:00 开幕，闭幕日不固定（会期约 10-15 天）",
                       "market": "cn", "level": "high", "source": "auto",
                       "note": note,
                       "source_url": lh.get("source_url", "")})
    for d0 in FOMC_MEETINGS.get(year, []):
        if d0 < date.today().isoformat():
            continue
        strategy = d0 in _FOMC_STRATEGY
        events.append({
            "date": d0, "code": "fomc",
            "title": "美联储FOMC议息会议" + ("（货币政策战略会议）" if strategy
                                            else "（利率决议）"),
            "time": "决议与发布会在北京时间次日凌晨 03:00（夏令时 02:00）",
            "market": "us", "level": "high", "source": "auto",
            "note": ("只讨论货币政策框架，不公布利率决议" if strategy else
                     "直接影响美债/美元与成长股估值，次日 A 股与港股情绪受传导"),
        })
    return events


# ---------------- 手动事件（FOMC/CPI 等非规则日期） ----------------

# 事件影响面表（2026-12-27 加）：一条事件对哪些标的利好/利空 + 依据 + 期限。
#
# 为什么必须结构化、不能继续塞进 note 字符串：
# - 原来只能写「池内利空:智谱/联想…;利多:科创50…」这样的一段文字。人能看懂，
#   但**查不了、聚合不了、推不了** —— 要回答「智谱受哪些事件影响」只能去解析文本。
# - `sa_news.sentiment` 是**新闻级单值**：同一条新闻对 A 股半导体利空、对国产替代
#   中期利多，一个字段表达不了两个方向。
# 方向：pos / neg / neutral。期限：short 短期 / mid 中期 / both 双向。
IMPACTS_DDL = """
CREATE TABLE IF NOT EXISTS sa_event_impacts (
    id          BIGSERIAL PRIMARY KEY,
    event_key   VARCHAR(64)  NOT NULL,
    event_date  DATE,
    code        VARCHAR(16)  NOT NULL,
    name        VARCHAR(64)  NOT NULL DEFAULT '',
    direction   VARCHAR(8)   NOT NULL,
    horizon     VARCHAR(8)   NOT NULL DEFAULT 'short',
    reason      TEXT         NOT NULL DEFAULT '',
    source      VARCHAR(16)  NOT NULL DEFAULT 'manual',
    updated_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (event_key, code)
);
CREATE INDEX IF NOT EXISTS idx_sa_event_impacts_code ON sa_event_impacts (code);
CREATE INDEX IF NOT EXISTS idx_sa_event_impacts_event ON sa_event_impacts (event_key);
"""

# 影响面的展示顺序：**利空优先**（与 news_fetcher 的情绪口径一致），中性居中，利好最后。
_IMPACT_ORDER = ("neg", "neutral", "pos")


def _iso(v):
    """date / datetime → ISO 串。

    ⚠️ **`date.isoformat()` 不接受 `timespec` 参数**（只有 `datetime.datetime` 接受）。
    写成 `v.isoformat(timespec="seconds")` 在纯 `date` 上直接抛
    `TypeError: date.isoformat() takes no keyword arguments` ——
    2026-12-27 生产 `/api/event-impacts` 500 的根因就是这个。
    用 `hasattr(v, "hour")` 区分 datetime 与 date（date 没有 hour）。
    """
    if v is None:
        return None
    if hasattr(v, "hour"):                      # datetime
        return v.isoformat(timespec="seconds")
    if hasattr(v, "isoformat"):                 # date
        return v.isoformat()
    return str(v)


def _impacts_by_event(cur, keys) -> dict:
    """事件键 → 影响面列表。表不存在 / 查询失败一律返回空，不让整个日历挂掉。"""
    keys = [k for k in (keys or []) if k]
    if not keys:
        return {}
    try:
        cur.execute(
            "SELECT event_key, code, name, direction, horizon, reason "
            "FROM sa_event_impacts WHERE event_key = ANY(%s) ORDER BY code",
            (keys,))
    except Exception as exc:
        print("[calendar] 影响面读取失败（忽略）: %s" % str(exc)[:140], flush=True)
        return {}
    out = {}
    for r in cur.fetchall():
        out.setdefault(r["event_key"], []).append({
            "code": r["code"], "name": r["name"], "direction": r["direction"],
            "horizon": r["horizon"], "reason": r["reason"]})
    for v in out.values():
        v.sort(key=lambda x: (_IMPACT_ORDER.index(x["direction"])
                              if x["direction"] in _IMPACT_ORDER else 9, x["code"]))
    return out


def load_manual(conn, from_iso: str) -> list[dict]:
    """库里的手动事件（from_iso 起），并挂上该事件的影响面。

    market / level / event_key 从库里读（2026-12-27 加列）。原来手动事件的
    market/level 是**写死的 'cn'/'mid'** —— 一条美国法案会被归成「中国市场 / 中等级」，
    盘前提醒也永远只按中等级对待（不会提前 3 天预告）。
    老库没有这三列时按旧行为回退，不让既有部署挂掉。
    """
    import psycopg2.extras
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        try:
            cur.execute("SELECT id, event_date, time_hint, title, note, "
                        "coalesce(event_key,'') AS event_key, "
                        "coalesce(market,'cn') AS market, "
                        "coalesce(level,'mid') AS level "
                        "FROM sa_calendar_events WHERE event_date >= %s "
                        "ORDER BY event_date, id", (from_iso,))
            rows = cur.fetchall()
        except Exception as exc:
            print("[calendar] 旧库无 event_key/market/level 列，按旧行为回退: %s"
                  % str(exc)[:140], flush=True)
            cur.execute("SELECT id, event_date, time_hint, title, note "
                        "FROM sa_calendar_events WHERE event_date >= %s "
                        "ORDER BY event_date, id", (from_iso,))
            return [{"id": r["id"], "date": r["event_date"].isoformat(),
                     "code": "manual", "title": r["title"], "time": r["time_hint"],
                     "market": "cn", "level": "mid", "note": r["note"],
                     "source": "manual", "event_key": "", "impacts": []}
                    for r in cur.fetchall()]
        impacts = _impacts_by_event(cur, [r.get("event_key") for r in rows])
        out = []
        for r in rows:
            ek = r.get("event_key") or ""
            out.append({"id": r["id"], "date": r["event_date"].isoformat(),
                        "code": "manual", "title": r["title"], "time": r["time_hint"],
                        "market": r.get("market") or "cn",
                        "level": r.get("level") or "mid",
                        "note": r["note"], "source": "manual",
                        "event_key": ek,
                        "impacts": impacts.get(ek, [])})
        return out


# ---------------- CPI 排期自动同步（百度经济日历，2026-10-17 加） ----------------
# 用户要的：「财经日历里要有中/美 CPI 的公布时间」。
#
# 为什么是百度经济日历（实测依据，别换）：
# - 官方源走不通：BLS schedule 页从本机请求 403（Akamai 拦截），NBS 无稳定日程接口；
# - 金十 CDN（cdn-rili.jin10.com）本机 DNS 解析不了（getaddrinfo failed）；
# - 百度经济日历**带未来排期**（实测 76 天逐日扫描 0 失败），中/美 CPI 都带
#   确切北京时间（中国 09:30、美国 20:30/21:30 随夏令时变）；
# - akshare 已封装成 news_economic_baidu()，不需要手写私有接口。
#
# 缓存到 data/econ_sync.json（与 lianghui.json 同模式），**不进数据库**——
# 日历只是只读视图，没必要占一张表，也不引入 schema 变更。
#
# 诚实标注（页面也会看到同步时间）：
# - 百度只收录「已排期」的数据，远月（2 个月外）可能还没收录 → 每天滚动重扫，
#   出现即补上（所以看不到更远的 CPI 不一定是不存在，是源头还没排）。
# - 只取日期/时间/系列名，**不用**预期/前值数值列（临近发布才会填，且天天变）。

SYNC_FILE = BASE_DIR / "data" / "econ_sync.json"
SYNC_HORIZON_DAYS = 60            # 默认滚动扫描窗口（天）
SYNC_REQUEST_DELAY = 0.25         # 逐日请求间隔（秒），对源礼貌

_SYNC_LOCK = threading.Lock()     # 同进程内防并发同步（守护线程 + 手动接口）

# 2026-12-14 用户：「国内国外的重大事情都要记录的呀」。原来只抓中/美 CPI，
# 60 天窗口实测只出 1 条事件，日历基本是空的。现在改成「白名单收国内外重大数据」。
#
# 为什么必须是白名单、不能只按「重要性」筛（实测依据）：
# - 百度一天 100~130 行，2 星里 26~29 条，其中绝大多数是噪音：
#   上期所每日仓单变动、SPDR/iShares 黄金持仓、API/EIA 每周库存、国债竞拍、
#   全社会用电量、发电装机容量、银行结售汇、产能利用率…这些对 A 股定价没有意义。
# - 所以按「系列名白名单」收，国内外都收，且只收真正有传导的头条读数。
#
# 规则：(正则, code, market, level, 标题, 备注)。同一 (code, 月份) 的多个分项
# （年率/月率/单月/年初至今）合并成 1 条事件，备注里列出分项。
# CPI 分项噪音：百度对「临近公布」的美/中 CPI 会展开成几十个分项
# （住所/食品/能源/二手汽车/新交通工具…），只留头条读数，分项一律丢。
_CPI_SUB_KW = ("住所", "二手汽车", "新交通工具", "食品", "服装", "医疗",
               "交通", "通信", "教育", "住房", "能源", "核心商品")

_NOISE_KW = ("仓单", "持仓", "库存", "每日", "竞拍", "引伸需求", "红皮书",
             "抵押贷款", "用电量", "发电装机", "结售汇", "外商直接投资",
             "产能利用", "资产负债表", "短观", "电力")

MAJOR_EVENT_RULES = [
    # ---------------- 国内 ----------------
    (r"^中国(\d+月|第[一二三四]季度)GDP", "cn_gdp", "cn", "high", "中国{period}GDP",
     "季度增长读数，政策力度与顺周期板块的总锚"),
    (r"^中国\d+月官方(制造业|非制造业|综合)PMI$", "cn_pmi_official", "cn", "high",
     "中国{mm}月官方PMI", "统计局 PMI，荣枯线上下决定周期股方向"),
    (r"^中国\d+月RatingDog(制造业|服务业)PMI$", "cn_pmi_caixin", "cn", "mid",
     "中国{mm}月财新PMI", "财新（RatingDog）PMI，中小企业口径"),
    (r"^中国\d+月CPI", "cpi_cn", "cn", "mid",
     "中国{mm}月CPI", "国家统计局发布，同比/环比"),
    (r"^中国\d+月PPI年率", "cn_ppi", "cn", "mid",
     "中国{mm}月PPI", "工业品价格，上游利润与通胀链条"),
    (r"^中国\d+月M2货币供应年率", "cn_m2", "cn", "mid",
     "中国{mm}月M2货币供应", "央行金融数据，宽松/收紧的先行读数"),
    (r"^中国\d+月社会融资规模", "cn_tsf", "cn", "mid",
     "中国{mm}月社会融资规模", "实体融资需求，与信贷数据同日发布"),
    (r"^中国\d+月新增人民币贷款", "cn_loan", "cn", "mid",
     "中国{mm}月新增人民币贷款", "信贷投放力度"),
    (r"^中国\d+月社会消费品零售总额年率\(%\)$", "cn_retail", "cn", "mid",
     "中国{mm}月社会消费品零售总额", "消费复苏强度，白酒/家电/汽车敏感"),
    (r"^中国\d+月规模以上工业增加值年率-单月", "cn_iva", "cn", "mid",
     "中国{mm}月规模以上工业增加值", "工业生产景气，顺周期/资源股敏感"),
    (r"^中国\d+月城镇固定资产投资年率-年初至今", "cn_fai", "cn", "mid",
     "中国{mm}月城镇固定资产投资", "基建/地产投资强度"),
    (r"^中国\d+月城镇调查失业率", "cn_unemp", "cn", "mid",
     "中国{mm}月城镇调查失业率", "就业读数，影响政策定调"),
    (r"^中国\d+月(出口|进口)年率-美元计价", "cn_trade", "cn", "mid",
     "中国{mm}月进出口", "外需读数，关税与汇率敏感"),
    (r"^中国\d+月规模以上工业企业利润年率-单月", "cn_profit", "cn", "mid",
     "中国{mm}月工业企业利润", "盈利周期读数"),
    (r"^中国\d+月外汇储备", "cn_fx", "cn", "low",
     "中国{mm}月外汇储备", "资本流动与汇率压力"),
    # ---------------- 美国 ----------------
    (r"^美国\d+月(核心)?CPI", "cpi_us", "us", "high",
     "美国{mm}月CPI", "劳工统计局发布，直接决定降息路径与全球风险偏好"),
    (r"^美国\d+月(核心)?PCE物价指数年率", "us_pce", "us", "high",
     "美国{mm}月PCE物价指数", "美联储最看重的通胀指标"),
    (r"^美国\d+月零售销售(年率|月率)\(%\)$", "us_retail", "us", "high",
     "美国{mm}月零售销售", "消费韧性强弱"),
    (r"^美国\d+月(季调后)?非农就业人口", "us_nfp_data", "us", "high",
     "美国{mm}月非农就业", "就业读数，非农夜美股与次日 A 股情绪"),
    (r"^美国\d+月失业率\(%\)$", "us_unemp", "us", "mid",
     "美国{mm}月失业率", "与非农同日发布"),
    (r"^美国\d+月ISM(制造业|非制造业)PMI", "us_ism", "us", "high",
     "美国{mm}月ISM PMI", "美国景气度，影响全球风险偏好"),
    (r"^美国\d+月ADP就业人数", "us_adp", "us", "mid",
     "美国{mm}月ADP就业", "非农前瞻"),
    (r"^美国\d+月耐用品订单", "us_dgo", "us", "mid",
     "美国{mm}月耐用品订单", "制造业投资强度"),
    (r"^美国\d+月PPI年率\(%\)$", "us_ppi", "us", "mid",
     "美国{mm}月PPI", "通胀链条上游"),
    (r"^美国(\d+月|第[一二三四]季度)GDP", "us_gdp", "us", "high",
     "美国{period}GDP", "美国增长读数"),
    # ---------------- 欧元区 / 日本（只收对全球流动性有传导的两个） ----------------
    (r"^欧元区\d+月(调和)?CPI年率", "eu_cpi", "eu", "mid",
     "欧元区{mm}月CPI", "欧央行路径对全球流动性有外溢"),
    (r"^日本\d+月(全国)?(核心)?CPI年率", "jp_cpi", "jp", "low",
     "日本{mm}月CPI", "日元套息交易的关键变量"),
]

# 百度日历的「地区」列 → 内部键（必须显式映射：早期 bug 是直接拿中文地区
# 当 bucket 键，而元信息表键是 cn/us，必然 KeyError）
_REGION_KEY = {"中国": "cn", "美国": "us", "欧元区": "eu", "日本": "jp", "英国": "uk"}


def _clean_cell(v) -> str:
    """把 pandas 的 NaN/None 等脏值统一成空串。"""
    s = str(v if v is not None else "").strip()
    return "" if s in ("nan", "NaT", "None") else s


def _fetch_day(day: date) -> list[dict]:
    """取某一天的经济日历行（akshare 封装百度）。[] = 当天无安排。"""
    import akshare as ak
    df = ak.news_economic_baidu(date=day.strftime("%Y%m%d"))
    if df is None or len(df) == 0:
        return []
    return [dict(r) for r in df.to_dict("records")]


def _period_label(name: str) -> str:
    """从事件名里取统计期：'11月' / '第三季度'；取不到给空串。"""
    m = re.search(r"(\d+)月", name)
    if m:
        return m.group(1)
    m = re.search(r"第([一二三四])季度", name)
    return "第%s季度" % m.group(1) if m else ""


def _series_label(name: str) -> str:
    """去掉「国家+期次」前缀与 (%) 后缀，留下系列名（合并时列进备注）。"""
    s = re.sub(r"^[^\d]{2,5}?(\d+月|第[一二三四]季度)", "", name)
    return s.replace("(%)", "").strip() or name


def _major_events_for_day(day: date, rows: list[dict]) -> list[dict]:
    """按白名单汇总一天里的国内外重大事件（同 code 的分项合并成 1 条）。

    未命中白名单的行直接丢弃 —— 这是刻意的：宁缺毋滥，宁可少记也不要让
    「上期所每日仓单」「黄金持仓」这类噪音把日历淹掉。
    """
    bucket: dict[tuple, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = _clean_cell(r.get("事件"))
        market = _REGION_KEY.get(_clean_cell(r.get("地区")))
        if not name or not market:
            continue
        if any(k in name for k in _NOISE_KW):
            continue
        for rule in MAJOR_EVENT_RULES:
            rx, code, rmarket, level, title, note = rule
            if rmarket != market:
                continue
            if not re.search(rx, name):
                continue
            if code in ("cpi_cn", "cpi_us") and any(k in name for k in _CPI_SUB_KW):
                continue
            info = bucket.setdefault((code, _period_label(name)),
                                     {"times": set(), "series": []})
            t = _clean_cell(r.get("时间"))
            if t:
                info["times"].add(t)
            info["series"].append(_series_label(name))
            break

    out = []
    by_code = {r[1]: r for r in MAJOR_EVENT_RULES}
    for (code, period), info in bucket.items():
        _, _, market, level, title, note = by_code[code]
        series = list(dict.fromkeys(info["series"]))       # 去重保序
        times = sorted(info["times"])
        out.append({
            "date": day.isoformat(), "code": code,
            "title": title.replace("{mm}", period).replace("{period}", period),
            "time": times[0] if times else "",
            "market": market, "level": level,
            "note": note.replace("{series}", "、".join(series)),
            "source": "econ_sync",
        })
    out.sort(key=lambda e: (e["time"], e["code"]))
    return out


def _load_sync() -> dict:
    try:
        d = json.loads(SYNC_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_sync(payload: dict) -> None:
    SYNC_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SYNC_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(SYNC_FILE)


def load_synced_events(from_iso: str | None = None) -> list[dict]:
    """缓存里 from_iso（含）之后的事件（只读，不联网）。"""
    since = from_iso or date.today().isoformat()
    return [e for e in (_load_sync().get("events") or [])
            if isinstance(e, dict) and str(e.get("date") or "") >= since]


def sync_meta() -> dict:
    """同步状态（页面显示用）。"""
    d = _load_sync()
    window = d.get("window") or ["", ""]
    return {"last_synced_at": d.get("synced_at") or "",
            "event_count": len(d.get("events") or []),
            "window_end": window[1] if len(window) > 1 else "",
            "failed_days": len(d.get("failed_days") or []),
            "warn": d.get("warn") or "",
            "running": _SYNC_LOCK.locked()}


def sync_due(interval_hours: float) -> bool:
    """距上次成功同步是否已超过 interval_hours（没同步过 = 到期）。"""
    ts = _load_sync().get("synced_at")
    if not ts:
        return True
    try:
        last = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return True
    return (datetime.now() - last).total_seconds() >= float(interval_hours) * 3600


def sync_cpi_events(*, days: int | None = None, delay: float | None = None,
                    fetch_fn=None, today: date | None = None) -> dict:
    """滚动扫描未来窗口，汇总国内外重大数据排期写入缓存（拿不到锁就跳过）。

    函数名沿用 sync_cpi_events（历史名字，调用方不改），实际收的是白名单里的全部宏观数据。

    三条防呆都写在这里（每条对应一种「静默把数据弄丢」的场景）：
    - 单日失败不中断整轮，**失败的日期沿用旧缓存**（网络抖一下不该抹掉已知排期）；
    - 全部日期都失败 → 不写缓存、synced_at 不更新，下一轮自动重试；
    - 扫到 0 条而旧缓存非空 → 保留旧数据并标 warn（源头口径变了也不能
      让已知排期从日历里静默消失）。
    """
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"ok": False, "busy": True, "error": "已有同步任务在跑"}
    try:
        return _sync_impl(days=days, delay=delay, fetch_fn=fetch_fn, today=today)
    finally:
        _SYNC_LOCK.release()


def _sync_impl(*, days: int | None = None, delay: float | None = None,
               fetch_fn=None, today: date | None = None) -> dict:
    today = today or date.today()
    days = int(days or SYNC_HORIZON_DAYS)
    delay = SYNC_REQUEST_DELAY if delay is None else delay
    fetch = fetch_fn or _fetch_day

    old = _load_sync()
    old_events = [e for e in (old.get("events") or []) if isinstance(e, dict)]
    events: list[dict] = []
    failed: list[str] = []
    requests = 0
    for i in range(days + 1):
        day = today + timedelta(days=i)
        requests += 1
        try:
            rows = fetch(day)
        except Exception as exc:
            failed.append(day.isoformat())
            events += [e for e in old_events if e.get("date") == day.isoformat()]
            print(f"[calendar] CPI 同步 {day} 失败: "
                  f"{type(exc).__name__}: {str(exc)[:120]}", flush=True)
        else:
            events += _major_events_for_day(day, rows or [])
        if delay:
            time.sleep(delay)

    if failed and len(failed) >= requests:
        return {"ok": False, "error": "全部日期抓取失败，缓存未更新",
                "failed_days": failed}

    warn = ""
    if not events and old_events:
        events = old_events
        warn = "本次未扫到任何 CPI（保留旧缓存）"

    dedup: dict[tuple, dict] = {}
    for e in events:
        dedup[(e.get("date"), e.get("code"))] = e
    events = [dedup[k] for k in sorted(dedup)]

    payload = {"synced_at": datetime.now().isoformat(timespec="seconds"),
               "window": [today.isoformat(), (today + timedelta(days=days)).isoformat()],
               "requests": requests, "failed_days": failed, "warn": warn,
               "events": events}
    _write_sync(payload)
    return {"ok": True, "events": len(events), "requests": requests,
            "failed_days": failed, "warn": warn}


def sync_async(**kw) -> dict:
    """手动触发：后台线程跑（别占住 HTTP 请求线程），立刻返回。

    锁在本函数先拿、由工作线程释放（threading.Lock 允许跨线程 release），
    这样「两个请求同时点」不会起两个同步；拿不到锁就是 busy。
    """
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"started": False, "busy": True}

    def _run():
        try:
            res = _sync_impl(**kw)
            print(f"[calendar] CPI 手动同步完成: {res}", flush=True)
        except Exception as exc:
            print(f"[calendar] CPI 手动同步失败: {type(exc).__name__}: {exc}",
                  flush=True)
        finally:
            _SYNC_LOCK.release()

    threading.Thread(target=_run, daemon=True, name="econ_sync_manual").start()
    return {"started": True}


# ---------------- 每日盘前提醒 ----------------

def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"sent": {}}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(exist_ok=True)
    # 只保留最近 60 天的键，防文件无限膨胀
    cutoff = (date.today() - timedelta(days=60)).isoformat()
    state["sent"] = {k: v for k, v in state.get("sent", {}).items() if k >= cutoff}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def upcoming_events(conn, months: int = 3) -> list[dict]:
    """规则事件 + 年度政治事件 + 手动事件 + 新股排期 + CPI/财报同步 合并视图（按日期排序）。"""
    today = date.today()
    auto = generate_events(months=months)
    end = (today + timedelta(days=months * 31)).isoformat()
    for y in (today.year, today.year + 1):        # 跨年时把明年的也带上
        auto += yearly_events(y)
    manual = [e for e in load_manual(conn, today.isoformat()) if e["date"] <= end]
    ipo = _ipo_events(end)
    synced = [e for e in load_synced_events(today.isoformat()) if e["date"] <= end]
    earn = _earn_events(end)
    return sorted(auto + manual + ipo + synced + earn,
                  key=lambda e: (e["date"], e["source"], e["code"]))


def _ipo_events(end_iso: str) -> list[dict]:
    """新股排期并进日历视图。

    失败静默：IPO 排期是锦上添花，拉不到不该让整个财经日历 500。
    """
    try:
        import ipo_calendar
        return [e for e in ipo_calendar.calendar_events(days=120)
                if e["date"] <= end_iso]
    except Exception as exc:
        print(f"[calendar] 新股排期并入失败（忽略）: {exc}", flush=True)
        return []


def _earn_events(end_iso: str) -> list[dict]:
    """财报排期（持仓 + 所属板块龙头 + 常备龙头清单）并进日历视图。失败静默（同 _ipo_events）。"""
    try:
        import earnings_sync
        return [e for e in earnings_sync.load_events() if e["date"] <= end_iso]
    except Exception as exc:
        print(f"[calendar] 财报排期并入失败（忽略）: {exc}", flush=True)
        return []


def check_calendar_once(conn, notify_fn=None) -> list[dict]:
    """盘前提醒：今天/明天有事件合并推一条；high 级再提前 3 天预告一次。

    notify_fn(title, content) 注入（app 传 notifier.notify），None 时只返回
    将推内容（测试用）。返回本次触发的提醒列表；同键只推一次（state 文件记账）。
    """
    today = date.today()
    events = [e for e in upcoming_events(conn, months=1)
              if e["date"] <= (today + timedelta(days=31)).isoformat()]
    state = _load_state()
    sent = state["sent"]
    alerts: list[dict] = []

    def fmt(e: dict) -> str:
        mark = "⚡" if e["level"] == "high" else "•"
        t = f" {e['time']}" if e.get("time") else ""
        return f"{mark} {e['date']}{t} {e['title']}"

    # 今天/明天
    near = [e for e in events if e["date"] in (today.isoformat(),
                                               (today + timedelta(days=1)).isoformat())]
    key = f"near:{today.isoformat()}"
    if near and key not in sent:
        content = "今明两日财经日历：\n\n" + "\n".join(fmt(e) for e in near) + \
                  "\n\n（交割/调仓日尾盘易波动，注意仓位）"
        alerts.append({"key": key, "title": "📅 财经日历提醒", "content": content})
        sent[key] = today.isoformat()
    # high 级提前 3 天
    for e in events:
        if e["level"] != "high":
            continue
        d0 = date.fromisoformat(e["date"])
        if (d0 - today).days == 3:
            k3 = f"{e['date']}:pre3"
            if k3 not in sent:
                alerts.append({"key": k3, "title": "📅 重要事件预告",
                               "content": f"3 天后（{e['date']}）：{e['title']}"
                                          + (f"\n{e['note']}" if e.get("note") else "")})
                sent[k3] = today.isoformat()
    _save_state(state)
    if notify_fn:
        for a in alerts:
            try:
                notify_fn(a["title"], a["content"], event="calendar")
            except Exception as exc:
                print(f"[calendar] 通知失败: {exc}", flush=True)
    return alerts
