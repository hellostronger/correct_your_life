"""Stock Advisor - 本地股票跟踪分析服务

零成本方案：
- 行情：腾讯公开行情接口（免费，无需 key）
- 存储：云上 PostgreSQL（复用 D:\\correct_your_life\\.env 中的 DB_* 配置）
- 报告：reports/ 目录下的 Markdown，由 Claude 定时任务生成
- 分析：Claude 会话定时任务搜新闻 + 综合研判

启动：python app.py  （或 uvicorn app:app --port 8686）
页面：http://127.0.0.1:8686/
"""

import json
import os
import random              # xhs 抓取间隔抖动用（固定周期是风控的脚本特征）
import re
import sys
import threading
import tempfile
import shutil
import time
import traceback          # 守护线程/后台线程的 except 里要打栈（2026-09-25 顺手补：原来漏 import）
from datetime import date, datetime, timedelta, timezone
import datetime as _dt_mod

# 需要序列化成 ISO 字符串的数据库类型（别在函数签名里用 date 当参数名，
# 那会遮蔽同名类型，isinstance 会直接 TypeError）
_DT_TYPES = (_dt_mod.datetime, _dt_mod.date)
from pathlib import Path

# 禁用 requests 对系统代理的读取：urllib.getproxies() 在 Windows 上会读到注册表
# 的 WinINET 代理（如 127.0.0.1:6478），那是给浏览器的——挂掉/半挂时脚本内全部
# 行情/东财请求跟着 ProxyError（2026-09-25 实测）。NO_PROXY=* 等效全部直连。
os.environ.setdefault("NO_PROXY", "*")
os.environ.setdefault("no_proxy", "*")

# 🔴 stdout/stderr 编码（2026-10-16 F1）。Windows 下 sys.stdout 默认是控制台编码
# （本机实测 cp936/GBK），含 emoji 的 print（如「📊 盘中量能」标题、通知正文）
# 会抛 UnicodeEncodeError，而它恰好出现在「notify 成功但日志打 alert pushed 失败」
# 的 except 里，让日志显示成 notify failed —— 成功被误报成失败。
# errors="replace" 保证任何字符最多变替换符，绝不再抛。
def _fix_stdio_encoding() -> None:
    for stream in (getattr(sys, "stdout", None), getattr(sys, "stderr", None)):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass      # 被重定向成非 TextIOWrapper 时跳过，不影响启动


_fix_stdio_encoding()

import psycopg2
import psycopg2.extras
import requests
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from typing import Any
from pydantic import BaseModel, Field
from urllib.parse import quote

import conf_util
import config_schema
import cost_estimate
import crypto_watch
import etf_flows

# 事件日历模块（2026-12-28）。
# 🔴 **必须防御式导入**：app.py 在 import 期就会跑 init_db，模块一旦缺失 =
#    ImportError 冒泡 = **整个服务起不来**（端口不通，比少一个接口严重得多）。
#    镜像可能是从 git 取文件构建的，本地未提交的新模块不会跟着进去 ⇒ 这里不能硬 import。
try:
    import event_calendar
except Exception as _evc_exc:            # noqa: BLE001
    event_calendar = None
    print(f"[app] 事件日历模块不可用（非致命，接口将不可用）: {_evc_exc}", flush=True)
import factor_api
import factor_zoo
import futures_watch
import fx_watch
import holiday_calendar
import ilink_client
import ipo_calendar
import ipo_llm
import ipo_market
import ipo_strategy
import integration_api
import lot_rate
import macro_rates
import market_temperature
import model_client
import notify_events
import project_api
import skill_api
import trade_snapshot
import trade_evidence

import demands
import trade_amend
# 需求 id=10 / id=12（2026-12-20）：股东研究数据适配 + 股本/市值口径
import holder_data
import share_capital
# 需求 id=13（2026-12-20）：收入 / PS 估值锚定
import company_valuation
import trade_reason
import price_watch
import reentry_watch
import data_freshness
import oversold
import risk_rules
import stock_picker
import hk_sector
import picker_advice
import selfcheck
import broker_cash
import holding_metrics
import account_anchors
import advice_followup
import daily_assets
import daily_pnl
import intraday_assets
import intraday_range
import pnl_attribution
import liquidation_sim
import watch_fluct
import watch_anchor
import watch_fundamental
import kline_candle
import wechat_mp
import web_chat
import wx_chat
import wx_commands
import wx_inbound
import wx_outbox
import x_monitor
import model_watch

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"          # 兼容保留：迁移前旧 JSON 数据所在目录
REPORTS_DIR = BASE_DIR / "reports"
REPORTS_DIR.mkdir(exist_ok=True)

ENV_FILE = BASE_DIR.parent / ".env"

# 调度默认值：config.yaml 的 schedule 段缺失/坏值时的回落（网页「⚙️ 调度设置」可改）
DEFAULT_SCHEDULE = {
    "premarket_report": {"enabled": True, "time": "08:23"},
    "postmarket_report": {"enabled": True, "time": "15:57"},
    "withdrawal": {"check_time": "15:10"},
    "paper": {"decide_time": "15:35", "settle_time": "16:10"},
    "sector": {"snapshot_time": "15:10"},
    "alerts": {"check_time": "08:30"},
    "calendar": {"start_time": "08:00", "end_time": "12:00"},
}
# 抓取周期在各模块自己的段里（news/bili/wb/sector/volume），调度页只做单键手术式改写，
# 不复制一份真源。这里的默认值仅用于 GET 回显。
DEFAULT_INTERVALS = {
    "news": {"enabled": True, "interval_minutes": 30},
    "bili": {"enabled": True, "interval_minutes": 30},
    "wb": {"enabled": True, "interval_minutes": 60},
    # 小红书关键词舆情（笔记+评论，调 MediaCrawler 搜索模式）；风控严，周期别太短
    "xhs": {"enabled": True, "interval_minutes": 120},
    "sector": {"enabled": True, "interval_minutes": 5},
    "volume": {"enabled": True, "interval_minutes": 5},
    # 实盘做T建议（2026-10-11）。登记进这一张表就自动出现在「⚙️ 调度」页：
    # 复选框 + 间隔输入框都由 SCH_INTERVALS 通用生成，不用写任何专用 UI。
    # ⚠️ 只读、只推建议、**绝不下单**（实盘操作始终由本人手动执行）。
    # 默认开（2026-10-27 用户要求）：只读建议，不涉及任何成交。
    "t_adv": {"enabled": True, "interval_minutes": 15},
    # 聚宽策略每日结论（2026-10-23）。读写的就是 config.yaml 顶层 strategy_daily 段，
    # 与 strategy_daily.load_daily_conf() 同一份 —— 不复制真源。
    # 默认开（用户要求「每天运行」）；enabled 只是「本线程要不要自己跑」
    # 的总闸，手动点「试运行」不受它限制。
    "strategy_daily": {"enabled": True, "interval_minutes": 1440},
    # 财报披露前/后避险预案（2026-10-29）。**只读建议、绝不下单**：
    # 披露前冻结预期并给 if / else if / else 分支，披露后拿实际值匹配分支。
    # 读写的就是顶层 `event_risk:` 段（_load_schedule_conf / schedule_update 对
    # DEFAULT_INTERVALS 每个键都取顶层同名段），所以「⚙️ 调度」页自动出现开关。
    # 间隔 30 分钟够了：预案的输入（预期 / 估值 / 同行 PE）按天变，不是分钟级。
    "event_risk": {"enabled": True, "interval_minutes": 30},
}
# ⚠️ news 的周期真身是 `news.fetch_interval_minutes`（_auto_fetch_loop 和
# news_fetcher 都读它），而 `news.interval_minutes` 是历史遗留的**幽灵键**：
# 调度页一直写的是它，于是「在调度页改新闻抓取周期」从来没生效过
# （2026-09-26 核对 _auto_fetch_loop 源码时发现）。这里把读写都指到真身上，
# 幽灵键已从 config.yaml 删除。
INTERVAL_KEY = {"news": "fetch_interval_minutes"}
# news 没有独立的 enabled 开关（0 分钟即关闭），UI 上不给它画复选框
INTERVAL_NO_ENABLED = {"news"}


def _interval_key(name: str) -> str:
    return INTERVAL_KEY.get(name, "interval_minutes")


def _load_db_conf() -> dict:
    """从仓库根目录 .env 读取 DB_* 配置（不依赖第三方 dotenv）。"""
    conf = {
        "host": os.environ.get("DB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "user": os.environ.get("DB_USERNAME", "postgres"),
        "password": os.environ.get("DB_PASSWORD", ""),
        "dbname": os.environ.get("DB_DATABASE", "postgres"),
    }
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            mapping = {
                "DB_HOST": "host", "DB_PORT": "port",
                "DB_USERNAME": "user", "DB_PASSWORD": "password",
                "DB_DATABASE": "dbname",
            }
            if key in mapping:
                conf[mapping[key]] = int(value) if key == "DB_PORT" else value
    return conf


DB_CONF = _load_db_conf()
# 同一张云库上还有其他业务（dify 的 144 张表），前缀 sa_ 隔离命名空间
SA_TABLES = ("sa_watchlist", "sa_holdings")

LOCK = threading.Lock()  # 序列化写操作，避免多请求并发写坏数据


def get_conn():
    """云库建连偶发超时（同实例还跑着 dify，负载波动），重试 2 次兜底。"""
    last_exc: Exception | None = None
    # 连接超时允许 DB_CONNECT_TIMEOUT 覆盖（DB 掉线时本次启动快速失败给 UI 留活路）
    try:
        _cto = int(os.environ.get("DB_CONNECT_TIMEOUT", "45"))
    except (TypeError, ValueError):
        _cto = 45
    for attempt in range(3):
        try:
            return psycopg2.connect(connect_timeout=_cto, **DB_CONF)
        except psycopg2.OperationalError as exc:
            last_exc = exc
            if attempt < 2:
                time.sleep(1 + attempt)  # 1s、2s 退避
    raise last_exc


def init_db():
    """建表（幂等）。自动把本地旧 JSON 数据迁移进云库。

    云库不稳：建连慢（最长 20s+）、长会话还可能被服务端掐断。之前整块 DDL
    一条 execute 提交，单次 >100s 甚至 hang 死；改成逐条语句 + 独立短连接 +
    每条重试 2 次，单条失败不影响其余（DDL 幂等，重跑安全）。
    """
    ddl = """
    CREATE TABLE IF NOT EXISTS sa_watchlist (
        code      VARCHAR(8) PRIMARY KEY,
        name      VARCHAR(64) NOT NULL DEFAULT '',
        note      VARCHAR(255) NOT NULL DEFAULT '',
        added_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    ALTER TABLE sa_watchlist ADD COLUMN IF NOT EXISTS keywords TEXT NOT NULL DEFAULT '';
    ALTER TABLE sa_watchlist ADD COLUMN IF NOT EXISTS keywords_pos TEXT NOT NULL DEFAULT '';
    ALTER TABLE sa_watchlist ADD COLUMN IF NOT EXISTS keywords_neg TEXT NOT NULL DEFAULT '';
    -- social_keys：这只票属于哪些概念/板块词（逗号分隔），用于社媒信号的概念层。
    -- 2026-09-29 加。**刻意不给默认映射表** —— 实测按公司名匹配社媒内容命中率为
    -- 0.0%（社媒讲的是板块概念，不讲公司全名：「PCB龙头，直线封涨停」里没有任一
    -- 自选股的公司名），而静态概念表会产生假阳性：「创新药」里的「创新」会匹配到
    -- 蓝色光标，「涨停」会把所有含该词的票全拉进来。宁可漏，不可错 —— 假阳性喂给
    -- LLM 比不给更糟。留空则只走「直呼」与「全市场热度」两层，由 LLM 自行判断
    -- 「现在什么题材在火、和这只票有没有关系」。
    ALTER TABLE sa_watchlist ADD COLUMN IF NOT EXISTS social_keys TEXT NOT NULL DEFAULT '';
    CREATE TABLE IF NOT EXISTS sa_holdings (
        code      VARCHAR(8) PRIMARY KEY,
        name      VARCHAR(64) NOT NULL DEFAULT '',
        shares    INTEGER NOT NULL CHECK (shares > 0),
        cost      NUMERIC(12,4) NOT NULL CHECK (cost > 0),
        buy_date  DATE,
        added_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_trades (
        id          BIGSERIAL PRIMARY KEY,
        code        VARCHAR(8) NOT NULL,
        trade_date  TIMESTAMP NOT NULL,
        side        VARCHAR(4) NOT NULL CHECK (side IN ('buy', 'sell')),
        shares      INTEGER NOT NULL CHECK (shares > 0),
        price       NUMERIC(12,4) NOT NULL CHECK (price > 0),
        note        VARCHAR(255) NOT NULL DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_news (
        id            BIGSERIAL PRIMARY KEY,
        code          VARCHAR(8) NOT NULL,
        title         TEXT NOT NULL,
        url           TEXT NOT NULL UNIQUE,
        source        VARCHAR(32) NOT NULL,
        media         VARCHAR(64) NOT NULL DEFAULT '',
        publish_time  TIMESTAMPTZ,
        fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    -- 关键词轮命中的新闻情绪标记：pos=利好词抓到，neg=利空词抓到，空=按股票名抓的
    ALTER TABLE sa_news ADD COLUMN IF NOT EXISTS sentiment VARCHAR(4) NOT NULL DEFAULT '';
    CREATE TABLE IF NOT EXISTS sa_news_related (
        url      TEXT NOT NULL,
        code     VARCHAR(8) NOT NULL,
        PRIMARY KEY (url, code)
    );
    CREATE TABLE IF NOT EXISTS sa_notify_wx (
        uid       VARCHAR(64) PRIMARY KEY,
        note      VARCHAR(255) NOT NULL DEFAULT '',
        bound_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_wx_ilink (
        field       VARCHAR(32) PRIMARY KEY,
        value       TEXT NOT NULL DEFAULT '',
        updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_wx_users (
        ilink_user_id  VARCHAR(128) PRIMARY KEY,
        note           VARCHAR(255) NOT NULL DEFAULT '',
        context_token  TEXT NOT NULL DEFAULT '',
        bound_at       TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    -- 止盈策略=与股票无关的通用模板（如「+10%」），由买入笔引用；
    -- 触发状态记在交易行上（每笔只触发一次）。旧版按股票建的表直接重建。
    -- kind 全集（内置常见量化退出策略，config 存放各类型专有参数）：
    --   pct        固定止盈（涨幅达 target_pct%）
    --   drawdown   回撤止盈（盈利超 target_pct% 激活，离峰值回撤 drawdown_pct% 触发）
    --   trailing   移动止盈（买入起跟踪峰值，回撤 drawdown_pct% 即触发，无激活线）
    --   stop_loss  止损（现价 <= 成本*(1-target_pct%) 触发，target_pct 存损失%）
    --   ladder     分批止盈（config.steps = [{pct, ratio}...]，到档通知逐档卖出）
    --   time_stop  时间止盈（config.hold_days 个交易日后通知复盘）
    -- 2026-09-29 移除「每次启动 DROP TABLE sa_strategies」：
    -- 那条语句会把用户通过 /api/strategies 建的策略**每次重启都清空**（策略表当时是 0 行，一直没暴露），
    -- 并且在 sa_paper_strategy_bindings 加上外键后直接把启动顶崩（DependentObjectsStillExist）。
    -- 旧版「按股票建行」的表结构改由 _drop_legacy_strategies() 一次性迁移处理。
    CREATE TABLE IF NOT EXISTS sa_strategies (
        id            BIGSERIAL PRIMARY KEY,
        name          VARCHAR(128) NOT NULL DEFAULT '',
        kind          VARCHAR(16) NOT NULL DEFAULT 'pct'
                      CHECK (kind IN ('pct', 'drawdown', 'trailing', 'stop_loss',
                                      'ladder', 'time_stop')),
        target_pct    NUMERIC(8,2) NOT NULL CHECK (target_pct > 0),
        drawdown_pct  NUMERIC(8,2),
        config        JSONB NOT NULL DEFAULT '{}'::jsonb,
        note          VARCHAR(255) NOT NULL DEFAULT '',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS strategy_id BIGINT;
    ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS strategy_triggered_at TIMESTAMPTZ;
    ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS strategy_peak_price NUMERIC(12,4);
    ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS strategy_ladder_step INTEGER NOT NULL DEFAULT 0;
    -- 2026-12-13 需求 id 8「交易记录挂截图存证」：表里**只存文件名**，
    -- 文件本体在 data/trade_evidence/（见 trade_evidence.py）。
    ALTER TABLE sa_trades ADD COLUMN IF NOT EXISTS img_name VARCHAR(160) NOT NULL DEFAULT '';
    DROP INDEX IF EXISTS idx_sa_strategies_code;
    CREATE INDEX IF NOT EXISTS idx_sa_news_code_time ON sa_news (code, publish_time DESC);
    CREATE INDEX IF NOT EXISTS idx_sa_news_rel_code ON sa_news_related (code);
    CREATE INDEX IF NOT EXISTS idx_sa_trades_code_date ON sa_trades (code, trade_date);
    CREATE TABLE IF NOT EXISTS sa_bili_creators (
        uid       VARCHAR(32) PRIMARY KEY,
        name      VARCHAR(128) NOT NULL DEFAULT '',
        note      VARCHAR(255) NOT NULL DEFAULT '',
        added_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_bili_dynamics (
        dynamic_id  VARCHAR(128) PRIMARY KEY,
        uid         VARCHAR(32) NOT NULL DEFAULT '',
        author_name VARCHAR(128) NOT NULL DEFAULT '',
        dtype       VARCHAR(64) NOT NULL DEFAULT '',
        title       TEXT NOT NULL DEFAULT '',
        text        TEXT NOT NULL DEFAULT '',
        bvid        VARCHAR(64) NOT NULL DEFAULT '',
        aid         VARCHAR(64) NOT NULL DEFAULT '',
        pub_ts      TIMESTAMPTZ,
        stats       JSONB NOT NULL DEFAULT '{}'::jsonb,
        is_read     BOOLEAN NOT NULL DEFAULT FALSE,
        fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_bili_comments (
        comment_id  VARCHAR(128) PRIMARY KEY,
        dynamic_id  VARCHAR(128) NOT NULL DEFAULT '',
        content     TEXT NOT NULL DEFAULT '',
        author      VARCHAR(128) NOT NULL DEFAULT '',
        pub_ts      TIMESTAMPTZ,
        like_count  INTEGER NOT NULL DEFAULT 0,
        fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_bili_dyn_pub ON sa_bili_dynamics (pub_ts DESC);
    CREATE INDEX IF NOT EXISTS idx_sa_bili_dyn_uid ON sa_bili_dynamics (uid);
    CREATE INDEX IF NOT EXISTS idx_sa_bili_cmt_dyn ON sa_bili_comments (dynamic_id);
    CREATE TABLE IF NOT EXISTS sa_wb_creators (
        uid       VARCHAR(32) PRIMARY KEY,
        name      VARCHAR(128) NOT NULL DEFAULT '',
        note      VARCHAR(255) NOT NULL DEFAULT '',
        added_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_wb_posts (
        note_id     VARCHAR(64) PRIMARY KEY,
        uid         VARCHAR(32) NOT NULL DEFAULT '',
        author_name VARCHAR(128) NOT NULL DEFAULT '',
        text        TEXT NOT NULL DEFAULT '',
        pub_ts      TIMESTAMPTZ,
        stats       JSONB NOT NULL DEFAULT '{}'::jsonb,
        is_read     BOOLEAN NOT NULL DEFAULT FALSE,
        fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_wb_comments (
        comment_id  VARCHAR(128) PRIMARY KEY,
        note_id     VARCHAR(64) NOT NULL DEFAULT '',
        content     TEXT NOT NULL DEFAULT '',
        author      VARCHAR(128) NOT NULL DEFAULT '',
        pub_ts      TIMESTAMPTZ,
        like_count  INTEGER NOT NULL DEFAULT 0,
        fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_wb_post_pub ON sa_wb_posts (pub_ts DESC);
    CREATE INDEX IF NOT EXISTS idx_sa_wb_post_uid ON sa_wb_posts (uid);
    CREATE INDEX IF NOT EXISTS idx_sa_wb_cmt_post ON sa_wb_comments (note_id);
    CREATE TABLE IF NOT EXISTS sa_xhs_notes (
        note_id        VARCHAR(64) PRIMARY KEY,
        ntype          VARCHAR(16) NOT NULL DEFAULT '',
        title          TEXT NOT NULL DEFAULT '',
        note_desc      TEXT NOT NULL DEFAULT '',
        nickname       VARCHAR(128) NOT NULL DEFAULT '',
        pub_ts         TIMESTAMPTZ,
        stats          JSONB NOT NULL DEFAULT '{}'::jsonb,
        note_url       TEXT NOT NULL DEFAULT '',
        source_keyword VARCHAR(128) NOT NULL DEFAULT '',
        tag_list       TEXT NOT NULL DEFAULT '',
        is_read        BOOLEAN NOT NULL DEFAULT FALSE,
        fetched_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_xhs_comments (
        comment_id        VARCHAR(128) PRIMARY KEY,
        note_id           VARCHAR(64) NOT NULL DEFAULT '',
        content           TEXT NOT NULL DEFAULT '',
        author            VARCHAR(128) NOT NULL DEFAULT '',
        pub_ts            TIMESTAMPTZ,
        like_count        INTEGER NOT NULL DEFAULT 0,
        parent_comment_id VARCHAR(128) NOT NULL DEFAULT '',
        fetched_at        TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_xhs_note_pub ON sa_xhs_notes (pub_ts DESC);
    CREATE INDEX IF NOT EXISTS idx_sa_xhs_note_kw ON sa_xhs_notes (source_keyword);
    CREATE INDEX IF NOT EXISTS idx_sa_xhs_cmt_note ON sa_xhs_comments (note_id);
    -- 提款计划：某日期前要从账户提取多少现金；提款流水累计记进度。
    -- notified 记录已推送过的里程碑键（ready/d10/d5/d1/deadline），防重复轰炸
    CREATE TABLE IF NOT EXISTS sa_withdrawal_plans (
        id            BIGSERIAL PRIMARY KEY,
        target_date   DATE NOT NULL,
        target_amount NUMERIC(14,2) NOT NULL CHECK (target_amount > 0),
        note          VARCHAR(255) NOT NULL DEFAULT '',
        status        VARCHAR(8) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done')),
        notified      JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE TABLE IF NOT EXISTS sa_withdrawals (
        id          BIGSERIAL PRIMARY KEY,
        plan_id     BIGINT NOT NULL REFERENCES sa_withdrawal_plans(id) ON DELETE CASCADE,
        wd_date     DATE NOT NULL,
        amount      NUMERIC(14,2) NOT NULL CHECK (amount > 0),
        note        VARCHAR(255) NOT NULL DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_withdrawals_plan ON sa_withdrawals (plan_id);
    -- 整仓级策略关联：直接给持仓（代码粒度）挂策略，不必逐笔买入引用
    CREATE TABLE IF NOT EXISTS sa_position_strategies (
        id            BIGSERIAL PRIMARY KEY,
        code          VARCHAR(8) NOT NULL,
        strategy_id   BIGINT NOT NULL,
        triggered_at  TIMESTAMPTZ,
        peak_price    NUMERIC(12,4),
        ladder_step   INTEGER NOT NULL DEFAULT 0,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (code, strategy_id)
    );
    -- ============ 模拟盘策略对照（2026-09-29）============
    -- 目的：模拟盘的一个重要作用是**探索策略**。同一笔模拟买入并行挂多个策略，
    -- 各自只记「影子卖出」而**不动真仓**，跑到最后对比谁赚得多。
    -- 为什么必须影子而不是真卖：真卖一次只能跑一套策略，就没法对照了；
    -- 影子模式下「策略卖」与「LLM 自己判卖」也能同台比较。
    -- 触发判定复用 app._eval_strategy（与真实持仓同一套语义）。
    CREATE TABLE IF NOT EXISTS sa_paper_strategy_bindings (
        id           BIGSERIAL PRIMARY KEY,
        strategy_id  BIGINT      NOT NULL REFERENCES sa_strategies(id) ON DELETE CASCADE,
        code         VARCHAR(8)  NOT NULL,
        enabled      BOOLEAN     NOT NULL DEFAULT TRUE,
        -- 影子仓的成本与股数。有实盘模拟持仓时每轮刷新成该持仓的加权成本；
        -- 实盘持仓被 LLM 平掉后**冻结**在此（frozen_at），策略继续跟踪这只虚拟持仓 ——
        -- 否则「LLM 隔夜就止损 vs 止盈策略会拿到什么」这个最有价值的对照会中途消失。
        base_cost    NUMERIC(12,4),
        base_shares  INTEGER,
        -- 影子仓的建仓日。冻结后模拟持仓已经消失、entry_date 取不到，
        -- 但 time_stop 只看「拿了多久」，所以这个日期必须存在绑定行上，
        -- 否则最该对照的影子仓恰恰对时间止盈是瞎的。
        base_entry_date DATE,
        frozen_at    TIMESTAMPTZ,
        -- 移动止盈/回撤止盈的峰值基准；随行情单调抬升
        peak_price   NUMERIC(12,4),
        -- 分批止盈已到第几档
        ladder_step  INTEGER     NOT NULL DEFAULT 0,
        -- 策略终结（触发最后一档 / 固定止盈 / 止损等一次性策略触发后置位）
        triggered_at TIMESTAMPTZ,
        note         TEXT        NOT NULL DEFAULT '',
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (strategy_id, code)
    );
    CREATE INDEX IF NOT EXISTS idx_sa_paper_sb_open
        ON sa_paper_strategy_bindings (enabled, triggered_at, code);
    -- 建仓日是后补的列（2026-09-29 扩策略维度时加）：CREATE TABLE IF NOT EXISTS
    -- 不会给已存在的表补列，必须显式 ALTER，否则老库直接报 column does not exist。
    ALTER TABLE sa_paper_strategy_bindings
        ADD COLUMN IF NOT EXISTS base_entry_date DATE;

    -- ============ 全市场名册 + 新股挖掘（2026-09-29）============
    -- 为什么必须有名册：系统的新闻是**按自选股关键词**抓的，实测 sa_news 10066 行里
    -- 出现的代码 100% 都在自选股里 —— 靠现有新闻永远发现不了新股票。
    -- 要挖「你还没关注的票」，先得有一份「公司全称 -> 代码」字典。
    CREATE TABLE IF NOT EXISTS sa_stock_roster (
        code      VARCHAR(8) PRIMARY KEY,
        name      VARCHAR(64)  NOT NULL DEFAULT '',
        full_name VARCHAR(128) NOT NULL DEFAULT '',
        list_date DATE,                    -- 上市日期：判定新股/次新股靠它，不靠 N 前缀
        industry  VARCHAR(64)  NOT NULL DEFAULT '',
        market    VARCHAR(64)  NOT NULL DEFAULT '',
        first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
        -- 本次刷新没出现（退市/停牌）。**不删**，否则「昨天还在名册里」这个判断失效
        stale     BOOLEAN     NOT NULL DEFAULT FALSE
    );
    CREATE INDEX IF NOT EXISTS idx_sa_roster_list_date
        ON sa_stock_roster (list_date DESC);
    CREATE INDEX IF NOT EXISTS idx_sa_roster_name
        ON sa_stock_roster (name);

    CREATE TABLE IF NOT EXISTS sa_stock_roster_meta (
        id            INT PRIMARY KEY DEFAULT 1,
        fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        got           INTEGER     NOT NULL DEFAULT 0,
        pages         INTEGER     NOT NULL DEFAULT 0,
        declared_count INTEGER    NOT NULL DEFAULT 0,
        meta          JSONB       NOT NULL DEFAULT '{}'::jsonb
    );

    -- 候选池。**status 决定它还会不会再来**：
    --   new=待审  promoted=已进自选  dismissed=用户忽略（永久不再出现）
    CREATE TABLE IF NOT EXISTS sa_discover_candidates (
        code        VARCHAR(8) PRIMARY KEY,
        name        VARCHAR(64)  NOT NULL DEFAULT '',
        industry    VARCHAR(64)  NOT NULL DEFAULT '',
        list_date   DATE,
        listed_days INTEGER,
        score       NUMERIC(8,2) NOT NULL DEFAULT 0,
        n_sources   INTEGER      NOT NULL DEFAULT 0,
        sources     JSONB        NOT NULL DEFAULT '[]'::jsonb,
        evidence    JSONB        NOT NULL DEFAULT '[]'::jsonb,  -- 原文片段+来源+链接
        is_new      BOOLEAN      NOT NULL DEFAULT FALSE,
        is_sub_new  BOOLEAN      NOT NULL DEFAULT FALSE,
        pct         NUMERIC(8,4),
        status      VARCHAR(16)  NOT NULL DEFAULT 'new',
        note        TEXT         NOT NULL DEFAULT '',
        first_seen  TIMESTAMPTZ  NOT NULL DEFAULT now(),
        last_seen   TIMESTAMPTZ  NOT NULL DEFAULT now(),
        decided_at  TIMESTAMPTZ
    );
    CREATE INDEX IF NOT EXISTS idx_sa_disc_status_score
        ON sa_discover_candidates (status, score DESC);

    -- 影子卖出记录：策略认为「该卖了」的时刻与价格，**不产生任何真实成交**
    CREATE TABLE IF NOT EXISTS sa_paper_strategy_exits (
        id           BIGSERIAL PRIMARY KEY,
        binding_id   BIGINT      NOT NULL REFERENCES sa_paper_strategy_bindings(id) ON DELETE CASCADE,
        strategy_id  BIGINT      NOT NULL,
        code         VARCHAR(8)  NOT NULL,
        exit_date    TIMESTAMP   NOT NULL,
        exit_slot    VARCHAR(8)  NOT NULL DEFAULT '',
        price        NUMERIC(12,4)   NOT NULL,
        base_cost    NUMERIC(12,4)   NOT NULL,
        shares       INTEGER         NOT NULL DEFAULT 0,
        ratio        NUMERIC(6,4)    NOT NULL DEFAULT 1,
        pnl_pct      NUMERIC(10,6)   NOT NULL DEFAULT 0,
        pnl_amount   NUMERIC(14,2)   NOT NULL DEFAULT 0,
        reason       TEXT        NOT NULL DEFAULT '',
        created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_paper_se_code
        ON sa_paper_strategy_exits (code, exit_date DESC);
    CREATE INDEX IF NOT EXISTS idx_sa_paper_se_bind
        ON sa_paper_strategy_exits (binding_id, exit_date DESC);
    -- 财经日历手动事件（FOMC/CPI 等非规则日期；规则事件由 econ_calendar 本地生成）
    CREATE TABLE IF NOT EXISTS sa_calendar_events (
        id          BIGSERIAL PRIMARY KEY,
        event_date  DATE NOT NULL,
        time_hint   VARCHAR(16) NOT NULL DEFAULT '',
        title       VARCHAR(128) NOT NULL,
        note        VARCHAR(255) NOT NULL DEFAULT '',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_calendar_date ON sa_calendar_events (event_date);
    -- LLM 提款建议：一个计划多条历史（每次生成插一行，页面取最新）
    CREATE TABLE IF NOT EXISTS sa_plan_advice (
        id         BIGSERIAL PRIMARY KEY,
        plan_id    BIGINT NOT NULL REFERENCES sa_withdrawal_plans(id) ON DELETE CASCADE,
        content    TEXT NOT NULL,
        model      VARCHAR(64) NOT NULL DEFAULT '',
        auto       BOOLEAN NOT NULL DEFAULT FALSE,   -- 自动（盘后）/手动生成
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_plan_advice_plan ON sa_plan_advice (plan_id, created_at DESC);
    -- 模拟交易（Paper Trading）：LLM 决策 → 收盘价成交 → 5 交易日结算 → 反思沉淀（paper_trading.py）
    -- 账户单行表（id 恒为 1；reset 即清空三张业务表后重插）
    CREATE TABLE IF NOT EXISTS sa_paper_account (
        id             INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
        initial_cash   NUMERIC(14,2) NOT NULL,
        cash           NUMERIC(14,2) NOT NULL,
        total_value    NUMERIC(14,2),
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    -- 决策日志 = 成交流水（每行既是成交也是可复盘决策；持仓由流水推导，不建持仓表）
    CREATE TABLE IF NOT EXISTS sa_paper_trades (
        id            BIGSERIAL PRIMARY KEY,
        code          VARCHAR(8) NOT NULL,
        name          VARCHAR(64) NOT NULL DEFAULT '',
        trade_date    TIMESTAMP NOT NULL,           -- 2026-11-20 起带成交时刻
        side          VARCHAR(8) NOT NULL CHECK (side IN ('buy','sell','hold')),
        shares        INTEGER NOT NULL DEFAULT 0,
        price         NUMERIC(12,4),
        value         NUMERIC(14,2),
        confidence    SMALLINT,
        stop_loss_pct NUMERIC(6,2),
        reasoning     TEXT NOT NULL DEFAULT '',
        report        TEXT NOT NULL DEFAULT '',
        decision_raw  JSONB NOT NULL DEFAULT '{}'::jsonb,
        status        VARCHAR(10) NOT NULL DEFAULT 'open'
                      CHECK (status IN ('open','resolved','skipped')),
        auto_closed   BOOLEAN NOT NULL DEFAULT FALSE,
        settle_date   TIMESTAMP,                    -- 2026-11-20 起带结算时刻
        settle_price  NUMERIC(12,4),
        raw_return    NUMERIC(10,6),
        alpha_return  NUMERIC(10,6),
        benchmark     VARCHAR(12),
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (trade_date, code, side)
    );
    CREATE INDEX IF NOT EXISTS idx_sa_paper_trades_status ON sa_paper_trades (status);
    -- 经验库（Reflector 产物；code='' 为全局蒸馏规则；resolved_at 是 point-in-time 注入键）
    CREATE TABLE IF NOT EXISTS sa_paper_reflections (
        id              BIGSERIAL PRIMARY KEY,
        trade_id        BIGINT NOT NULL UNIQUE,
        code            VARCHAR(8) NOT NULL DEFAULT '',
        action          VARCHAR(8) NOT NULL,
        decision_digest TEXT NOT NULL DEFAULT '',
        raw_return      NUMERIC(10,6) NOT NULL DEFAULT 0,
        alpha_return    NUMERIC(10,6) NOT NULL DEFAULT 0,
        holding_days    SMALLINT NOT NULL DEFAULT 5,
        benchmark       VARCHAR(12) NOT NULL DEFAULT '',
        lesson          TEXT NOT NULL,
        resolved_at     DATE NOT NULL,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    CREATE INDEX IF NOT EXISTS idx_sa_paper_reflections_code_time
        ON sa_paper_reflections (code, created_at DESC);
    -- status 语义（2026-09-28 修正）：这个字段原本同时承担「交易生命周期」和
    -- 「本轮决策结果」两件事，于是 side='hold'（判了但没动手、shares=0、根本没
    -- 持仓）的行也被写成 'open'，页面显示成「持有中」，和旁边的「观望」自相矛盾
    -- （实测 335 行里有 308 行是这种）。现在拆开：
    --   none     = 无仓位，仅决策记录（hold）
    --   skipped  = 想动但没成交（钱不够 / 被 T+1 拦 / 持仓已满）
    --   open     = 持有中（buy/sell 成交且未平仓）
    --   resolved = 已结算（含到期平仓写入的反向行）
    --   closed   = 已卖出平仓（2026-09-29 补）。此前卖出只插 sell 行，buy 仍挂
    --             'open'，于是止损/T+0 卖出后被平掉的买入会被 settle_and_reflect
    --             当成未平仓再结一次，_close_trade 里重复 cash += value - fee。
    ALTER TABLE sa_paper_trades DROP CONSTRAINT IF EXISTS sa_paper_trades_status_check;
    ALTER TABLE sa_paper_trades ADD CONSTRAINT sa_paper_trades_status_check
        CHECK (status IN ('open','resolved','skipped','none','closed'));
    UPDATE sa_paper_trades SET status = 'none'
        WHERE side = 'hold' AND status = 'open' AND COALESCE(shares,0) = 0;
    -- 每日资产快照（收益曲线数据源）
    CREATE TABLE IF NOT EXISTS sa_paper_equity (
        snap_date     DATE PRIMARY KEY,
        cash          NUMERIC(14,2) NOT NULL,
        market_value  NUMERIC(14,2) NOT NULL,
        total         NUMERIC(14,2) NOT NULL,
        daily_return  NUMERIC(10,6)
    );
    -- 盘中每 30 分钟一轮的决策周期台账（原来只有盘后单点，没有过程可查）
    CREATE TABLE IF NOT EXISTS sa_paper_cycles (
        id          BIGSERIAL PRIMARY KEY,
        trade_date  TIMESTAMP NOT NULL,           -- 2026-11-20 起由 date+slot 确定性推导
        slot        VARCHAR(16) NOT NULL,         -- 'HH:MM'，做 T 时可带子序号 '10:30#2'
        kind        VARCHAR(12) NOT NULL DEFAULT 'intraday',  -- intraday|catchup|manual
        trigger     VARCHAR(16) NOT NULL DEFAULT '',        -- 触发原因（stoploss/interval…）
        planned     INTEGER NOT NULL DEFAULT 0,   -- 计划判断的标的数
        acted       INTEGER NOT NULL DEFAULT 0,   -- 实际成交数
        skipped     INTEGER NOT NULL DEFAULT 0,   -- 已判但未成交（观望/仓位不足）
        holds       INTEGER NOT NULL DEFAULT 0,   -- 观望
        elapsed_ms  INTEGER NOT NULL DEFAULT 0,
        error       TEXT NOT NULL DEFAULT '',
        note        TEXT NOT NULL DEFAULT '',   -- 运行中进度（已判 X/Y，最后 code）
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (trade_date, slot)
    );
    -- 盘中多轮决策：唯一键从 (trade_date,code,side) 放宽为 (trade_date,slot,code,side)，
    -- 否则同一只票当天第二轮就会被唯一约束挡掉（09-24 已踩过同类坑）。
    -- slot 缺省 '' 兼容历史单点决策的老行。
    ALTER TABLE sa_paper_trades ADD COLUMN IF NOT EXISTS slot VARCHAR(8) NOT NULL DEFAULT '';
    -- 交易费用：不扣的话「总资产涨幅」会系统性高于真实可实现收益（双边+最低5元，
    -- 小额高频下偏差被放大）。2026-09-28 加，历史行 fee_total=0。
    ALTER TABLE sa_paper_trades ADD COLUMN IF NOT EXISTS fee_total NUMERIC(12,4) NOT NULL DEFAULT 0;
    ALTER TABLE sa_paper_trades ADD COLUMN IF NOT EXISTS fee_detail JSONB NOT NULL DEFAULT '{}'::jsonb;
    -- 注意：建表里的 UNIQUE(...) 生成的是**约束**不是裸索引，必须用 DROP CONSTRAINT，
    -- 用 DROP INDEX 会报 DependentObjectsStillExist（PG 里约束底层就是那个索引）。
    ALTER TABLE sa_paper_trades
        DROP CONSTRAINT IF EXISTS sa_paper_trades_trade_date_code_side_key;
    DROP INDEX IF EXISTS sa_paper_trades_trade_date_code_side_key;
    CREATE UNIQUE INDEX IF NOT EXISTS sa_paper_trades_trade_date_slot_code_side_key
        ON sa_paper_trades (trade_date, slot, code, side);
    CREATE INDEX IF NOT EXISTS idx_sa_paper_trades_slot
        ON sa_paper_trades (trade_date, slot);
    -- slot 扩宽到 16（2026-10-11，做 T 的前提）。
    -- 做 T 要「同一天同一分钟对同一代码做两次操作」（如 10:30 卖机动仓、
    -- 10:30:30 买回），VARCHAR(8) 放不下子序号，且唯一索引会把这两次判成同一笔。
    -- 扩宽是 PG 里最便宜的 ALTER（不重写表、不加锁排他），历史值最长 7 字符
    -- （'10:30-m'），全部兼容，不需要回填。
    -- 子序号格式：`HH:MM#N`（N 从 1 起），见 paper_trading.make_slot()。
    ALTER TABLE sa_paper_trades
        ALTER COLUMN slot TYPE VARCHAR(16);
    ALTER TABLE sa_paper_cycles
        ALTER COLUMN slot TYPE VARCHAR(16);
    -- note 列（2026-10-14，用户批准）。可空 + 有默认值，纯追加，
    -- 现有消费者（/api/paper/cycles、页面表格）不受影响。
    -- 为什么需要：一轮 43 只串行要几小时，而台账原本只在整轮结束的 finally 里写，
    -- 于是「今日各轮记录」进行中永远是空的（用户报的现象）。
    ALTER TABLE sa_paper_cycles
        ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT '';
    -- 板块轮动快照（建表 DDL 以 sector.py 的 SNAPSHOT_TABLE_DDL 为准，那里也幂等）
    """
    # ---- 追加：量化策略库 / 本地行情 / 回测的建表（schema_strategy_lib.sql）----
    # 用 `+=` 而不是把 SQL 塞进上面那个三引号里，也不是 `%`-格式化：
    #   1) 上面那个大字符串的注释里有大量 `%`，改成 %-格式化要全部转义成 %%，
    #      几百处注释漏一个就崩；
    #   2) `+=` 完全不碰原字符串，零转义风险。
    # 别再写成字符串内部的 `+ (STRATEGY_LIB_DDL or '')`：那行会落在闭合引号
    # 之外成为独立语句，被下面的 split(";") 当成一条 SQL 执行 ->
    # `syntax error at or near "+"`，init_db 整体失败、8 张表一张都没建。
    # 顺带：防重复爬取靠 sa_crawl_queue.url_hash 唯一键，不是「先查再插」
    #（那是竞态：两个进程同时插都会成功）。
    ddl += STRATEGY_LIB_DDL
    # 自进化层（2026-10-12 新增，借鉴 AetherLabsAI/RSIAgent）：
    # sa_evo_focus（Curriculum 选的「下一轮练什么」）+ sa_evo_rules
    # （带 supports/refutes 计数的规则，可被证伪后退役）。
    # 同样用 `+=` 而不是字符串内插，避免 DDL 里的分号把语句拆断。
    try:
        import self_evolution as _evo_mod
        ddl += _evo_mod.DDL
    except Exception as exc:
        print(f"[init_db] 自进化层 DDL 跳过: {exc}", flush=True)
    # 机构信号层（2026-10-12 新增，用户要求「机构看多看空/机构与社保持仓变化/
    # 被挪出重要指数」参与决策）：sa_analyst_rating / sa_holder_inst /
    # sa_index_cons / sa_index_cons_change。同样用 `+=`。
    try:
        import institution_signals as _inst_mod
        ddl += _inst_mod.DDL
    except Exception as exc:
        print(f"[init_db] 机构信号 DDL 跳过: {exc}", flush=True)
    # 核心宽基 ETF 资金流 + 全球利率（2026-10-17 新增）：
    # sa_etf_flows（15 只宽基 ETF 的份额/净值）+ sa_macro_rates_global
    # （FRED 6 序列）。同样用 `+=`（理由同上：DDL 里带分号/注释）。
    # 两个模块自己的 sync 也会惰性建表，这里是让新库一次带全。
    try:
        import etf_flows as _ef_mod
        ddl += _ef_mod.DDL
    except Exception as exc:
        print(f"[init_db] ETF 资金流 DDL 跳过: {exc}", flush=True)
    try:
        ddl += macro_rates.GLOBAL_DDL
    except Exception as exc:
        print(f"[init_db] 全球利率 DDL 跳过: {exc}", flush=True)
    # 做T判断日志（2026-10-18，用户要求「每次判断落库，方便看为什么其他票不做」）：
    # sa_t_advisory_log，t_trading.py 自带 DDL（幂等）。
    try:
        import t_trading as _tt_mod
        ddl += _tt_mod.DDL
    except Exception as exc:
        print(f"[init_db] 做T判断日志 DDL 跳过: {exc}", flush=True)
    # 事件影响面（2026-12-27 加）：一条事件对哪些标的利好/利空 + 依据 + 期限。
    # 原来方向只能写进 note 字符串，查不了也聚合不了；sa_news.sentiment 是新闻级
    # 单值，表达不了「同一条新闻对不同标的两个方向」。
    try:
        import econ_calendar as _ec_mod
        ddl += _ec_mod.IMPACTS_DDL
    except Exception as exc:
        print(f"[init_db] 事件影响面 DDL 跳过: {exc}", flush=True)
    # 网页对话留档（2026-11-08 用户裁决：与微信侧只共用 agent 与数据，
    # session 以 `web:` 前缀隔离；历史表只服务页面回看）：
    # sa_chat_messages，web_chat.py 自带 DDL（幂等）。
    try:
        ddl += web_chat.DDL
    except Exception as exc:
        print(f"[init_db] 网页对话 DDL 跳过: {exc}", flush=True)
    # 盈亏日历（2026-11-22 用户裁决「落库 + 调整交易记录触发重算」）：
    # sa_daily_pnl（日行）+ sa_daily_pnl_month（月 meta），
    # daily_pnl.py 自带 DDL（幂等）；交易/流水/锚点 9 个写入端点挂 invalidate。
    try:
        ddl += daily_pnl.DDL
    except Exception as exc:
        print(f"[init_db] 盈亏日历 DDL 跳过: {exc}", flush=True)
    # 人工交易理由 + 理由蒸馏（2026-12-15）：sa_trades 加 reason 列、新建 sa_trade_lessons。
    # ⚠️ 改 schema 需用户授权：本次已获用户明确同意（他要「每条交易记录加一条人工交易理由」）。
    try:
        ddl += trade_reason.DDL
    except Exception as exc:
        print(f"[init_db] 交易理由 DDL 跳过: {exc}", flush=True)
    # 价格监控（2026-12-24 用户裁决「机器人回答能不能买时，把价格条件挂成定时任务」）：
    # sa_price_watch —— 只记「条件 + 状态」，不产生任何成交。price_watch.py 自带 DDL（幂等）。
    try:
        ddl += price_watch.DDL
    except Exception as exc:
        print(f"[init_db] 价格监控 DDL 跳过: {exc}", flush=True)
    # 清仓接回监控（2026-12-27 用户裁决「止损清空后跌到位要提醒我接回去」）：
    # sa_reentry_watch —— 止损清空且亏大钱的票，自动立一条「跌到位接回」的监控。
    # 只记「条件 + 状态」，不产生任何成交。reentry_watch.py 自带 DDL（幂等）。
    try:
        ddl += reentry_watch.DDL
    except Exception as exc:
        print(f"[init_db] 清仓接回监控 DDL 跳过: {exc}", flush=True)
    # 港股估值日序列（2026-12-27）：超跌判定的第三维「自身估值」要跟
    # **自己的历史**比分位，没有日快照就永远算不出来。
    try:
        ddl += oversold.DDL
    except Exception as exc:
        print(f"[init_db] 港股估值表 DDL 跳过: {exc}", flush=True)
    # 选股建议留痕 + 事后评估（2026-12-28，用户「按照自闭环补充一下」）：
    # sa_picker_advice（每天的 buy/watch/avoid 原样落盘）+ sa_picker_outcome（T+N 结果）。
    # 没有建议留痕就永远算不出「建议胜率」，也回答不了「哪个分项真的有用」。
    try:
        ddl += picker_advice.DDL
    except Exception as exc:
        print(f"[init_db] 选股建议留痕 DDL 跳过: {exc}", flush=True)
    # 微信延迟出站队列（2026-12-26）：出站被服务端收回时先排队，不丢消息。
    try:
        ddl += wx_outbox.DDL
    except Exception as exc:
        print(f"[init_db] 微信延迟队列 DDL 跳过: {exc}", flush=True)
    # 财报排期落库（2026-12-14 用户裁决「应该落数据库，不要只是缓存」）：
    # sa_earnings_events(每条排期) + sa_earnings_map(板块映射) +
    # sa_earnings_state(单行元信息)；earnings_sync.py 自带 DDL（幂等）。
    # ⚠️ 2026-12-16 补回：12-15 合并到仓库时这段被丢掉 ⇒ 新建库不再建这三张表。
    try:
        ddl += earnings_sync.DDL
    except Exception as exc:
        print(f"[init_db] 财报排期落库 DDL 跳过: {exc}", flush=True)
    # 分钟级蜡烛K线（2026-11-23 用户裁决「必须经 101 取数、获取过的落库」）：
    # sa_kline_minute，kline_candle.py 自带 DDL（幂等）；新浪源经 101，
    # 历史日期库命中即回、当天重拉覆盖。
    try:
        ddl += kline_candle.DDL
    except Exception as exc:
        print(f"[init_db] 分钟K线 DDL 跳过: {exc}", flush=True)
    # 每日总资产的盘中极值（2026-12-17 用户「每日总资产（折人民币）加上一个盘中最高最低」）：
    # sa_intraday_range，逐日盘中最高/最低总资产；intraday_range.py 自带 DDL（幂等）。
    # 只新增一张表，不动任何已有表/列。
    try:
        ddl += intraday_range.DDL
    except Exception as exc:
        print(f"[init_db] 盘中极值 DDL 跳过: {exc}", flush=True)
    # 需求池（2026-12-10 用户需求「新增一张需求表，nanobot 记录对项目的不满，    # 人回家后拉取迭代」）：sa_demands；demands.py 自带 DDL（幂等）。
    try:
        ddl += demands.DDL
    except Exception as exc:
        print(f"[init_db] 需求池 DDL 跳过: {exc}", flush=True)
    # 需求 id=10（2026-12-20）：股东户数 + 十大股东明细落库，筹码修正层的输入。
    # 只新增两张表，不动任何已有表/列。
    try:
        ddl += holder_data.DDL
    except Exception as exc:
        print(f"[init_db] 股东研究 DDL 跳过: {exc}", flush=True)
    # 需求 id=13（2026-12-20）：公司收入/PS 口径落库（人工与新闻口径的锚定原料）。
    # 只新增一张表，不动任何已有表/列。
    try:
        ddl += company_valuation.DDL
    except Exception as exc:
        print(f"[init_db] 公司基本面 DDL 跳过: {exc}", flush=True)
    # 实盘快照落库（2026-11-23 用户裁决「所有快照都落库」）：sa_trade_snapshots,
    # 一基准日一行 + payload JSONB；trade_snapshot.py 自带 DDL（幂等）。
    try:
        ddl += trade_snapshot.DDL
    except Exception as exc:
        print(f"[init_db] 快照落库 DDL 跳过: {exc}", flush=True)
    # 侧车落库（2026-11-30 用户要求「资金流水/持仓锚点/锚定配置落 101 数据库」）：
    # sa_account_anchors(单行) + sa_broker_cash_flows(每笔) +
    # sa_watch_anchor_targets/bindings；各模块自带 DDL（幂等）。
    for _mod_name, _mod in (("持仓锚点", account_anchors),
                            ("银证转账", broker_cash),
                            ("锚定配置", watch_anchor)):
        try:
            ddl += _mod.DDL
        except Exception as exc:
            print(f"[init_db] {_mod_name}落库 DDL 跳过: {exc}", flush=True)
    # 上线自检台账（2026-12-15）：sa_selfcheck_runs，selfcheck.py 自带 DDL（幂等）。
    # 落库的意义：自检结果有历史可查 —— 部署门禁只是「上线那一刻有没有 blocker」，
    # 而「今天上午那次做T引擎到底跑没跑」要看这张表的逐条记录。
    try:
        ddl += selfcheck.DDL
    except Exception as exc:
        print(f"[init_db] 自检 DDL 跳过: {exc}", flush=True)
    last_exc: Exception | None = None
    _conn_fail = 0  # 连接级失败计数（跨语句累计；连接级熔断判定见下方循环）
    # 旧版 sa_strategies 是「按股票建行」的，列结构与现在完全不同，
    # CREATE TABLE IF NOT EXISTS 修不了它，只能重建。只在确实是旧结构时动手。
    try:
        _drop_legacy_strategies()
    except Exception as exc:
        print(f"[init_db] 旧策略表迁移跳过: {exc}", flush=True)
    if _IS_REPLICA:
        # 只读调试实例不碰 schema：与主力实例同时启动时，ALTER TABLE 的
        # ACCESS EXCLUSIVE 锁会互相等死（且被强杀的实例会留下 idle in
        # transaction 持锁，把整库堵死 → 已启动的实例表现为「端口在监听但
        # 所有请求超时」）。schema 由 primary 建，replica 只读。
        print("[init_db] replica 实例：跳过 DDL（schema 由 primary 负责）", flush=True)
        return
    for stmt in [s.strip() for s in ddl.split(";") if s.strip()]:
        # 逐行剥掉注释，不管注释在段首还是段中。
        # 2026-09-29 修：原来只在 `stmt.startswith("--")` 时才剥，而 ddl 是用
        # `split(";")` 拆的，所以任何**夹在两条语句之间**的注释都会和后面的
        # 语句粘成同一段，段首不是 -- 就整段不剥，psycopg2 直接报
        # `syntax error at or near "#"`，init_db 整体失败、服务起不来。
        # （2026-09-29 加 sa_watchlist.social_keys 时踩到：注释写在
        #  keywords_neg 那条 ALTER 之后、新 ALTER 之前。）
        # 逐行剥还顺带修好了字符串字面量里含 ';' 的老问题（拆出来是半条 SQL，
        # 那种本来也执行不了，只是以前靠 startswith 恰好没被暴露）。
        stmt = "\n".join(l for l in stmt.splitlines()
                         if not l.strip().startswith("--"))
        stmt = stmt.strip()
        if not stmt:
            continue
        # 2026-10-17：云库整机掉线时每条 DDL 3 次 × 45s 超时，几百条 DDL 磨数小时、
        # 端口永远起不来。连续 8 条都是**连接级**失败断定库不可达，熔断跳过其余
        # DDL（DDL 幂等，库恢复后下次启动自动补建）。非连接错误不计数、不熔断。
        ok = False
        for attempt in range(3):
            try:
                with get_conn() as conn, conn.cursor() as cur:
                    # 2026-12-27：DDL 等锁最多 20 秒，拿不到就放弃这一条。
                    # 为什么必须有：init_db 是**模块级**执行的，只要有一条
                    # ALTER 撞上别人持有的锁（哪怕只有一个 idle in transaction
                    # 的僵尸会话），端口就永远起不来，整套服务下线。
                    # 2026-12-27 实测事故：估值刷新脚本读完库不提交就去抓网络，
                    # 连接 idle in transaction 持着 sa_reentry_watch 的锁，
                    # 把这条 ALTER 堵了 10 分钟以上，18686 拒连。
                    # 丢一条 DDL 是安全的（幂等，下次启动补建）；端口起不来不安全。
                    cur.execute("SET lock_timeout TO '20s'")
                    cur.execute(stmt)
                ok = True
                _conn_fail = 0
                break
            except psycopg2.errors.LockNotAvailable as exc:
                # 等锁超时：跳过这条 DDL，继续下一条。不算连接级失败。
                print("[init_db] 等锁超时，跳过该条 DDL: "
                      + " ".join(stmt.split())[:60], flush=True)
                last_exc = exc
                break
            except psycopg2.errors.DuplicateObject:
                # 并发启动时才会出现：server 进程和一个临时脚本同时 init_db()，
                # 而 `DROP CONSTRAINT IF EXISTS` 与 `ADD CONSTRAINT` 分属两个事务，
                # 交叉执行就是 A 加完、B 再加一次 → DuplicateObject。
                # （2026-10-05 实测撞过：DuplicateObject 是 ProgrammingError，
                #  不在下面那个 except 里，会一路冒泡把 import app 打挂。）
                # 这里整段 ddl 的语义就是幂等建表 —— CREATE/DROP 都带 IF NOT/IF
                #  EXISTS，「约束已存在」正是想要的结果，直接算成功。
                ok = True
                _conn_fail = 0
                break
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
                last_exc = exc
                print(f"[init_db] stmt failed (attempt {attempt + 1}): "
                      f"{' '.join(stmt.split())[:60]}...: {exc}", flush=True)
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        if ok:
            continue
        print(f"[init_db] giving up on stmt: {' '.join(stmt.split())[:60]}...",
              flush=True)
        if "connection" in str(last_exc or "") or "server" in str(last_exc or ""):
            _conn_fail += 1
            if _conn_fail >= 8:
                print(f"[init_db] 连续 {_conn_fail} 条连接级失败，判定云库不可达，"
                      "跳过余下 DDL（库恢复后重启自动补建）", flush=True)
                break
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SET lock_timeout TO '20s'")
            _alter_column_widths(cur)
        _migrate_json_if_any()
        _migrate_ts_columns()
        # 事件日历表（2026-12-28）：模型「发布/开源/权重可下载/仓库上线」事件，
        # 每条带**原链接**与**页面上的原发稿时刻**（用户要求「后面保留原链接」）。
        # 建表失败不阻断启动（幂等，下次启动补建）；每条 DDL 自己带 lock_timeout。
        try:
            if event_calendar is not None:
                with get_conn() as econn:
                    event_calendar.ensure_table(econn)
        except Exception as exc:
            print(f"[init_db] 事件日历建表失败（非致命）: {exc}", flush=True)
        # 预置三套止盈/止损策略（保守/标准/激进）。sa_strategies 原本是空的 ——
        # 策略系统建好了但一条策略都没定义过，不预置的话「探索策略」无从下手。
        # 注意必须另开连接：上面 _alter_column_widths 用的 with 块已关闭。
        try:
            with get_conn() as pconn:
                _added = paper_strategy.preset_strategies(pconn)
                pconn.commit()
            if _added:
                print(f"[init_db] 预置策略 {_added} 条", flush=True)
        except Exception as exc:
            print(f"[init_db] 预置策略失败（非致命）: {exc}", flush=True)
    except (psycopg2.OperationalError, psycopg2.InterfaceError,
            psycopg2.errors.LockNotAvailable) as exc:
        print(f"[init_db] post-DDL step failed (non-fatal): {exc}", flush=True)
    _init_analysis_learn_tables()
    return


# ---------------- 2026-11-20 全系统时间戳升级：DATE → TIMESTAMP 幂等迁移 ----------------
# 口径（用户裁决「日期列整体改时间戳」）：
#   sa_trades.trade_date        → 原日期 00:00:00（历史手工录入没记成交时刻，不编造）
#   sa_paper_trades.trade_date  → 原日期 + created_at 的上海墙钟时刻（= 决策实际产出时刻；
#                                 created_at 是 TIMESTAMPTZ 存 UTC，必须 AT TIME ZONE 换算，
#                                 直接取 ::time 会整体偏 8 小时）
#   sa_paper_trades.settle_date → 原日期 00:00:00（旧行按日K判定结算，没单记时刻）
#   sa_paper_cycles.trade_date  → 原日期 + slot('HH:MM') 时刻（确定性，保 ON CONFLICT 幂等）
#   sa_paper_strategy_exits.exit_date → 原日期 + exit_slot 时刻
# 幂等：information_schema 查到列已是 timestamp 就跳过；影子表 *_bak_20261120 只建一次。
# 迁移失败不阻断启动：新代码的 ::date 比较对 DATE 列同样成立，写入的完整时刻会被
# DATE 列静默截成日期（PG 容忍 'YYYY-MM-DD HH:MM:SS' 文本 → date），下次启动自动补迁移。
_TS_MIGRATIONS = (
    ("sa_trades", "trade_date", "trade_date::timestamp"),
    ("sa_paper_trades", "trade_date",
     "trade_date::timestamp + COALESCE((created_at AT TIME ZONE 'Asia/Shanghai')::time, time '00:00:00')"),
    ("sa_paper_trades", "settle_date", "settle_date::timestamp"),
    ("sa_paper_cycles", "trade_date",
     "trade_date::timestamp + COALESCE(CASE WHEN slot ~ '^\\d{1,2}:\\d{2}' "
     "THEN left(slot, 5)::time END, time '00:00:00')"),
    ("sa_paper_strategy_exits", "exit_date",
     "exit_date::timestamp + COALESCE(CASE WHEN exit_slot ~ '^\\d{1,2}:\\d{2}' "
     "THEN left(exit_slot, 5)::time END, time '00:00:00')"),
)


def _migrate_ts_columns() -> None:
    """DATE → TIMESTAMP 一次性迁移（2026-11-20），启动时执行、可重复跑。"""
    try:
        done = []
        with get_conn() as conn, conn.cursor() as cur:
            for table, col, using in _TS_MIGRATIONS:
                cur.execute("SELECT data_type FROM information_schema.columns "
                            "WHERE table_name = %s AND column_name = %s", (table, col))
                row = cur.fetchone()
                if not row or row[0] != "date":
                    continue
                bak = f"{table}_bak_20261120"
                cur.execute("SELECT to_regclass(%s)", (bak,))
                if not cur.fetchone()[0]:
                    cur.execute(f"CREATE TABLE {bak} AS SELECT * FROM {table}")
                cur.execute(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE timestamp "
                            f"USING {using}")
                done.append(f"{table}.{col}")
            conn.commit()
        if done:
            print(f"[ts-migrate] DATE→TIMESTAMP 完成: {', '.join(done)}", flush=True)
    except Exception as exc:                    # noqa: BLE001
        print(f"[ts-migrate] 迁移失败（非致命，下次启动重试）: {exc}", flush=True)


def _init_analysis_learn_tables() -> None:
    """建 `sa_analysis_techniques`。失败**绝不阻断启动**。

    这张表是「学习」的唯一持久化载体，但它是可选增强：建不出来只该功能缺失，
    不能让整个服务起不来（与上面其它 post-DDL step 同规格）。

    独立一轮而不是塞进主 ddl 字符串：主 ddl 是整块 `split(';')` 逐条执行的，
    这里要额外处理 CREATE INDEX 与「整体失败就整体放弃」的语义。
    """
    for stmt in [s.strip() for s in analysis_learn.DDL.split(";") if s.strip()]:
        stmt = "\n".join(l for l in stmt.splitlines()
                         if not l.strip().startswith("--")).strip()
        if not stmt:
            continue
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("SET lock_timeout TO '20s'")
                cur.execute(stmt)
            conn.commit()
        except Exception as exc:
            print(f"[init_db] 分析技法表 DDL 失败（跳过）: {exc}", flush=True)
            return


def _drop_legacy_strategies() -> None:
    """旧版 sa_strategies 按股票建行（列是 code/kind/target_pct…），与现结构不兼容。

    只在检测到「缺 kind 列」时才 DROP —— 这是一次性迁移，不能每次启动都跑：
    用户建的策略会被清空，而且现在 sa_paper_strategy_bindings 有外键依赖它，
    DROP 会直接让 init_db 抛 DependentObjectsStillExist、服务起不来。
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT to_regclass('sa_strategies')""")
        if not cur.fetchone()[0]:
            return
        cur.execute("""SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'sa_strategies' AND column_name = 'kind'""")
        if cur.fetchone():
            return                      # 已是现结构，不动
        cur.execute("SELECT count(*) FROM sa_strategies")
        n = cur.fetchone()[0]
        cur.execute("DROP TABLE IF EXISTS sa_strategies CASCADE")
    print(f"[init_db] 旧版策略表（{n} 行）已重建为模板表", flush=True)



def _alter_column_widths(cur):
    """旧表 code 列宽 6 -> 8（兼容港股 5 位代码），幂等。"""
    for table in ("sa_watchlist", "sa_holdings"):
        cur.execute(f"ALTER TABLE {table} ALTER COLUMN code TYPE VARCHAR(8)")
    cur.execute("ALTER TABLE sa_news ALTER COLUMN code TYPE VARCHAR(8)")


def _migrate_json_if_any():
    """旧版 JSON 存储的数据一次性迁入 PG（迁完改名留档，不重复导入）。"""
    items = [("watchlist.json", "sa_watchlist"), ("holdings.json", "sa_holdings")]
    for fname, table in items:
        path = DATA_DIR / fname
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, list) or not data:
            continue
        with get_conn() as conn, conn.cursor() as cur:
            for row in data:
                if table == "sa_watchlist":
                    cur.execute(
                        "INSERT INTO sa_watchlist (code, name, note) VALUES (%s,%s,%s) "
                        "ON CONFLICT (code) DO NOTHING",
                        (row.get("code"), row.get("name", ""), row.get("note", "")))
                else:
                    cur.execute(
                        "INSERT INTO sa_holdings (code, name, shares, cost, buy_date) "
                        "VALUES (%s,%s,%s,%s,NULLIF(%s,'')::date) ON CONFLICT (code) DO NOTHING",
                        (row.get("code"), row.get("name", ""), row.get("shares"),
                         row.get("cost"), row.get("buy_date", "")))
        path.rename(path.with_suffix(".json.migrated"))
        print(f"[migrate] {fname} -> {table} ({len(data)} rows)")


app = FastAPI(title="Stock Advisor", version="0.2.0")

# Skill 运行时（/api/skills）：外部项目一律走 skills/<name>/ 的 JSON 契约，
# 不 import 上游代码。增删 skill 后点「重新扫描」即可，不需要重启进程。
app.include_router(skill_api.router)

# 外部研究引擎（/api/integrations/vibe）：sidecar 走 REST，字段契约见
# integrations/contracts/vibe.json。sidecar 没起时只影响「研究」页，不影响本站。
app.include_router(integration_api.router)

# 因子桥（/api/factors）：把 Vibe registry 里验证过的算子算成每日暴露。
# 计算在 tools/factor_worker.py（Vibe venv 子进程），主应用不 import 上游。
app.include_router(factor_api.router)
factor_api.init(get_conn)

# 十项目接入矩阵（/api/projects）：只读探针，不写库、不触发交易。
# 上游挂掉只让矩阵变灰，不影响行情/持仓/通知。
app.include_router(project_api.router)

# ---------------- 行情（全部经 101 data_service，本机不直连任何行情源） ----------------
# 2026-10-22 用户裁决：本机对东财 push2his 的 HTTPS 被重置、腾讯旧 fqkline 全 501，
# 而 101 直连同样的源正常。所以行情 / 日K / 分时 / 汇率 / 美股统一由 101 的
# /quote /kline /intraday 代理，本机只做 HTTP 客户端。
# ⚠️ 刻意**不保留任何本地兜底** —— 有兜底就会在 101 故障时悄悄走另一条路，
# 两条路的字段口径不同，反而更难发现问题。


def _market_of(code: str) -> str:
    """按代码形态判市场：6 位=A股，5 位=港股，us 前缀=美股/美股指数。"""
    if re.fullmatch(r"us[A-Z.\-]{1,6}", code):
        return "us"
    return "hk" if re.fullmatch(r"\d{5}", code) else "a"


def _tx_symbol(code: str) -> str:
    """腾讯接口的证券符号：沪 sh / 深 sz / 港 hk，按代码形态与首位判断；
    美股/美股指数（us 前缀字母码）本身就是腾讯符号，原样透传。"""
    if re.fullmatch(r"us[A-Z.\-]{1,6}", code):
        return code
    if re.fullmatch(r"\d{5}", code):        # 港股 5 位
        return f"hk{code}"
    if code.startswith(("6", "9", "5")):    # A股沪市
        return f"sh{code}"
    return f"sz{code}"                      # A股深市


def _svc_get(path: str, params: dict, timeout: int = 60) -> dict:
    """101 data_service 的唯一出口（地址解析与 trust_env=False 都在 market_data）。"""
    import market_data
    return market_data.service_get(path, params, timeout)


_QUOTE_BATCH = 300      # 101 `/quote` 单次符号上限（data_service/market.py 里写死）


def fetch_quotes(codes: list[str]) -> dict[str, dict]:
    """批量抓取实时行情快照（经 101 `/quote`）。失败条目带 error 字段。

    市场分流在 101 侧完成（A股腾讯 / 港股新浪 / 港股市值补腾讯），本机不再
    区分市场、不缓存市值。返回条目字段与旧实现逐一对应。
    """
    result: dict[str, dict] = {}
    if not codes:
        return result
    syms = {c: _tx_symbol(c) for c in codes}
    uniq = list(dict.fromkeys(syms.values()))
    got: dict = {}
    # 101 `/quote` 单次最多 300 个符号（超了直接 400，整批行情全没）。自选/策略
    # 股票池可能远超 300，所以在这里分批；某一批失败只影响该批。
    for i in range(0, len(uniq), _QUOTE_BATCH):
        batch = uniq[i:i + _QUOTE_BATCH]
        try:
            payload = _svc_get(
                "/quote", {"symbols": ",".join(batch)}, timeout=30)
            got.update(payload.get("quotes") or {})
        except Exception as exc:        # 行情失败不影响 CRUD
            print(f"[quote] 101 行情失败（第 {i // _QUOTE_BATCH + 1} 批 "
                  f"{len(batch)} 个）: {exc}", flush=True)
    for c in codes:
        q = got.get(syms[c]) or {}
        if q and not q.get("error"):
            item = {k: v for k, v in q.items() if k != "symbol"}
            item["code"] = c
            result[c] = item
        else:
            result[c] = {"code": c,
                         "error": q.get("error") or "行情未返回"}
    return result


def _to_float(v: str):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------- 量能分析（放量/缩量判断） ----------------
# 数据源1：实时行情 f[49] = 量比（当日每分钟均量 / 过去5日每分钟均量），
#          盘中实时有效；A股有值，港股该字段是别的含义，不可用。
# 数据源2：日K线（web.ifzq.gtimg.cn，前复权），取近 N 日成交量算均量比。
#          收盘后稳定口径；指数/港股/A股通用。两者互补：
#          盘中看量比，收盘后（量比退化为 1.00）以日K均量比为准。

INDEX_POOL = [  # 大盘量能观察池：code -> 名称
    ("sh000001", "上证指数"),
    ("sz399001", "深证成指"),
    ("sz399006", "创业板指"),
    ("hkHSI", "恒生指数"),
]

VOL_MA_DAYS = 5        # 均量基准窗口（不含今日）
VOL_RATIO_FLAT = (0.9, 1.15)   # 平量区间：0.9x ~ 1.15x 视为量能持平


def _em_secid(symbol: str) -> str | None:
    """腾讯符号 -> 东财 secid：sh600519->1.600519 / sz000858->0.000858 /
    hk00700->116.00700 / hkHSI->100.HSI（港股指数）。"""
    if symbol.startswith("hk"):
        rest = symbol[2:]
        return f"100.{rest}" if not rest.isdigit() else f"116.{rest}"
    if symbol.startswith("sh"):
        return "1." + symbol[2:]
    if symbol.startswith("sz"):
        return "0." + symbol[2:]
    return None


def _em_kline_fields(symbol: str, days: int, fields: str) -> list[str]:
    """日K（经 101 `/kline`，主源东财、101 侧兜底腾讯 newfqkline）。

    fields 如 "f51,f56"（日期+成交量）/ "f51,f57"（日期+成交额元）。
    失败返回 []**并打印原因** —— 旧的 `except: return []` 让「源坏了」和
    「今天没数据」长得一模一样，生产上因此静默了整片 trend=flat。
    """
    secid = _em_secid(symbol)
    if not secid:
        print(f"[kline] 无法识别 secid: {symbol}", flush=True)
        return []
    try:
        payload = _svc_get("/kline", {
            "secid": secid, "days": max(1, min(int(days), 2000)),
            "fields": fields, "source": "auto"}, timeout=40)
        return payload.get("klines") or []
    except Exception as exc:
        print(f"[kline] {symbol} 取日K失败: {exc}", flush=True)
        return []


def fetch_kline_volumes(symbol: str, days: int = VOL_MA_DAYS + 2) -> list[float]:
    """取某证券近 N 个交易日成交量列表（升序，最后一个元素=最近交易日）。

    symbol 用腾讯符号（sh600519 / hkHSI / hk00700）。全走 101 `/kline`：
    成交量单位与旧腾讯/东财路径一致（A股手、港股股），比值口径不受影响。
    """
    ks = _em_kline_fields(symbol, days, "f51,f56")
    return [v for v in (_to_float(k.split(",")[1]) for k in ks
                        if len(k.split(",")) > 1) if v]


def fetch_spot_turnover(symbols: list[str]) -> dict[str, dict]:
    """实时行情里取**成交额（元）**等字段（经 101 `/quote`）。

    为什么必须用行情而不是日K：日K的 f57 盘中有滞后，而指数的当日成交额
    是量能判断的主依据。成交额在 101 侧已统一成绝对元（f[35] 的第三段，
    退化时用 f[37] 万元 ×1e4）。

    ⚠️ **`成交量` 字段跨市场单位不一致**（A股指数手、恒生股），所以这里只取
    成交额（单位统一是元），成交量仍走日K只用于算量比。
    """
    if not symbols:
        return {}
    try:
        payload = _svc_get("/quote", {"symbols": ",".join(symbols)}, timeout=20)
        got = payload.get("quotes") or {}
    except Exception as exc:
        print(f"[mktvol] fetch_spot_turnover failed: {exc}", flush=True)
        return {}
    out: dict[str, dict] = {}
    for sym in symbols:
        q = got.get(sym) or {}
        if not q or q.get("error"):
            continue
        out[sym] = {"amount": q.get("amount"), "close": q.get("price"),
                    "prev_close": q.get("prev_close"), "pct": q.get("change_pct")}
    return out


def _vol_label(ratio) -> str:
    if ratio is None:
        return "—"
    if ratio >= VOL_RATIO_FLAT[1]:
        return "放量"
    if ratio <= VOL_RATIO_FLAT[0]:
        return "缩量"
    return "平量"


def _vol_color(ratio) -> str:
    """前端着色提示：放量=红、缩量=绿、平量=灰。"""
    if ratio is None:
        return ""
    if ratio >= VOL_RATIO_FLAT[1]:
        return "up"
    if ratio <= VOL_RATIO_FLAT[0]:
        return "down"
    return "muted"


def _latest_vs_ma(vols: list[float], ma_days: int = VOL_MA_DAYS) -> dict:
    """最新一日成交量 / 前 ma_days 日均量。数据不足返回 {"ratio": None}。"""
    if len(vols) < ma_days + 1 or not vols[-1]:
        return {"ratio": None, "label": "—", "color": ""}
    today, base = vols[-1], vols[-ma_days - 1:-1]
    ratio = round(today / (sum(base) / ma_days), 2) if sum(base) > 0 else None
    return {"ratio": ratio, "label": _vol_label(ratio), "color": _vol_color(ratio)}


def analyze_volume(symbol: str) -> dict:
    """单只证券量能：日K均量比为主 + 实时量比（若有）为辅。"""
    out = _latest_vs_ma(fetch_kline_volumes(symbol))
    out["today_volume"] = None
    return out


def market_volume_status() -> dict:
    """大盘量能：上证/深成/创业板/恒指 各自 均量比 + **成交额绝对值**。

    为什么加成交额（2026-10-07 用户要求）：原来只有 `缩量 0.89x` 这种比值，
    看不出「到底缩了多少量」—— 0.89x 可能是 8000 亿→7100 亿（缩量）也可能是
    400 亿→356 亿（同样 0.89x，但完全不同的量级）。**量级决定这是正常缩量
    还是流动性枯竭**，所以必须给绝对数字。
    """
    spot = fetch_spot_turnover([s for s, _ in INDEX_POOL])
    items = []
    for sym, name in INDEX_POOL:
        vols = fetch_kline_volumes(sym)
        stat = _latest_vs_ma(vols)
        sp = spot.get(sym) or {}
        items.append({"symbol": sym, "name": name,
                      "today_volume": vols[-1] if vols else None,
                      "amount": sp.get("amount"),          # 成交额（元）
                      "close": sp.get("close"),
                      "pct": sp.get("pct"),
                      **stat})
    # 大盘整体倾向：取有数据的主流 A 股指数均量比的均值（恒指不参与定性）
    ratios = [i["ratio"] for i in items if i["ratio"] is not None and "HSI" not in i["symbol"]]
    overall_ratio = round(sum(ratios) / len(ratios), 2) if ratios else None
    # 两市合计成交额：沪(上证) + 深(成指)。**创业板指是深市子集，不能重复加**。
    total_amount = sum(i["amount"] for i in items
                       if i["amount"] and i["symbol"] in ("sh000001", "sz399001"))
    return {"items": items, "overall_ratio": overall_ratio,
            "overall_label": _vol_label(overall_ratio),
            "overall_color": _vol_color(overall_ratio),
            "total_amount": total_amount or None,
            "total_amount_yi": round(total_amount / 1e8, 1) if total_amount else None,
            "checked_at": datetime.now().isoformat(timespec="seconds")}


def watchlist_volume_status(codes: list[str]) -> dict[str, dict]:
    """批量个股量能：{code: {ratio, label, color, today_volume}}。"""
    out: dict[str, dict] = {}
    for code in codes:
        vols = fetch_kline_volumes(_tx_symbol(code))
        stat = _latest_vs_ma(vols)
        out[code] = {"today_volume": vols[-1] if vols else None, **stat}
    return out


# ---------------- 盘中大盘量能监控（放量/缩量异动告警） ----------------
# 日K均量比是收盘后口径，盘中要盯「现在这个时点算不算放量/缩量」用行情
# f49 量比：当日每分钟均量 ÷ 过去5日每分钟均量，腾讯实时算好，三大指数一次请求拿齐。
# 状态翻转（如 平量->放量）连续两次采样确认才推微信/邮件——单次毛刺不轰炸。

_intraday_vol = {"lock": threading.Lock(), "ratio": None, "label": None,
                 "items": [], "updated_at": None,
                 "confirmed_label": None, "pending_label": None, "pending_count": 0,
                 "last_push_ts": 0.0, "last_push_day": None, "push_count_today": 0,
                 "last_alert": None}

VOL_PUSH_COOLDOWN = 45 * 60     # 同方向翻转告警冷却（秒）
VOL_PUSH_MAX_PER_DAY = 4        # 每日最多推送条数


def _a_share_session(now: datetime) -> bool:
    """A股交易时段（9:15–11:35 / 12:55–15:05，交易日）。

    交易日来自 holiday_calendar（国务院放假公告 + 交易所日历交叉校验），
    不再是「周一~周五」—— 法定长假期间行情源返回的是上一交易日数据，
    当交易日跑会用陈旧价判止盈。
    """
    if not holiday_calendar.is_trading(now.date()):
        return False
    hm = (now.hour, now.minute)
    return (9, 15) <= hm <= (11, 35) or (12, 55) <= hm <= (15, 5)


def sample_market_volume_now() -> dict:
    """实时采一次三大指数量比 + 成交额（经 101 `/quote`），写入 _intraday_vol 并返回快照。"""
    a_indices = [(s, n) for s, n in INDEX_POOL if n != "恒生指数"]
    items = []
    try:
        payload = _svc_get("/quote",
                           {"symbols": ",".join(s for s, _ in a_indices)}, timeout=20)
        got = payload.get("quotes") or {}
        for sym, name in a_indices:
            q = got.get(sym) or {}
            items.append({"name": name,
                          "ratio": q.get("ratio"),
                          "amount": q.get("amount")})
    except Exception as exc:
        print(f"[mktvol] sample failed: {exc}", flush=True)
    ratios = [i["ratio"] for i in items if isinstance(i["ratio"], (int, float))]
    overall = round(sum(ratios) / len(ratios), 2) if ratios else None
    snapshot = {"ratio": overall, "label": _vol_label(overall), "items": items,
                "updated_at": datetime.now().isoformat(timespec="seconds")}
    with _intraday_vol["lock"]:
        _intraday_vol.update(snapshot)
    return snapshot


def _market_volume_alert(snapshot: dict) -> dict | None:
    """状态翻转判定（带一次确认）：新标签连续两次采样出现才触发。返回推送文本或 None。"""
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    new = snapshot["label"]
    if new not in ("放量", "缩量"):
        new = None  # 平量不告警（回到平量视为噪音，只有明确放量/缩量才推）
    with _intraday_vol["lock"]:
        cur = _intraday_vol.get("confirmed_label")
        if new and new != cur:
            if _intraday_vol["pending_label"] == new:
                _intraday_vol["pending_count"] += 1
            else:
                _intraday_vol["pending_label"] = new
                _intraday_vol["pending_count"] = 1
            confirmed = _intraday_vol["pending_count"] >= 2  # 连续两次同向才确认
        else:
            _intraday_vol["pending_label"] = None
            _intraday_vol["pending_count"] = 0
            confirmed = False
        if confirmed:
            _intraday_vol["confirmed_label"] = new
            _intraday_vol["pending_label"] = None
            _intraday_vol["pending_count"] = 0
            # 冷却 + 每日上限
            if day != _intraday_vol["last_push_day"]:
                _intraday_vol["last_push_day"] = day
                _intraday_vol["push_count_today"] = 0
            if (_intraday_vol["push_count_today"] >= VOL_PUSH_MAX_PER_DAY
                    or now.timestamp() - _intraday_vol["last_push_ts"] < VOL_PUSH_COOLDOWN):
                return None
            _intraday_vol["last_push_ts"] = now.timestamp()
            _intraday_vol["push_count_today"] += 1
            detail = "、".join(f"{i['name']} {i['ratio']}x" for i in snapshot["items"]
                              if isinstance(i.get("ratio"), (int, float)))
            amt = sum(i["amount"] for i in snapshot["items"]
                      if isinstance(i.get("amount"), (int, float)) and i["name"] != "创业板指")
            text = (f"📊 大盘转为【{new}】：沪深京三大指数平均量比 {snapshot['ratio']}x"
                    f"（{detail}）\n沪+深成交额已 {amt / 1e8:,.0f} 亿元"
                    f"\n（{now.strftime('%H:%M')} 采样，量比=当日每分钟均量/前5日同期；"
                    "来自 stock-advisor 盘中量能监控）")
            _intraday_vol["last_alert"] = {"time": now.isoformat(timespec="seconds"),
                                           "label": new, "text": text}
            return {"title": f"📊 盘中大盘{new}", "content": text}
        return None


@app.get("/api/volume/intraday")
def volume_intraday():
    """盘中量能快照（含最近一次告警）；无缓存时现场采一次。"""
    with _intraday_vol["lock"]:
        fresh = _intraday_vol["updated_at"] and \
            (datetime.now() - datetime.fromisoformat(_intraday_vol["updated_at"])
             ).total_seconds() < 120
        snap = dict(_intraday_vol) if fresh else None
    if snap is None:
        snap = sample_market_volume_now()
        with _intraday_vol["lock"]:
            snap = dict(_intraday_vol)
    snap.pop("lock", None)
    return snap


def _notify_brief(res) -> str:
    """把 notifier.notify(...) 的返回值压成单行（2026-10-16 F5）。

    原来日志只打「alert pushed: <标题>」—— notify 明明返回了
    「没推送（渠道全关）/ 推送了但全失败（附原因）」两种截然不同的结果，
    日志里一模一样，排查时看不出是哪一种。这条 helper 是唯一渲染点。
    """
    if not isinstance(res, dict):
        return f"non-dict={res!r}"
    parts = []
    reason = (res.get("reason") or "").strip()
    if reason:
        parts.append(f"reason={reason}")
    for r in (res.get("results") or []):
        if not isinstance(r, dict):
            parts.append(str(r))
            continue
        ch = r.get("channel") or "?"
        if r.get("ok"):
            uids = [str(x.get("uid")) for x in (r.get("results") or [])
                    if isinstance(x, dict) and x.get("ok") and x.get("uid")]
            parts.append(f"{ch}=ok:{r.get('to') or (','.join(uids) or '-')}")
        else:
            parts.append(f"{ch}=fail:{(r.get('error') or 'unknown')}")
    if not parts:
        parts.append("sent" if res.get("sent") else "no-detail")
    return " | ".join(parts)


def _market_volume_loop():
    """盘中大盘量能守护线程：交易时段按 config volume.interval_minutes 采样，
    放量/缩量状态翻转（双采样确认）推微信/邮件；收盘后补一次全天总结可选。"""
    while True:
        try:
            conf = _conf_section("volume")
            interval = max(int(conf.get("interval_minutes") or 5), 1)
            if conf.get("enabled", True) and _a_share_session(datetime.now()):
                snap = sample_market_volume_now()
                if conf.get("notify", True) and snap["ratio"] is not None:
                    alert = _market_volume_alert(snap)
                    if alert:
                        try:
                            res = notifier.notify(alert["title"], alert["content"],
                                                  event="market_volume")
                            verb = "pushed" if (res or {}).get("sent") else "NOT sent"
                            print(f"[mktvol] alert {verb}: {alert['title']} "
                                  f"| {_notify_brief(res)}", flush=True)
                        except Exception as exc:
                            print(f"[mktvol] notify failed: {exc}", flush=True)
                time.sleep(interval * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[mktvol] loop error: {exc}", flush=True)
            time.sleep(300)


@app.get("/api/volume/status")
def volume_status():
    """量能总览：大盘 4 指数 + 全部自选股 + 全部持仓（去重）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT code FROM sa_watchlist")
        codes = {r[0] for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT code FROM sa_trades")
        codes |= {r[0] for r in cur.fetchall()}
    stock_vol = watchlist_volume_status(sorted(codes))
    return {"market": market_volume_status(), "stocks": stock_vol}


# ---------------- Pydantic 模型 ----------------

class StockIn(BaseModel):
    code: str
    note: str = ""
    # 上限 255 → 2000（2026-12-27 改）：DB 列本来就是 text（不限），
    # 但 API 层卡 255 会让「每股政策词表」越配越撞 422 改不进去 ——
    # 实测最长一只已 132 字符（智谱：竞品词 + 出口管制词），再配两轮就爆。
    # 上限只在这层放宽，DB 侧无需迁移。
    keywords: str = Field(default="", max_length=2000,
                          description="中性搜索词，逗号分隔（如：Kimi,OpenAI）")
    keywords_pos: str = Field(default="", max_length=2000,
                              description="利好搜索词，逗号分隔（如：中标,增持,回购）")
    keywords_neg: str = Field(default="", max_length=2000,
                              description="利空搜索词，逗号分隔（如：解禁,减持,降价）")


def _split_keywords(raw: str) -> list[str]:
    """逗号/中文逗号分隔的搜索词 → 去空去重列表。"""
    return [k.strip() for k in re.split(r"[,，]", raw or "") if k.strip()]


# ---------------- 自选股 CRUD ----------------

# 常用大盘指数（腾讯符号 → 中文名）。2026-11-29 加：对话 agent 问「美股行情
# 怎么样、明天 A 股怎么走」时没有行情工具可用，只能让用户截图——自选里虽有
# usIXIC/usINX/usDJI 三行，但 MCP 的 stock_watchlist 全量返回会被字符上限
# 截断（美股指数恰在尾部被砍掉），故单独提供一个**紧凑**的行情端点。
INDEX_SYMBOLS = {
    "usIXIC": "纳斯达克", "usINX": "标普500", "usDJI": "道琼斯",
    "usNDX": "纳斯达克100", "sh000001": "上证指数", "sz399001": "深证成指",
    "sz399006": "创业板指", "hkHSI": "恒生指数", "hkHSTECH": "恒生科技指数",
}


@app.get("/api/quotes")
def quotes_view(codes: str = "", with_indices: bool = True):
    """紧凑实时行情：指定代码 + 常用大盘指数。

    codes 支持 A股6位 / 港股4-5位 / 美股 usXXX（自动转腾讯符号）；
    with_indices=True 时附纳指/标普/道指/纳指100/上证/深证/创业板/恒生/恒生科技。
    字段精简（代码/名称/现价/涨跌幅/更新时间），适合喂给对话 agent（省 token）。
    """
    want = [c.strip() for c in (codes or "").split(",") if c.strip()][:60]
    syms = {c: _tx_symbol(c) for c in want}
    idx = dict(INDEX_SYMBOLS) if with_indices else {}
    all_syms = list(dict.fromkeys(list(syms.values()) + list(idx.keys())))
    quotes = {}
    if all_syms:
        try:
            payload = _svc_get("/quote", {"symbols": ",".join(all_syms)}, timeout=30)
            quotes = payload.get("quotes") or {}
        except Exception as exc:            # noqa: BLE001
            print(f"[quotes] 行情拉取失败: {exc}", flush=True)

    def row(code, sym, fallback_name=""):
        q = quotes.get(sym) or {}
        return {"code": code, "name": q.get("name") or fallback_name or code,
                "price": q.get("price"), "change_pct": q.get("change_pct"),
                "market": q.get("market"), "currency": q.get("currency"),
                "updated_at": q.get("updated_at"), "error": q.get("error")}

    return {"ok": True,
            "quotes": [row(c, s) for c, s in syms.items()],
            "indices": [row(s, s, n) for s, n in idx.items()]}


@app.get("/api/watchlist")
def list_watchlist(with_quotes: bool = True):
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT code, name, note, keywords, keywords_pos, keywords_neg, added_at "
                    "FROM sa_watchlist ORDER BY added_at")
        items = cur.fetchall()
    items = [dict(i) for i in items]
    for i in items:
        i["added_at"] = i["added_at"].isoformat(timespec="seconds") if i["added_at"] else None
    if with_quotes:
        quotes = fetch_quotes([i["code"] for i in items])
        vol_stats = watchlist_volume_status([i["code"] for i in items])
        for item in items:
            item["quote"] = quotes.get(item["code"])
            item["volume"] = vol_stats.get(item["code"])  # 量能：均量比+放量缩量标签
    return items


# ---------------- 需求池（2026-12-10）：nanobot 记录不满，人回家后拉取迭代 ----------------
# sa_demands：一条需求一行。写入走 demands.submit()（走 DB，失败回退文件后端），
# 状态流转走 set_status()。查询只读，不过滤时按严重度 + 时间倒序。
class DemandIn(BaseModel):
    title: str = Field(min_length=1, max_length=255,
                        description="一句话说清不满是什么（必填）")
    detail: str = Field(default="", max_length=20000,
                         description="补充说明：哪里别扭、当时在做什么、影响了什么")
    severity: str = Field(default="minor",
                          description="blocker=功能不可用 / major=明显影响 / minor=体验类")
    category: str = Field(default="general", max_length=32,
                          description="分类，如 api / ui / perf / bug / workflow")
    module: str = Field(default="", max_length=64,
                        description="涉及模块，如 trading_mcp / app.py / nanobot")
    source: str = Field(default="agent", description="agent=nanobot 自述 / human=人手写")


class DemandStatusIn(BaseModel):
    id: int
    status: str = Field(description="open / planned / fixed / rejected")
    resolution: str = Field(default="", max_length=20000,
                            description="处理结论：怎么改的，或为什么否决")


@app.post("/api/demands")
def submit_demand(body: DemandIn):
    """记一条需求（agent 提不满 / 人手写）。返回落库后的记录。"""
    try:
        item = demands.submit(
            title=body.title, detail=body.detail, severity=body.severity,
            category=body.category, module=body.module, source=body.source)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if item.get("created_at") is not None and hasattr(item["created_at"], "isoformat"):
        item["created_at"] = item["created_at"].isoformat(timespec="seconds")
    return {"ok": True, "demand": item}


@app.get("/api/demands")
def list_demands(status: str = "", severity: str = "", limit: int = 50):
    """拉需求列表。status/severity 留空 = 不过滤；默认按严重度 + 时间倒序。"""
    items = demands.list_demands(status=status, severity=severity, limit=limit)
    for i in items:
        for k in ("created_at", "updated_at"):
            v = i.get(k)
            if v is not None and hasattr(v, "isoformat"):
                i[k] = v.isoformat(timespec="seconds")
    return {"ok": True, "count": len(items), "items": items}


@app.get("/api/demands/summary")
def demands_summary():
    """需求池概况：按状态 / 严重度统计。"""
    return {"ok": True, **demands.summary()}


@app.patch("/api/demands/status")
def set_demand_status(body: DemandStatusIn):
    """更新需求状态与处理结论（迭代后回填）。"""
    try:
        item = demands.set_status(body.id, body.status, body.resolution)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if item is None:
        raise HTTPException(404, f"需求 {body.id} 不存在")
    for k in ("created_at", "updated_at"):
        v = item.get(k)
        if v is not None and hasattr(v, "isoformat"):
            item[k] = v.isoformat(timespec="seconds")
    return {"ok": True, "demand": item}

@app.post("/api/watchlist")
def add_watchlist(stock: StockIn):
    code = _normalize_code(stock.code)
    quote = fetch_quotes([code]).get(code, {})
    if quote.get("error") or not quote.get("name"):
        raise HTTPException(404, f"未找到股票 {code}，请确认代码是否正确")
    kw = ("，".join(_split_keywords(stock.keywords)),
          "，".join(_split_keywords(stock.keywords_pos)),
          "，".join(_split_keywords(stock.keywords_neg)))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_watchlist (code, name, note, keywords, keywords_pos, keywords_neg) "
            "VALUES (%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (code) DO UPDATE SET note = EXCLUDED.note, "
            "keywords = EXCLUDED.keywords, keywords_pos = EXCLUDED.keywords_pos, "
            "keywords_neg = EXCLUDED.keywords_neg, name = EXCLUDED.name",
            (code, quote["name"], stock.note.strip(), *kw))
    item = {"code": code, "name": quote["name"], "note": stock.note.strip(),
            "keywords": kw[0], "keywords_pos": kw[1], "keywords_neg": kw[2]}
    item["quote"] = quote
    return item


@app.put("/api/watchlist/{code}")
def update_watchlist(code: str, stock: StockIn):
    """改备注/搜索词（代码以路径为准，body.code 忽略）。"""
    code = _normalize_code(code)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE sa_watchlist SET note = %s, keywords = %s, "
            "keywords_pos = %s, keywords_neg = %s WHERE code = %s",
            (stock.note.strip(),
             "，".join(_split_keywords(stock.keywords)),
             "，".join(_split_keywords(stock.keywords_pos)),
             "，".join(_split_keywords(stock.keywords_neg)), code))
        if cur.rowcount == 0:
            raise HTTPException(404, f"{code} 不在自选列表中")
    return {"ok": True, "code": code}


@app.delete("/api/watchlist/{code}")
def remove_watchlist(code: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sa_watchlist WHERE code = %s", (code,))
        if cur.rowcount == 0:
            raise HTTPException(404, f"{code} 不在自选列表中")
    return {"ok": True, "removed": code}


@app.get("/api/watchlist-fundamental")
def watchlist_fundamental_view():
    """自选全部代码的基本面三件套：盈利状态 / 股息率 / PE TTM。

    PE 来自行情 f39（腾讯 TTM，港股由 data_service 回填）；盈利状态 = PE 符号
    （TTM 净利>0 即盈利）；股息率 = 东财分红明细的滚动 12 个月 DPS ÷ 现价
    （仅A股有源，港股/美股明确 note 不编造）。美股/美股指数行情列正常，
    无 PE/分红 → 诚实 —。
    """
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code FROM sa_watchlist")
            codes = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    out: dict = {}
    notes: list = []
    if not codes:
        return {"ok": True, "fund": out, "notes": notes}
    quotes = fetch_quotes(codes)
    div_codes = [c for c in codes if re.fullmatch(r"\d{5,6}", c)]   # A股+港股
    dps_map: dict = {}
    if div_codes:
        try:
            payload = _svc_get("/dividend", {"codes": ",".join(div_codes)}, timeout=45)
            dps_map = payload.get("dividends") or {}
        except Exception as exc:            # noqa: BLE001
            notes.append(f"分红源失败（股息率列将显示 —）: {exc}")
    for c in codes:
        q = quotes.get(c) or {}
        if q.get("error") and not q.get("name"):
            out[c] = {"pe": None, "profit": None, "profit_ok": None,
                      "div_yield": None, "dps_ttm": None,
                      "note": f"行情失败({q.get('error')})"}
            continue
        dps_info = dps_map.get(c)
        if dps_info is None and not re.fullmatch(r"\d{5,6}", c):
            # 美股：不是「没分红」，是分红源没接——tooltip 里必须写明原因
            dps_info = {"note": "美股分红源暂未接入"}
        row = watch_fundamental.fundamental_row(q, dps_info)
        row["currency"] = q.get("currency")
        out[c] = row
    return {"ok": True, "fund": out, "notes": notes}


# ---------------- 自选股「锚定对标」（🧭，2026-11-23） ----------------
# 每股自选可绑定一个锚定目标（如 Anthropic），对比 ARR/盈利/P/ARR/P/E，
# 算「以目标估值为标准应涨/跌多少」。数据在手侧车 data/watch_anchor.json，
# 与模拟盘「🎯 锚定」（paper_anchor）完全无关。计算逻辑全在 watch_anchor.py。

class WatchTargetIn(BaseModel):
    id: str = Field(default="", max_length=32, description="空=自动生成")
    name: str = Field(max_length=40)
    ticker: str = Field(default="", max_length=8, description="美股代码，空=纯手填估值")
    currency: str = Field(default="USD", max_length=4, description="手填市值币种")
    mcap_manual: float | None = Field(default=None, ge=0, description="亿原币；空=有 ticker 时自动拉")
    arr: float | None = Field(default=None, ge=0, description="亿")
    arr_ccy: str = Field(default="USD", max_length=4)
    arr_latest: float | None = Field(default=None, ge=0, description="最新/前瞻 ARR 亿，空=用 arr")
    arr_latest_ccy: str = Field(default="USD", max_length=4)
    arr_latest_asof: str = Field(default="", max_length=30)
    net_cash: float | None = Field(default=None, description="净现金 亿原币，负=净债务")
    net_cash_ccy: str = Field(default="USD", max_length=4)
    growth: float | None = Field(default=None, description="ARR 增速 %，可为负，需>-100")
    profit: float | None = Field(default=None, description="亿，可为负（亏损）")
    profit_ccy: str = Field(default="USD", max_length=4)
    gm_gaap: float | None = Field(default=None, ge=0, le=100, description="毛利率·GAAP 百分数")
    gm_channel: float | None = Field(default=None, ge=0, le=100, description="毛利率·含渠道 百分数")
    gm_all: float | None = Field(default=None, ge=0, le=100, description="毛利率·全算力 百分数")
    as_of: str = Field(default="", max_length=30)
    note: str = Field(default="", max_length=200)


class WatchBindingIn(BaseModel):
    code: str = Field(max_length=8)
    target_id: str = Field(max_length=32)
    arr: float | None = Field(default=None, ge=0, description="亿")
    arr_ccy: str = Field(default="CNY", max_length=4)
    arr_latest: float | None = Field(default=None, ge=0, description="最新/前瞻 ARR 亿，空=用 arr")
    arr_latest_ccy: str = Field(default="USD", max_length=4)
    arr_latest_asof: str = Field(default="", max_length=30)
    net_cash: float | None = Field(default=None, description="净现金 亿原币，负=净债务")
    net_cash_ccy: str = Field(default="USD", max_length=4)
    growth: float | None = Field(default=None, description="ARR 增速 %，可为负，需>-100")
    profit: float | None = Field(default=None, description="亿，可为负")
    profit_ccy: str = Field(default="CNY", max_length=4)
    gm: float | None = Field(default=None, ge=0, le=100, description="本票毛利率百分数")
    primary: str = Field(default="p_arr", max_length=12, description="p_arr / p_pe / p_arr_gadj(增速调整)")
    as_of: str = Field(default="", max_length=30)
    note: str = Field(default="", max_length=200)
    # 多组 ARR 情景：省略/None = 保留原情景；空串/空列表 = 清空。
    # 接受「名称|ARR亿|币种|备注[|毛利率%]」多行文本，或 [{name,arr,arr_ccy,note,gm}]。
    scenarios: str | list[dict] | None = Field(default=None)


def _anchor_deps() -> dict:
    return {"quotes": fetch_quotes, "us_quote": _us_quote,
            "fx": {"HKD": _hkd_cny_rate(), "USD": _usd_cny_rate()}}


@app.get("/api/watch-anchor")
def watch_anchor_view():
    """锚定对标全量视图：目标 + 绑定 + 每票计算结果 + 本次使用的汇率。"""
    watch_anchor.ensure_defaults()          # 首次使用写预填种子（幂等）
    store = watch_anchor.load_store()
    deps = _anchor_deps()
    computed = watch_anchor.build_comparison(deps, store)
    return {"ok": not store.get("error"), "error": store.get("error"),
            "targets": store["targets"], "bindings": store["bindings"],
            "computed": computed, "fx": deps["fx"],
            "updated_at": store.get("updated_at")}


@app.post("/api/watch-anchor/target")
def watch_anchor_target_put(body: WatchTargetIn):
    try:
        item = watch_anchor.save_target(
            tid=body.id, name=body.name, ticker=body.ticker,
            currency=body.currency, mcap_manual=body.mcap_manual,
            arr=body.arr, arr_ccy=body.arr_ccy, profit=body.profit,
            profit_ccy=body.profit_ccy,
            gm_gaap=body.gm_gaap, gm_channel=body.gm_channel, gm_all=body.gm_all,
            arr_latest=body.arr_latest, arr_latest_ccy=body.arr_latest_ccy,
            arr_latest_asof=body.arr_latest_asof, net_cash=body.net_cash,
            net_cash_ccy=body.net_cash_ccy, growth=body.growth,
            as_of=body.as_of, note=body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "target": item}


@app.delete("/api/watch-anchor/target/{tid}")
def watch_anchor_target_del(tid: str):
    try:
        res = watch_anchor.delete_target(tid)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return res


@app.post("/api/watch-anchor/binding")
def watch_anchor_binding_put(body: WatchBindingIn):
    try:
        item = watch_anchor.save_binding(
            body.code, body.target_id, arr=body.arr, arr_ccy=body.arr_ccy,
            profit=body.profit, profit_ccy=body.profit_ccy, gm=body.gm,
            primary=body.primary, as_of=body.as_of, note=body.note,
            scenarios=body.scenarios,
            arr_latest=body.arr_latest, arr_latest_ccy=body.arr_latest_ccy,
            arr_latest_asof=body.arr_latest_asof, net_cash=body.net_cash,
            net_cash_ccy=body.net_cash_ccy, growth=body.growth)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "binding": item}


@app.delete("/api/watch-anchor/binding/{code}")
def watch_anchor_binding_del(code: str):
    try:
        res = watch_anchor.delete_binding(code)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return res


# ---------------- 持仓流水账（每笔交易一条，持仓由流水推导） ----------------

class TradeIn(BaseModel):
    code: str
    side: str = Field(description="buy=买入 / sell=卖出")
    shares: int = Field(gt=0, description="股数")
    price: float = Field(gt=0, description="每股成交价")
    trade_date: str = Field(default="", description="交易时间 YYYY-MM-DD [HH:MM:SS]，空=现在")
    note: str = Field(default="", max_length=255)
    strategy_id: int | None = Field(default=None, description="关联止盈策略 id（可空）")
    img_name: str = Field(default="", max_length=160,
                        description="截图存证文件名（data/trade_evidence/ 下，可空）")


def calc_position(trades: list[dict]) -> dict:
    """按时间序回放交易流水（平均成本法），返回持仓汇总。

    买入摊薄成本：avg = (avg*net + price*n) / (net + n)
    卖出锁定盈亏：realized += (price - avg) * n（成本价不变）
    卖出超过当前持股 -> ValueError（账目不合法，调用方负责拦截）。
    """
    net, avg_cost = 0, 0.0
    realized = total_buy = total_sell = 0.0
    first_date, last_date = None, None
    for t in sorted(trades, key=lambda x: (x["trade_date"], x["id"] if "id" in x else 0)):
        n, price = int(t["shares"]), float(t["price"])
        if t["side"] == "buy":
            avg_cost = (avg_cost * net + price * n) / (net + n)
            net += n
            total_buy += price * n
        else:
            if n > net:
                raise ValueError(
                    f"卖出 {n} 股超过当前持股 {net} 股（{t['trade_date']} 那笔）")
            realized += (price - avg_cost) * n
            net -= n
            total_sell += price * n
        first_date = first_date or t["trade_date"]
        last_date = t["trade_date"]
    return {"net_shares": net, "avg_cost": round(avg_cost, 4) if net else 0.0,
            "realized_pnl": round(realized, 2), "total_buy": round(total_buy, 2),
            "total_sell": round(total_sell, 2),
            "first_date": first_date, "last_date": last_date}


def _query_trades(code: str | None = None, start: str | None = None,
                  end: str | None = None) -> list[dict]:
    # 2026-12-15：带出人工交易理由（trade_reason.DDL 在 init_db 里加的列，
    # 启动时 ALTER ... IF NOT EXISTS 建好；这里直接 SELECT 即可）。
    sql = ("SELECT t.id, t.code, t.trade_date, t.side, t.shares, t.price, t.note, "
           "t.reason, "
           "t.created_at, t.strategy_id, t.strategy_triggered_at, t.strategy_peak_price, "
           "t.img_name, "
           "t.strategy_ladder_step, "
           "s.name AS strategy_name, s.kind AS strategy_kind, "
           "s.target_pct AS strategy_target_pct, s.drawdown_pct AS strategy_drawdown_pct, "
           "s.config AS strategy_config "
           "FROM sa_trades t "
           "LEFT JOIN sa_strategies s ON s.id = t.strategy_id")
    conds: list[str] = []
    params: list = []
    if code:
        conds.append("t.code = %s")
        params.append(code)
    # 2026-11-20 时间戳升级：trade_date 变 timestamp 后，窗口筛选仍按「日」口径
    # （::date 截断），语义与纯日期时代一致。
    if start:
        conds.append("t.trade_date::date >= %s::date")
        params.append(start)
    if end:
        conds.append("t.trade_date::date <= %s::date")
        params.append(end)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY t.trade_date, t.id"
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["price"] = float(r["price"])
        # 2026-11-20 时间戳升级：datetime → 'YYYY-MM-DD HH:MM:SS'；
        # 兼容迁移前的 date 对象（无 hour 属性）
        r["trade_date"] = (r["trade_date"].isoformat(sep=" ", timespec="seconds")
                           if hasattr(r["trade_date"], "hour") else r["trade_date"].isoformat())
        r["created_at"] = r["created_at"].isoformat(timespec="seconds")
        if r.get("strategy_triggered_at"):
            r["strategy_triggered_at"] = r["strategy_triggered_at"].isoformat(timespec="seconds")
        for k in ("strategy_peak_price", "strategy_target_pct", "strategy_drawdown_pct"):
            if r.get(k) is not None:
                r[k] = float(r[k])
        cfg = r.get("strategy_config")
        r["strategy_config"] = cfg if isinstance(cfg, dict) else (json.loads(cfg or "{}") if cfg else {})
        # 2026-12-13 截图存证：表里只存文件名，这里补一个可直接用的 URL。
        r["img_name"] = r.get("img_name") or ""
        r["img_url"] = (f"/api/trades/evidence/{r['img_name']}" if r["img_name"] else "")
    return rows


def _attach_lot_pnl(trades: list[dict], history: list[dict] | None = None) -> None:
    """给每笔交易单独标注盈亏（就地修改 rows，附带 lot_* 字段）。

    口径（逐笔回放）：
    - 买入（2026-11-08 用户裁决，**对该笔买入价**）：浮动盈亏 =
      (现价 - 该笔自己的买入价) * 股数。与券商 App 直觉一致 ——
      低位补仓不会因为「当时全仓摊薄成本高」而显示成巨亏。
      ⚠️ 币种注意：价格/金额保持**录入原币**（港股 = 港元），前端负责标注；
      百分比是同币种比值，与汇率无关。
      摊薄成本回放仍照算（卖出行要用），两种口径的单笔加总都等于总浮动。
    - 卖出：已实现盈亏 = (卖价 - 卖出时点摊薄成本) * 股数，立即锁定
      （平均成本法的标准实现，与 calc_position.realized 一致）。
    现价取自实时行情；已清仓（回放净持股 = 0）或无行情时买入笔 pnl 为 None。

    日期窗口（history）：调用方按日期筛出窗口行时，回放**必须**用完整流水
    （history），否则卖出笔拿不到窗口之前的买入成本、已清仓判断也会失真。
    回放结果按交易 id 桥回窗口行；history=None（默认）时以 trades 自身回放，
    与加这个参数之前逐字节一致。
    """
    if not trades:
        return
    codes = {t["code"] for t in trades}
    quotes = fetch_quotes(sorted(codes))
    source = history if history is not None else trades
    groups: dict[str, list[dict]] = {}
    for t in source:
        if t["code"] in codes:
            groups.setdefault(t["code"], []).append(t)
    lot_results: dict[int, tuple] = {}
    final_net: dict[str, int] = {}
    for code, ts in groups.items():
        net = 0
        try:
            net = calc_position(ts)["net_shares"]
        except ValueError:
            pass
        final_net[code] = net
        avg_cost, net_replay = 0.0, 0
        for t in sorted(ts, key=lambda x: (x["trade_date"], x["id"])):
            n, price = int(t["shares"]), float(t["price"])
            if t["side"] == "buy":
                avg_cost = (avg_cost * net_replay + price * n) / (net_replay + n)
                net_replay += n
                # lot_cost = 该笔自己的买入价（2026-11-08 口径变更）。
                # 摊薄成本(avg_cost)只服务于卖出行；若哪天要恢复旧口径，
                # 这里改回 round(avg_cost, 4) 即可，回放逻辑不受影响。
                lot_results[t["id"]] = (round(price, 4), None)
            else:
                if n > net_replay:
                    lot_results[t["id"]] = (None, None)
                    continue
                lot_results[t["id"]] = (round(avg_cost, 4), round((price - avg_cost) * n, 2))
                net_replay -= n
    # 回放结果按 id 桥回展示行：窗口行里可能没有对应回放行（正常，缺就 None）
    for t in trades:
        t["lot_cost"], t["lot_realized"] = lot_results.get(t["id"], (None, None))
    for t in trades:
        q = quotes.get(t["code"], {})
        t["lot_price"] = q.get("price")
        if t["side"] == "buy":
            held = final_net.get(t["code"], 0) > 0
            if held and isinstance(t.get("lot_price"), (int, float)) and t.get("price"):
                t["lot_pnl"] = round((t["lot_price"] - float(t["price"])) * int(t["shares"]), 2)
                t["lot_pnl_pct"] = round((t["lot_price"] / float(t["price"]) - 1) * 100, 2)
            else:
                t["lot_pnl"] = None      # 已清仓/无行情：买入笔无浮动可算
                t["lot_pnl_pct"] = None
        else:
            t["lot_pnl"] = t.get("lot_realized")
            t["lot_pnl_pct"] = (round((t["lot_price"] / t["lot_cost"] - 1) * 100, 2)
                                if t.get("lot_realized") is not None and t.get("lot_cost")
                                else None)


def _derive_holdings() -> list[dict]:
    """全部流水按股分组回放，得到每只股票的持仓汇总（含已清仓的）。"""
    trades = _query_trades()
    groups: dict[str, list[dict]] = {}
    for t in trades:
        groups.setdefault(t["code"], []).append(t)
    names = _stock_names(list(groups))
    out = []
    for code, ts in groups.items():
        try:
            pos = calc_position(ts)
        except ValueError as exc:
            # 流水不合法（历史数据/删账导致），仍展示但标记错误
            pos = {"net_shares": 0, "avg_cost": 0.0, "realized_pnl": 0.0,
                   "total_buy": 0.0, "total_sell": 0.0, "error": str(exc)}
            pos["first_date"] = ts[0]["trade_date"]
            pos["last_date"] = ts[-1]["trade_date"]
        pos["code"] = code
        pos["name"] = names.get(code, code)
        pos["trade_count"] = len(ts)
        out.append(pos)
    out.sort(key=lambda x: (x["net_shares"] == 0, x["code"]))
    return out


def _stock_names(codes: list[str]) -> dict[str, str]:
    """优先取自选股表里的名字，缺失时用代码本身。"""
    names = {}
    if codes:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT code, name FROM sa_watchlist WHERE code = ANY(%s)", (codes,))
            names = dict(cur.fetchall())
    return {c: names.get(c, c) for c in codes}


# ---------------- 港币->人民币折算 ----------------
# 持仓/盈亏的汇总口径统一成人民币：港股行情与成本都是 HKD，市值/盈亏/已实现
# 全要乘汇率再合计，否则「总市值」是 CNY+HKD 直接相加的错数。
# 数据源腾讯外汇 whHKDCNY（2026-09-10 实测 0.8551），缓存 10 分钟；
# 接口失败时沿用旧值，从未成功过则不折算（*_cny 字段=原币值，前端会标注）。

_FX_CACHE: dict = {"rate": None, "ts": 0.0}


def _hkd_cny_rate() -> float | None:
    import time as _time
    now = _time.time()
    if _FX_CACHE["rate"] and now - _FX_CACHE["ts"] < 600:
        return _FX_CACHE["rate"]
    try:
        payload = _svc_get("/quote", {"symbols": "whHKDCNY"}, timeout=15)
        q = (payload.get("quotes") or {}).get("whHKDCNY") or {}
        rate = _to_float(q.get("price"))
        if rate and 0.5 < rate < 1.5:  # 合理性护栏，脏数据宁可不折
            _FX_CACHE["rate"], _FX_CACHE["ts"] = rate, now
            return rate
    except Exception:
        pass
    return _FX_CACHE["rate"]  # 失败给旧缓存值（可能 None）


_USD_FX_CACHE: dict = {"rate": None, "ts": 0.0}


def _usd_cny_rate() -> float | None:
    """美元->人民币（锚定对标折算用）。与 _hkd_cny_rate 同款：腾讯 whUSDCNY 经
    101 `/quote`，10 分钟缓存，失败给旧缓存值（从未成功过则 None 不折算）。"""
    import time as _time
    now = _time.time()
    if _USD_FX_CACHE["rate"] and now - _USD_FX_CACHE["ts"] < 600:
        return _USD_FX_CACHE["rate"]
    try:
        payload = _svc_get("/quote", {"symbols": "whUSDCNY"}, timeout=15)
        q = (payload.get("quotes") or {}).get("whUSDCNY") or {}
        rate = _to_float(q.get("price"))
        if rate and 6.0 < rate < 8.5:  # 合理性护栏，脏数据宁可不折
            _USD_FX_CACHE["rate"], _USD_FX_CACHE["ts"] = rate, now
            return rate
    except Exception:
        pass
    return _USD_FX_CACHE["rate"]


def _holdings_with_pnl(positions: list[dict]) -> list[dict]:
    """给持仓汇总挂实时行情，算浮动盈亏与累计总盈亏（浮动 + 已实现）。

    汇总口径：_cny 后缀字段一律人民币（港股按 _hkd_cny_rate 折算，A股=原值），
    无后缀字段保持原币（港股为 HKD）。
    """
    held = [p for p in positions if p["net_shares"] > 0]
    quotes = fetch_quotes([p["code"] for p in held]) if held else {}
    any_hk = any(q.get("market") == "hk" for q in quotes.values())
    rate = _hkd_cny_rate() if any_hk else None
    for p in positions:
        q = quotes.get(p["code"], {}) if p["net_shares"] > 0 else {}
        p["quote"] = q
        price = q.get("price")
        # 币种按代码判，不能依赖行情是否存在：已清仓港股没有 quote，
        # 旧写法 is_hk=False 会把它的已实现盈亏按 1.0 混进人民币合计
        #（09896 清仓后 realized 252 HKD 被当成 252 CNY，系统累计少折 ¥37.88）。
        is_hk = _market_of(p["code"]) == "hk" and rate
        p["fx_rate"] = rate if is_hk else None
        if p["net_shares"] > 0 and isinstance(price, (int, float)) and price > 0:
            p["price"] = price
            p["market_value"] = round(price * p["net_shares"], 2)
            p["cost_value"] = round(p["avg_cost"] * p["net_shares"], 2)
            p["pnl"] = round(p["market_value"] - p["cost_value"], 2)          # 浮动盈亏
            p["pnl_pct"] = round((price / p["avg_cost"] - 1) * 100, 2)
        else:
            p["price"] = price
            p["market_value"] = 0.0
            p["pnl"] = 0.0                                                    # 已清仓无浮动
            p["pnl_pct"] = None
        p["total_pnl"] = round(p["pnl"] + p["realized_pnl"], 2)               # 累计总盈亏
        # 币种按代码判定，不依赖行情/汇率是否取到（汇率失败时港股仍要标 HKD）
        p["currency"] = "HKD" if _market_of(p["code"]) == "hk" else "CNY"
        # 只有港股才折算：rate 是全局汇率（组合里有港股时非空），
        # 不能拿给 A 股用——曾把 A 股盈亏也乘 0.855，688795 一笔 -71546 显示成 -61165
        k = rate if is_hk else 1.0
        # 累计回本价：把已实现盈亏也摊进股价，不只是摊薄成本
        be = holding_metrics.breakeven(p.get("avg_cost"), p["realized_pnl"],
                                       p["net_shares"], p.get("price"), k)
        p["breakeven_price"] = be["price"]
        p["breakeven_price_cny"] = be["price_cny"]
        p["breakeven_pct"] = be["pct"]
        # 回到摊薄成本需要的涨幅（只看成本 vs 现价，不含已实现摊提——那是上面的累计口径）
        p["recover_pct"] = holding_metrics.recover_to_avg_cost(
            p.get("avg_cost"), p.get("price"))
        p["price_cny"] = round(price * k, 4) if p.get("price") else p.get("price")
        p["market_value_cny"] = round(p["market_value"] * k, 2)
        p["cost_value_cny"] = round(p["cost_value"] * k, 2) if p.get("cost_value") is not None else None
        p["pnl_cny"] = round(p["pnl"] * k, 2)
        p["realized_pnl_cny"] = round(p["realized_pnl"] * k, 2)
        p["total_pnl_cny"] = round(p["total_pnl"] * k, 2)
    return positions


def _query_holdings() -> list[dict]:
    """供报告 snapshot 等使用：只返回当前有持股的行，字段与旧版对齐。"""
    rows = []
    for p in _derive_holdings():
        if p["net_shares"] <= 0:
            continue
        rows.append({"code": p["code"], "name": p["name"], "shares": p["net_shares"],
                     "cost": p["avg_cost"], "buy_date": p["first_date"] or "",
                     "realized_pnl": p["realized_pnl"], "total_pnl": p["total_pnl"]})
    return rows


@app.get("/api/holdings")
def list_holdings():
    rows = _holdings_with_pnl(_derive_holdings())
    # 附带整仓级策略关联（每股可能挂多个），供持仓页直接展示/解绑
    by_code: dict[str, list] = {}
    try:
        for ps in _position_strategies_rows():
            by_code.setdefault(ps["code"], []).append(ps)
    except Exception:
        pass
    # 建议操作（2026-11-14 用户要求持仓加「建议操作」列）：
    # 直接读 sa_t_advisory_log 每只票**最新一条**判断——后台 _t_advisory_loop
    # 每 15 分钟把全部持仓判一遍落库（含 hold/被拦的），判据与实盘做T同源
    # （t_trading.decide）。这里不现场重算：重算要逐票拉 K 线/行情，持仓页
    # 会从毫秒级变成十几秒；而日志里的判断最多滞后 15 分钟，对「建议」够了。
    # 表不存在/查询失败 → advice=None，前端显示「—」，绝不阻塞持仓页。
    advice_by_code: dict[str, dict] = {}
    try:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""SELECT DISTINCT ON (code) code, action, why, bias,
                                  price, edge_pct, threshold_pct, pending,
                                  trade_date, created_at
                             FROM sa_t_advisory_log
                            ORDER BY code, created_at DESC""")
            for r in cur.fetchall():
                advice_by_code[r["code"]] = {
                    "action": r["action"],
                    "why": r["why"],
                    "bias": r["bias"],
                    "price": float(r["price"]) if r["price"] is not None else None,
                    "edge_pct": (round(float(r["edge_pct"]), 2)
                                 if r["edge_pct"] is not None else None),
                    "threshold_pct": (round(float(r["threshold_pct"]), 2)
                                      if r["threshold_pct"] is not None else None),
                    "pending": bool(r["pending"]),
                    "trade_date": str(r["trade_date"] or ""),
                    "time": r["created_at"].isoformat(timespec="minutes")
                            if r["created_at"] else "",
                }
    except Exception as exc:                       # noqa: BLE001
        print("[holdings] 取建议操作失败: %s" % str(exc)[:120])
    for r in rows:
        r["position_strategies"] = by_code.get(r["code"], [])
        r["advice"] = advice_by_code.get(r["code"])
    # 风控硬规则体检（2026-12-13）：逐票集中度 / 主题 / 亏损超期标记。
    # 纯附加字段，算不出来就整段跳过 —— **绝不让体检失败阻塞持仓页**。
    rk = _risk_conf()
    if rk.get("enabled", True):
        try:
            pa = risk_rules.position_audit(rows, _risk_total_cny(rows), rk)
            wmap = {x["code"]: x for x in pa["rows"]}
            smap = {s["code"]: s for s in risk_rules.stale_losses(rows, rk)}
            # 阈值一起下发：前端徽标的 tooltip 得说清「超的是哪条线」，
            # 不能让前端自己硬编一个数（配置改了文案就撒谎了）。
            lim_pos = pa.get("max_position_pct")
            lim_stale = int(rk.get("stale_review_days") or 30)
            for r in rows:
                x = wmap.get(r["code"]) or {}
                r["risk"] = {"weight_pct": x.get("weight_pct"),
                             "theme": x.get("theme"),
                             "over_limit": bool(x.get("over_limit")),
                             "max_position_pct": lim_pos,
                             "stale_limit_days": lim_stale,
                             "stale": smap.get(r["code"])}
        except Exception as exc:           # noqa: BLE001
            print("[holdings] 风控体检失败: %s" % str(exc)[:120])
    return rows


def _risk_gate_evidence(days: int = 7) -> dict:
    """近 N 天闸门**实际命中**的证据（从 sa_t_advisory_log 数真实命中）。

    为什么要有这个：页面光写「R1/R2/R3/R6 已接进闸门」是**声称**。
    这里从做T判断日志里读真实命中：detail JSONB 里带 risk_hits 的行，
    按规则分条计数，并留几条样例（哪只票、因为什么被拦/被改）。
    表不存在/查不到 -> 返回空结构，**绝不假装有数据**。

    命中分两类，不能混着说：
      blocked  = 动作真被拦（action→hold，不做）；
      adjusted = 只是干预（取消大跌加仓 / 减仓夹股），动作本身还在。
    """
    out: dict = {"days": int(days or 7), "total": 0, "blocked": 0, "adjusted": 0,
                 "overridden": 0, "enforced": 0,
                 "by_rule": {}, "by_rule_codes": {}, "samples": [],
                 "available": False}
    try:
        with get_conn() as conn, conn.cursor() as cur:
            # ⚠️ LIKE 里的 '%' 必须**用占位符传**，不能写进 SQL 字符串：
            # psycopg2 传参时会按 %-格式解析 SQL 里的 '%r'，直接抛
            # IndexError('tuple index out of range') -> 整段证据静默查不到
            # （真机就是这么翻车的：gates 永远 available=false）。
            cur.execute("""SELECT code, name, action, created_at, detail
                            FROM sa_t_advisory_log
                            WHERE created_at > now() - (%s || ' days')::interval
                              AND detail::text LIKE %s
                            ORDER BY created_at DESC LIMIT 200""",
                        (str(int(days or 7)), "%risk_hits%"))
            rows = cur.fetchall()
    except Exception as exc:               # noqa: BLE001
        print("[risk] 读闸门命中日志失败: %s" % str(exc)[:120])
        return out
    out["available"] = True
    rule_codes: dict = {}
    all_hits = []
    for code, name, action, created_at, detail in rows:
        hits = []
        try:
            det = detail if isinstance(detail, dict) else json.loads(detail or "{}")
        except (TypeError, ValueError):
            det = {}
        for h in (det.get("risk_hits") or []):
            if isinstance(h, dict) and h.get("rule"):
                hits.append(h)
        if not hits:
            continue
        ts = created_at.timestamp() if hasattr(created_at, "timestamp") else 0.0
        ctime = (created_at.isoformat(timespec="seconds")
                 if hasattr(created_at, "isoformat") else str(created_at or ""))
        for h in hits:
            rule = str(h.get("rule"))
            out["by_rule"][rule] = out["by_rule"].get(rule, 0) + 1
            rule_codes.setdefault(rule, set()).add(code)
            # agent 仲裁（2026-12-13）：命中后交给 agent 裁决，
            # 被放行的**根本没有生效** —— 必须单独计数，否则
            # 「命中 N 次」会被读成「拦了 N 次」。
            # 口径（2026-12-13 修正）：拦截 / 干预 / agent 放行 **三者互斥**，
            # 三项相加正好等于命中总数。放行的那条**没有生效**，
            # 再顺手算进「干预」会让三项之和 > 命中数，页面自己就自相矛盾。
            _arb = h.get("arbitration") or {}
            _ovr = str(_arb.get("decision") or "") == "override"
            if _ovr:
                out["overridden"] += 1
            elif h.get("block"):
                out["blocked"] += 1
            else:
                out["adjusted"] += 1
            all_hits.append({
                "code": code, "name": name, "action": action, "rule": rule,
                "blocked": bool(h.get("block")),
                "overridden": _ovr,
                "arb_reason": str(_arb.get("reason") or "")[:200],
                "why": str(h.get("why") or "").replace("**", "")[:200],
                "created_at": ctime, "_ts": ts,
            })
    out["total"] = len(all_hits)
    # 真正生效（没被 agent 放行）的命中次数
    out["enforced"] = out["total"] - out["overridden"]    # 每条规则命中了几**只不同的票**（同一天多轮跑会重复命中同一只，
    # 只报次数会显得比实际影响面大）
    out["by_rule_codes"] = {k: len(v) for k, v in rule_codes.items()}
    # 样例：**先给真拦下来的**（最要紧），其余按时间倒序；
    # 文字用命中自己的解释（detail.risk_hits[].why），
    # 不用建议列的 why —— 后者说的是「为什么不做 T」，跟这条规则没关系。
    # 排序：先给**真正拦下来的**，再给干预，最后才是被 agent 放行的
    #（放行的根本没生效，排最前面会让人以为「这条被拦了」）。
    all_hits.sort(key=lambda x: (
        2 if x.get("overridden") else (0 if x["blocked"] else 1), -x["_ts"]))
    # 样例条数有限（页面只显示前几条），但被 agent 放行的**必须露脸**：
    # 排序把放行排在最后，命中一多（>5 条）它就挤不进样例 —— 页面只剩
    # 「agent 放行 N 次」却没有任何理由，等于让人自己猜为什么放行。
    _top = [h for h in all_hits if not h.get("overridden")][:5]
    _ovr = [h for h in all_hits if h.get("overridden")][:3]
    for h in _top + _ovr:
        out["samples"].append({"code": h["code"], "name": h["name"],
                               "action": h["action"], "rules": [h["rule"]],
                               "blocked": h["blocked"],
                               "overridden": h.get("overridden", False),
                               "arb_reason": h.get("arb_reason", ""),
                               "why": h["why"],
                               "created_at": h["created_at"]})
    return out


@app.get("/api/risk/audit")
def risk_audit(days: int = 7):
    """实盘风控体检（2026-12-13）：集中度 / 主题敞口 / 亏损超期 / 当月交易笔数。

    规则本体 risk_rules.py，配置 config.yaml 顶层 `risk:` 段。
    **只读**：不写任何表、不下单。R1/R2/R3/R6 已接进做T建议闸门（命中即拦截
    或夹股），R4/R5 只在这里提示。
    """
    rk = _risk_conf()
    if not rk.get("enabled", True):
        return {"enabled": False, "note": "风控硬规则已关闭（config.yaml 顶层 risk.enabled）"}
    try:
        rows = _holdings_with_pnl(_derive_holdings())
    except Exception as exc:               # noqa: BLE001
        return {"enabled": True, "error": "取持仓失败：%s" % str(exc)[:120]}
    ctx = _risk_ctx()
    month = ctx.get("month") or datetime.now().strftime("%Y-%m")
    trades = []
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""SELECT trade_date, side, shares, price FROM sa_trades
                            WHERE to_char(trade_date, 'YYYY-MM') = %s
                            ORDER BY trade_date""", (month,))
            trades = [{"trade_date": r[0], "side": r[1], "shares": r[2],
                       "price": r[3]} for r in cur.fetchall()]
    except Exception as exc:               # noqa: BLE001
        print("[risk] 读当月流水失败: %s" % str(exc)[:100])
    out = risk_rules.audit(rows, trades, rk, month=month,
                           total_cny=_risk_total_cny(rows))
    # 闸门**实际拦过什么**：从做T判断日志里数真实命中（detail 带 risk_hits）。
    # 页面光说「已接进闸门」是声称，这里给能查到的证据 —— 拦了哪条规则、
    # 拦了几次、拦的是哪只票。日志表不存在/查不到就留空，绝不假装有数据。
    out["gates"] = _risk_gate_evidence(days=max(1, min(int(days), 30)))
    out["config"] = rk
    out["fx_hkd"] = ctx.get("fx_hkd")
    out["note"] = ("只读体检，不会下单；R1/R2/R3/R6 已接进做T建议闸门"
                   "（命中即拦截或夹股），R4/R5 只提示")
    return out


@app.get("/api/advice-followup")
def advice_followup_report(days: int = 60):
    """建议 vs 实际操作统计（2026-11-15 用户需求）。

    三步（纯逻辑在 advice_followup.py，有单测）：
      1. 近 N 天「动作类」建议（高抛/买回/减仓/止损）聚合成**信号**——
         引擎连续刷，同一条件落库上百行，必须先归并；
      2. 信号日 +3 自然日内有同方向实盘成交 = 已采纳（一笔成交只算一次）；
      3. 差额：已采纳按**实际成交价**算「照做 vs 不做」，未采纳按**信号价×
         建议股数**算反事实；评估基准 = 最新现价。港股 HKD 折 CNY 汇总。
    """
    import datetime as _dt
    days = max(1, min(int(days), 180))
    try:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""SELECT code, name, action, price, movable, base_shares,
                                  detail, why, trade_date, created_at
                             FROM sa_t_advisory_log
                            WHERE action = ANY(%s)
                              AND created_at > now() - (%s || ' days')::interval
                            ORDER BY created_at""",
                        (list(advice_followup.ACTIONABLE), str(days)))
            adv_rows = [dict(r) for r in cur.fetchall()]
            cur.execute("""SELECT code, side, shares, price, trade_date
                             FROM sa_trades
                            WHERE trade_date::date > current_date - %s
                            ORDER BY trade_date, id""", (days + 10,))
            trades = [dict(r) for r in cur.fetchall()]
    except Exception as exc:                       # noqa: BLE001
        return {"error": "查询失败: %s" % str(exc)[:160],
                "summary": None, "signals": []}
    signals = advice_followup.group_signals(adv_rows)
    advice_followup.match_followed(signals, trades)
    # 现价 + 币种：走 101 行情（与持仓页同源）；港股乘汇率折 CNY
    codes = sorted({s["code"] for s in signals})
    quotes = fetch_quotes(codes) if codes else {}
    rate = _hkd_cny_rate() if any(
        (quotes.get(c) or {}).get("market") == "hk" for c in codes) else 1.0
    now_prices = {}
    for s in signals:
        q = quotes.get(s["code"]) or {}
        s["is_hk"] = q.get("market") == "hk"
        px = q.get("price")
        if isinstance(px, (int, float)) and px > 0:
            now_prices[s["code"]] = px
    advice_followup.evaluate(signals, now_prices, rate)
    # detail 太大不外发；渲染需要的字段单独挑出来
    out = []
    for s in sorted(signals, key=lambda x: x.get("time") or "", reverse=True):
        out.append({k: s.get(k) for k in (
            "code", "name", "action", "dir", "date", "time", "price",
            "suggest_shares", "followed", "trade_shares", "trade_price",
            "eval_src", "eval_shares", "eval_price", "now_price",
            "is_hk", "gain", "gain_cny", "rows", "why")})
    return {
        "summary": advice_followup.summarize(signals),
        "signals": out,
        "fx_hkd_cny": round(rate, 4) if rate != 1.0 else None,
        "window_days": days,
    }


# ---------------- 账户级真实锚点（真实现金 / 总参考收益） ----------------
# 账号在 2026-09-09 才开始进 sa_trades，之前的本金与盈亏没录入系统；
# 这两个手填值是后续所有复盘的基准，未录入时为 None，绝不默认 0。

class AccountAnchorIn(BaseModel):
    cash_cny: float | None = Field(default=None, ge=0, description="当前真实现金，折 CNY")
    reference_pnl_cny: float | None = Field(default=None, description="账号实际累计总盈亏，折 CNY，可负")
    note: str = Field(default="", max_length=120)
    asof_date: str = Field(default="", max_length=10,
                           description="锚点基准日 YYYY-MM-DD，空=今天；此日之后的买卖自动联动")


def _net_trade_flow_cny(asof: str, fx: float) -> float:
    """asof 之后的实盘净现金流（Σ卖−Σ买，折 CNY）。港股 5 位码按汇率折算。"""
    if not asof:
        return 0.0
    total = 0.0
    with get_conn() as conn, conn.cursor() as cur:
        # 2026-11-20 时间戳升级：严格大于基准「日」的口径不变（::date 截断）。
        # 不加 ::date 的话基准日当天的盘中流水会被多算进「基准日之后」。
        cur.execute("SELECT side, shares, price, code FROM sa_trades WHERE trade_date::date > %s::date",
                    (asof,))
        for side, shares, price, code in cur.fetchall():
            amt = float(shares) * float(price)
            if len(str(code)) == 5:      # 港股 5 位码（02513），A 股 6 位
                amt *= fx
            total += amt if side == "sell" else -amt
    return round(total, 2)


def _account_view() -> dict:
    """锚点 + 系统推算值对齐（持仓市值 / 系统累计盈亏取同一套 /api/holdings 口径）。

    2026-11-14 起：锚点带基准日(asof_date)，基准日之后的 sa_trades 净现金流与
    broker_cash 出入金自动叠加——记一笔买入现金就少、卖出现金就多，
    账号真实总资产与实时参考收益随每笔实盘买卖联动，锚点本身不用重录。
    """
    rows = _holdings_with_pnl(_derive_holdings())
    mv = sum(p.get("market_value_cny") or 0 for p in rows)
    sysp = sum(p.get("total_pnl_cny") or 0 for p in rows)
    anchors = account_anchors.load_store()
    fx, fx_source = _ts_fx()
    flow = ext = 0.0
    asof = anchors.get("asof_date")
    if asof and anchors.get("cash_cny") is not None:
        flow = _net_trade_flow_cny(asof, fx)
        ext = broker_cash.net_in_range(broker_cash.list_flows(),
                                       start=asof, fx=fx).get("net_cny", 0.0)
    return {"anchors": anchors, "fx_hkd": round(fx, 4), "fx_source": fx_source,
            "computed": account_anchors.compute(anchors, mv, sysp, flow, ext)}


@app.get("/api/account-anchors")
def account_anchors_get():
    v = _account_view()
    return {"ok": True, **v, "status": account_anchors.status(),
            "hint": "账号在 9-9 之前没录入系统；真实现金与总参考收益是手填的账户级基准，"
                    "未录入时相关字段为 null（不拿 0 冒充真实数据）。"}


@app.put("/api/account-anchors")
def account_anchors_put(body: AccountAnchorIn):
    # 先取当前系统累计盈亏当快照：把「未覆盖缺口」钉死在录入时点，
    # 之后新记的买卖/行情涨跌通过 (系统盈亏现在值 − 快照) 滚进实时参考收益。
    rows = _holdings_with_pnl(_derive_holdings())
    sysp = round(sum(p.get("total_pnl_cny") or 0 for p in rows), 2)
    asof = body.asof_date.strip() or datetime.now().strftime("%Y-%m-%d")
    try:
        saved = account_anchors.save(body.cash_cny, body.reference_pnl_cny,
                                     body.note, asof, sysp)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（锚点现金是整条曲线的基准）
    v = _account_view()
    return {"ok": True, "anchors": saved, "computed": v["computed"]}


# ---- 每日账户真实总资产曲线（2026-11-20）----
# 在线日K按代码缓存：一次取 250 根覆盖期初（2026-01-09，约 215 个交易日）以来的
# 全历史 —— 2026-11-22 盈亏日历要回补 1~4 月，160 根只回溯到 ~2026-04 会缺价。
# 本地 sa_market_kline 停在 2026-09-30（11 月无数据），A 股价格只能走 101 /kline；
# 统一两市都走在线，口径一致（前复权收盘价）。
_DA_KLINE_CACHE: dict = {}
_DA_KLINE_LOCK = threading.Lock()
_DA_KLINE_TTL = 1800.0


def _da_kline(code: str) -> list[str]:
    now = time.time()
    with _DA_KLINE_LOCK:
        hit = _DA_KLINE_CACHE.get(code)
        if hit and now - hit[0] < _DA_KLINE_TTL:
            return hit[1]
    lines = _em_kline_fields(_tx_symbol(code), 250, "f51,f53")
    with _DA_KLINE_LOCK:
        _DA_KLINE_CACHE[code] = (now, lines)
    return lines


@app.get("/api/daily-assets")
def daily_assets_get(month: str = "", check: int = 1):
    """当月每日账户真实总资产（折人民币）+ 峰值。month=YYYY-MM，空=当月。

    严格走账户锚点口径：真实总资产 = 当日持仓市值 + 当日真实现金；
    真实现金从锚点现金按已录入流水/出入金逐日回溯或前推，不拿系统推算值冒充。
    """
    fx, fx_source = _ts_fx()
    today = datetime.now().strftime("%Y-%m-%d")
    # 账户锚点视图只拉一次：既给今日实时市值做精度覆盖，也给终点做对齐校验。
    try:
        computed = (_account_view().get("computed") or {})
    except Exception:
        computed = {}
    deps = {
        "today": lambda: today,
        "fx": lambda: fx,
        "load_anchors": account_anchors.load_store,
        "query_trades": lambda end: _query_trades(end=end),
        "list_flows": broker_cash.list_flows,
        "kline": _da_kline,
        "today_mv_cny": lambda: computed.get("holdings_mv_cny"),
    }
    out = daily_assets.build_series(deps, month=month.strip() or None, today=today)
    out["fx_source"] = fx_source
    out["pnl_gap_cny"] = computed.get("pnl_gap_cny")
    if check and out.get("ready") and out.get("rows"):
        # 当前月的末行 = 账户最新状态，应贴近 /api/account-anchors 的 real_assets_cny
        # （实时市值覆盖后逐分一致）。历史月的末行不是当前状态，不做这种对齐比较。
        if (month.strip() or today[:7]) != today[:7]:
            out["anchor_check"] = {"skipped": "历史月份不与当前账户卡片对齐"}
        else:
            try:
                ref = computed.get("real_assets_cny")
                last = out["rows"][-1]
                out["anchor_check"] = {
                    "date": last["date"],
                    "series_total_cny": last["total_cny"],
                    "account_real_assets_cny": ref,
                    "diff_cny": None if ref is None else round(last["total_cny"] - float(ref), 2),
                }
            except Exception as exc:
                out["anchor_check"] = {"error": str(exc)}
    return {"ok": True, **out}


# ---- 日内总资产曲线（2026-11-28）：某交易日盘中的总资产变化 ----
# 口径与日级逐字一致（持仓×分钟价 + 真实现金），盘中成交按 sa_trades 时刻
# 精确分段（无时刻老成交归 09:30）。价格源：今天=101 分时 1 分钟（A+HK）；
# 历史=5 分钟K（A 股新浪经101，港股东财直连 best-effort，缺价票点名剔除）。

def _intraday_minute_prices(codes: list[str], date: str, today: str,
                            klt: int) -> dict[str, list[tuple]]:
    """并发取分钟价序列。今天走分时（1 分钟，A+HK）；历史走分钟K落库表。"""
    from concurrent.futures import ThreadPoolExecutor
    out: dict[str, list[tuple]] = {}
    if not codes:
        return out
    is_today = (date == today)

    def _one(code: str) -> tuple[str, list[tuple]]:
        try:
            if is_today:
                res = market_data.fetch_tx_trends(code)
                pts = [(str(p.get("t") or ""), float(p.get("price") or 0))
                       for p in (res.get("points") or [])]
                return code, pts
            src = "local" if _market_of(code) == "hk" else "remote"
            conn = get_conn()
            try:
                res = kline_candle.build_candle(
                    {"fetch": _fetch_minute_kline, "names": _stock_names},
                    code, klt, date, today=today, conn=conn, src=src)
                conn.commit()
            finally:
                conn.close()
            if not res.get("ok"):
                # 回退：腾讯 5 日 1 分钟分时（2026-12-17）。
                # 老问题：历史港股分钟K 在 101 取不到（东财被封）→ 港股整只被剔除
                # → 曲线只剩 24% 仓位，「较昨收」直接是垃圾数字（12-16 实测 -409,605）。
                tx = _tx_day_minute(code).get(date) if not is_today else []
                if tx:
                    return code, tx
                return code, []
            return code, [(str(b.get("t") or ""), float(b.get("c") or 0))
                          for b in (res.get("bars") or [])]
        except Exception as exc:                      # noqa: BLE001
            print("[intraday-assets] %s 分钟价取数失败（剔除）：%s"
                  % (code, str(exc)[:90]), flush=True)
            return code, []

    with ThreadPoolExecutor(max_workers=min(8, len(codes))) as pool:
        for fut, code in ((pool.submit(_one, c), c) for c in codes):
            try:
                _, pts = fut.result(timeout=180)      # _one 返回 (code, pts)
                out[code] = pts
            except Exception:                         # noqa: BLE001
                out[code] = []
    return out


# ---- 每日总资产的盘中最高/最低（2026-12-17）----
# 逐日「当日总资产曲线」的极值：日级曲线每天只有一个收盘点，看不出盘中到过多高、
# 砸到多低（12-15 就是典型：收盘 -14,393，盘中一度是红的）。
# 口径与 /api/intraday-assets 同一套重演（intraday_range.build_day 直接复用
# intraday_assets.build_intraday），差别只在「取哪几天、落不落库」。
# ⚠️ 价格只读库里的 5 分钟K（sa_kline_minute），**不联网**：
#    历史港股分钟K 在 101 拿不到（东财出口被封）→ 缺价票被剔除 → 极值不可信
#    → price_complete=false，接口按「不完整」返回，前端不显示数字。
#    补数：本机跑 scripts/backfill_minute_kline.py --month YYYY-MM（东财本机可达）。


def _range_db_minute_prices(conn, codes, date: str) -> dict:
    """库里某日 5 分钟K（不联网）：{code: [(hhmm, close)]}。"""
    if not codes or conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, bar_time::text, close::float8 FROM sa_kline_minute"
                " WHERE klt = 5 AND bar_time::date = %s::date AND code = ANY(%s)"
                " ORDER BY code, bar_time", (date, list(codes)))
            rows = cur.fetchall()
    except Exception:                      # noqa: BLE001
        return {}
    out: dict[str, list] = {}
    for code, bt, c in rows:
        out.setdefault(str(code), []).append((str(bt)[11:16], float(c)))
    return out


# ---- 腾讯 5 日 1 分钟分时（2026-12-17）----
# 为什么需要它：101 出口东财被封 → 历史**港股**分钟K取不到（新浪只有 A 股）；
# 港股没了，整条曲线只剩 24% 仓位，「盘中最高/最低」直接失真。
# 腾讯 web.ifzq.gtimg.cn/appstock/app/day/query 给最近 5 个交易日的 1 分钟分时，
# A 股 + 港股都可用，而且**与盘中『日内』视图同源**（那边也是腾讯分时）——
# 所以近 5 个交易日的极值能和用户当时在页面上看到的曲线对上。
# 覆盖不到的日子（更早的）仍走库里 5 分钟K（需本机回填分钟K，见 scripts/）。
_TX_DAY_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
_TX_DAY_CACHE: dict = {}
_TX_DAY_LOCK = threading.Lock()
_TX_DAY_TTL = 300.0


def _tx_day_minute(code: str, timeout: int = 20) -> dict:
    """腾讯 5 日分时 → {date: [(hhmm, price)]}；取不到返回 {}。"""
    now = time.time()
    with _TX_DAY_LOCK:
        hit = _TX_DAY_CACHE.get(code)
        if hit and now - hit[0] < _TX_DAY_TTL:
            return hit[1]
    out: dict[str, list] = {}
    try:
        import requests as _rq
        sess = _rq.Session()
        sess.trust_env = False
        # ⚠️ 腾讯要**带市场前缀**的符号：hk02513 / sz002029 / sh600839。
        # 传裸代码（"02513"）不会报错，只会返回空 data —— 排查时很费时间。
        sym = _tx_symbol(code)
        resp = sess.get(_TX_DAY_URL, params={"code": sym}, timeout=timeout,
                        headers={"User-Agent": "Mozilla/5.0",
                                 "Referer": "https://gu.qq.com/"})
        resp.raise_for_status()
        node = ((resp.json() or {}).get("data") or {}).get(sym) or {}
        for day in (node.get("data") or []):
            ds = str(day.get("date") or "")
            if len(ds) < 8:
                continue
            d = "%s-%s-%s" % (ds[:4], ds[4:6], ds[6:8])
            pts = []
            for line in (day.get("data") or []):
                p = str(line).split()
                if len(p) < 2:
                    continue
                try:
                    px = float(p[1])
                except ValueError:
                    continue
                if px <= 0:
                    continue
                pts.append(("%s:%s" % (p[0][:2], p[0][2:4]), px))
            if pts:
                out[d] = pts
    except Exception as exc:                  # noqa: BLE001
        print("[intraday-range] 腾讯分时取数失败 %s: %s" % (code, str(exc)[:80]), flush=True)
        out = {}
    with _TX_DAY_LOCK:
        _TX_DAY_CACHE[code] = (now, out)
    return out


def _range_minute_prices(conn, codes, date: str) -> tuple:
    """当日每只票的分钟价 + 来源统计。

    顺序：**库里 5 分钟K 优先 → 腾讯 5 日 1 分钟分时兜底**。
    与 _intraday_minute_prices（『日内』曲线用的那个）**逐字同序**。

    为什么必须是同一个顺序（2026-12-17 实测踩到）：
    月表的「盘中最高/最低」是用户对『日内』视图那条曲线的极值 ——
    两条曲线对同一只票、同一时刻若取到不同的价（库里 5 分钟K 是复权价，
    腾讯 1 分钟是当时的成交价），极值就会对不上：12-16 实测库里口径
    583,385.87、腾讯口径 583,337.87，差 48 元。
    口径分裂 = 两个地方显示的数字对不上，用户无从判断该信哪个。

    返回 (prices, src_stats)：src_stats = {"db5m": n, "tx1m": n, "missing": [codes]}。
    """
    prices: dict[str, list] = {}
    stats = {"db5m": 0, "tx1m": 0, "missing": []}
    db = _range_db_minute_prices(conn, codes, date)
    for code in codes:
        # 库里 5 分钟K 优先（与『日内』曲线同序、且是前复权价）
        if db.get(code):
            prices[code] = db[code]
            stats["db5m"] += 1
            continue
        # 腾讯 5 日 1 分钟分时兜底：港股在 101 上取不到分钟K（东财出口被封），
        # 近 5 个交易日靠它才拿得到全仓。
        tx = _tx_day_minute(code).get(date)
        if tx:
            prices[code] = tx
            stats["tx1m"] += 1
            continue
        stats["missing"].append(code)
    return prices, stats


def _intraday_range_calc(conn, full_trades, rows, idx, d: str, fx: float,
                         today: str) -> dict:
    """算某一天的盘中极值（价格只读库里的 5 分钟K）。"""
    i = idx[d]
    day_row = rows[i]
    prev_row = rows[i - 1] if i > 0 else None
    close_pos = daily_assets._daily_positions(full_trades, [d]).get(d, {})
    trades_on_day = []
    for t in full_trades:
        if str(t.get("trade_date") or "")[:10] != d:
            continue
        trades_on_day.append({
            "code": t.get("code"), "side": t.get("side"),
            "price": t.get("price"), "shares": t.get("shares"),
            "hhmm": str(t.get("trade_date") or "")[11:16],
            "is_hk": intraday_assets.is_hk_code(t.get("code")),
        })
    codes = sorted(set(close_pos) | {t["code"] for t in trades_on_day if t.get("code")})
    prices, src = _range_minute_prices(conn, codes, d)
    deps = {
        "trades_on_day": lambda: trades_on_day,
        "close_positions": lambda: close_pos,
        "close_cash_cny": lambda: float(day_row.get("cash_cny") or 0.0),
        "prev_close_total_cny": lambda: (float(prev_row["total_cny"]) if prev_row else None),
        "minute_prices": lambda code: prices.get(code) or [],
        "fx": lambda: fx,
        "now_hhmm": (lambda: datetime.now().strftime("%H:%M")) if d == today else None,
        "codes_total": len(codes),
    }
    row = intraday_range.build_day(deps, d)
    # 价格来源写进 notes：库里 5 分钟K 与腾讯 1 分钟分时是两种口径，
    # 页面要能让人知道这一天的极值是哪种价格算出来的。
    row["notes"] = list(row.get("notes") or []) + [
        "价格来源：腾讯1分钟分时 %d 只（同源，优先）/ 库5分钟K %d 只（兜底）"
        % (src.get("tx1m", 0), src.get("db5m", 0))]
    row["price_source"] = "tx1m=%d,db5m=%d" % (src.get("tx1m", 0), src.get("db5m", 0))
    return row


@app.get("/api/intraday-range")
def intraday_range_get(month: str = "", date: str = ""):
    """每日总资产的盘中最高/最低（逐日，折人民币）。

    month=YYYY-MM → 该月逐日的盘中极值（已落库直接读；分钟K齐的现算并落库）
    date=YYYY-MM-DD → 只算这一天
    覆盖不全的日子不落库、不给数字，只在 pending 里点名缺哪几只票。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    d = (date or "").strip()
    if d and not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD")
    m = (month or "").strip() or (d[:7] if d else today[:7])
    if not re.match(r"^\d{4}-\d{2}$", m):
        raise HTTPException(400, "month 格式应为 YYYY-MM")
    if d and d > today:
        raise HTTPException(400, "date 不能晚于今天")

    fx, fx_source = _ts_fx()
    full_trades = _query_trades(end="2100-01-01")
    deps = {
        "today": lambda: today,
        "fx": lambda: fx,
        "load_anchors": account_anchors.load_store,
        "query_trades": lambda end: full_trades,
        "list_flows": broker_cash.list_flows,
        "kline": _da_kline,
    }
    try:
        series = daily_assets.build_series(deps, month=m, today=today)
    except Exception as exc:
        raise HTTPException(500, "日级曲线计算失败：%s" % str(exc)[:120])
    if not series.get("ready"):
        return {"ok": True, "ready": False, "month": m, "rows": [], "pending": [],
                "error": series.get("error") or "日级曲线不可用",
                "notes": list(series.get("notes") or [])}
    rows = series.get("rows") or []
    idx = {str(r["date"])[:10]: i for i, r in enumerate(rows)}

    out_rows, pending = [], []
    conn = get_conn()
    try:
        try:
            with conn.cursor() as cur:
                cur.execute(intraday_range.DDL)   # psycopg2 没有 conn.execute()
            conn.commit()
        except Exception:                  # noqa: BLE001  表已存在/权限不足
            conn.rollback()
        cached = intraday_range.load_month(conn, m)
        for r in rows:
            dd = str(r["date"])[:10]
            if d and dd != d:
                continue
            row = cached.get(dd)
            # 半成品不算数（2026-12-17）：盘中被 /api/intraday-assets 存下的
            # 当天快照（basis 是 A10:30 这类）必须重算 —— 否则收盘后再看月表，
            # 看到的还是上午那一版极值。
            if row is not None and not intraday_range.is_final_basis(row.get("basis")):
                row = None
            if row is None:
                row = _intraday_range_calc(conn, full_trades, rows, idx, dd, fx, today)
                if not row.get("ready"):
                    pending.append({"date": dd, "reason": row.get("error") or "该日无分钟数据"})
                    continue
                if not row.get("price_complete"):
                    miss = row.get("missing_codes") or []
                    pending.append({"date": dd,
                                    "reason": "分钟K不全，缺 %d 只（已剔除，数字不可信）" % len(miss),
                                    "missing_codes": miss})
                    continue
                intraday_range.save_row(conn, row)
                conn.commit()
            out_rows.append(intraday_range.json_row(row))
    finally:
        conn.close()

    notes = [
        "盘中最高/最低 = 当日总资产曲线（含真实现金）的极值，口径与『日内』视图完全一致",
        "价格：库里 5 分钟K（sa_kline_minute）；近 5 个交易日缺失时用腾讯 1 分钟分时（与盘中『日内』同源）",
        "末点基准 A15:00 = 只有A股收盘价，HK16:00 = 港股也收盘",
        "覆盖不全的日子不给数字（缺价票会被剔除，剔除后的极值不可信）",
    ]
    return {"ok": True, "ready": True, "month": m, "date": d or None,
            "rows": out_rows, "pending": pending, "fx": fx, "fx_source": fx_source,
            "notes": notes}


def _intraday_range_conf() -> dict:
    """intraday_range 段（config.yaml 顶层）：盘中最高/最低的自动落库开关。"""
    c = _conf_section("intraday_range") or {}
    return {"enabled": bool(c.get("enabled", True)),
            "capture_time": str(c.get("capture_time") or "16:15")}


def _intraday_range_capture_once(limit_days: int = 5) -> dict:
    """补算并落库最近几个交易日的盘中极值（收盘后调用）。

    为什么必须有这个：腾讯 1 分钟分时**只给最近 5 个交易日**，库里 5 分钟K
    只有回填过的日子才有 —— 哪天没人打开面板，过了窗口那天的盘中最高/最低
    就**永久算不出来**（页面只能显示「—」）。所以每天收盘后主动补齐，
    容器某天没开也能在窗口内补回来。

    口径与页面完全一致：复用 intraday_range.build_day（→ intraday_assets.build_intraday），
    价格优先腾讯 1 分钟（与『日内』视图同源），库里 5 分钟K 兜底。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    months = [today[:7]]
    prev = (datetime.now() - timedelta(days=1)).strftime("%Y-%m")
    if prev not in months:
        months.append(prev)
    saved, skipped = [], []
    for m in months:
        fx, _ = _ts_fx()
        full_trades = _query_trades(end="2100-01-01")
        deps = {
            "today": lambda: today,
            "fx": lambda: fx,
            "load_anchors": account_anchors.load_store,
            "query_trades": lambda end: full_trades,
            "list_flows": broker_cash.list_flows,
            "kline": _da_kline,
        }
        try:
            series = daily_assets.build_series(deps, month=m, today=today)
        except Exception as exc:                       # noqa: BLE001
            print("[intraday-range] 日级曲线失败 %s: %s" % (m, str(exc)[:100]), flush=True)
            continue
        if not series.get("ready"):
            continue
        rows = series.get("rows") or []
        idx = {str(r["date"])[:10]: i for i, r in enumerate(rows)}
        targets = [str(r["date"])[:10] for r in rows][-max(1, limit_days):]
        conn = get_conn()
        try:
            try:
                with conn.cursor() as cur:
                    cur.execute(intraday_range.DDL)   # psycopg2 没有 conn.execute()
                conn.commit()
            except Exception:                          # noqa: BLE001
                conn.rollback()
            cached = intraday_range.load_month(conn, m)
            for dd in targets:
                old = cached.get(dd)
                if old and intraday_range.is_final_basis(old.get("basis")):
                    skipped.append(dd)
                    continue
                row = _intraday_range_calc(conn, full_trades, rows, idx, dd, fx, today)
                if not row.get("ready") or not row.get("price_complete"):
                    continue
                intraday_range.save_row(conn, row)
                conn.commit()
                saved.append(dd)
        finally:
            conn.close()
    return {"ok": True, "saved": saved, "skipped": skipped}


def _intraday_range_loop():
    """守护线程：收盘后自动补算并落库「盘中最高/最低」。

    每 5 分钟醒一次，到点（默认 16:15，港股 16:00 收）后当天跑一次；
    跑的是**最近 5 个交易日**（腾讯窗口）—— 容器某天没开也能在窗口内补回来。
    失败会重试（最多 12 次 ≈ 1 小时），避免一次网络抖动就丢掉一整天。
    """
    attempts: dict = {}
    while True:
        try:
            conf = _intraday_range_conf()
            if conf.get("enabled"):
                hhmm = _parse_hhmm(conf.get("capture_time"))
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                if hhmm and (now.hour, now.minute) >= hhmm:
                    tries = attempts.get(today, 0)
                    if tries < 12:
                        attempts[today] = tries + 1
                        try:
                            res = _intraday_range_capture_once()
                            if res.get("ok"):
                                if res.get("saved"):
                                    print("[intraday-range] 自动落库 %s" % res.get("saved"),
                                          flush=True)
                            else:
                                print("[intraday-range] 自动落库未成功: %s" % res.get("error"),
                                      flush=True)
                        except Exception as exc:        # noqa: BLE001
                            print("[intraday-range] 自动落库失败: %s" % str(exc)[:120], flush=True)
        except Exception:                              # noqa: BLE001
            pass
        time.sleep(300)


@app.get("/api/intraday-assets")
def intraday_assets_get(date: str = "", klt: int = 5):
    """某交易日的日内总资产变化（折人民币）。date=YYYY-MM-DD，默认今天。

    口径与 /api/daily-assets 逐字对齐：total(t)=Σ持仓(t)×价(t)×fx+真实现金(t)，
    持仓/现金按当日成交时刻精确分段。价格：今天=分时（1 分钟，A+HK）；
    历史=5 分钟K（A 股新浪、港股东财直连 best-effort）。
    """
    today = datetime.now().strftime("%Y-%m-%d")
    d = (date or "").strip() or today
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD")
    try:
        import datetime as _dt
        _dt.date.fromisoformat(d)      # 2026-13-01 过正则过不了这里
    except ValueError:
        raise HTTPException(400, "date 不是真实日历日：%s" % d)
    if d > today:
        raise HTTPException(400, "date 不能晚于今天")
    klt = int(klt or 5)
    if klt not in kline_candle.KLT_MINUTE:
        raise HTTPException(400, "klt 只支持 5/15/30/60")

    fx, fx_source = _ts_fx()
    full_trades = _query_trades(end="2100-01-01")
    # 日级行：当日现金（锚点口径）+ 上一交易日 total（较昨收基线）
    deps = {
        "today": lambda: today,
        "fx": lambda: fx,
        "load_anchors": account_anchors.load_store,
        "query_trades": lambda end: full_trades,
        "list_flows": broker_cash.list_flows,
        "kline": _da_kline,
    }
    try:
        series = daily_assets.build_series(deps, month=d[:7], today=today)
    except Exception as exc:
        raise HTTPException(500, "日级曲线计算失败：%s" % str(exc)[:120])
    if not series.get("ready"):
        return {"ok": True, "ready": False,
                "error": series.get("error") or "日级曲线不可用",
                "date": d, "notes": list(series.get("notes") or [])}
    rows = series.get("rows") or []
    idx = next((i for i, r in enumerate(rows) if str(r["date"])[:10] == d), None)
    if idx is None:
        return {"ok": True, "ready": False, "date": d,
                "error": "该日期不在日级曲线里（非交易日或早于首笔流水）",
                "notes": ["日级曲线存在 %s~%s 共 %d 个交易日"
                          % (rows[0]["date"][:10], rows[-1]["date"][:10], len(rows))
                          if rows else "日级曲线为空"]}
    day_row, prev_row = rows[idx], (rows[idx - 1] if idx > 0 else None)

    # 当日收盘持仓 + 当日成交（带时刻）
    close_pos = daily_assets._daily_positions(full_trades, [d]).get(d, {})
    trades_on_day = []
    for t in full_trades:
        if str(t.get("trade_date") or "")[:10] != d:
            continue
        trades_on_day.append({
            "code": t.get("code"), "side": t.get("side"),
            "price": t.get("price"), "shares": t.get("shares"),
            "hhmm": str(t.get("trade_date") or "")[11:16],
            "is_hk": intraday_assets.is_hk_code(t.get("code")),
        })
    held = sorted(set(close_pos) | {t["code"] for t in trades_on_day
                                    if t.get("code")})
    prices = _intraday_minute_prices(held, d, today, klt)
    is_today = (d == today)
    deps2 = {
        "trades_on_day": lambda: trades_on_day,
        "close_positions": lambda: close_pos,
        "close_cash_cny": lambda: float(day_row.get("cash_cny") or 0.0),
        "prev_close_total_cny": lambda: (float(prev_row["total_cny"])
                                         if prev_row else None),
        "minute_prices": lambda code: prices.get(code) or [],
        "fx": lambda: fx,
        "now_hhmm": (lambda: datetime.now().strftime("%H:%M")) if is_today else None,
    }
    out = intraday_assets.build_intraday(deps2, d)
    # 顺带把当日极值落库：供「每日总资产」面板的盘中最高/最低用（覆盖不全不落库，
    # 免得把「剔除缺价票后的极值」当成结论写进库里）。
    try:
        if out.get("ready") and out.get("price_complete"):
            _rr = intraday_range.row_from_intraday(
                out, d, codes_total=len(set(close_pos) | {t["code"] for t in trades_on_day
                                                          if t.get("code")}))
            _rc = get_conn()
            try:
                with _rc.cursor() as _cur:
                    _cur.execute(intraday_range.DDL)   # psycopg2 没有 conn.execute()
                intraday_range.save_row(_rc, _rr)
                _rc.commit()
            finally:
                _rc.close()
    except Exception as exc:                      # noqa: BLE001
        print("[intraday-range] 当日极值落库跳过: %s" % str(exc)[:80], flush=True)
    out["fx"] = fx
    out["fx_source"] = fx_source
    out["source"] = ("分时（1 分钟，经101）" if is_today
                     else "分钟K（%d 分钟）" % klt)
    out["klt"] = None if is_today else klt
    out["day_cash_cny"] = day_row.get("cash_cny")
    out["day_total_cny"] = day_row.get("total_cny")
    out["prev_close_date"] = (str(prev_row["date"])[:10] if prev_row else None)
    out["is_today"] = is_today
    return {"ok": True, **out}


# ---- 盈亏日历（2026-11-22）：每日/每月投资盈亏，落库 + 写入触发重算 ----
# 口径（用户裁决）：day_pnl = 总资产日变动 − 区间净出入金（入金不算盈利）。
# 历史月走落库 fast path；当前月实时算、闭盘行落库；交易/流水/锚点的 9 个
# 写入端点成功后调 daily_pnl.invalidate 全量清，下次访问按月懒重算并向后回补。

def _daily_pnl_deps(today: str, need_account: bool = True):
    """与 /api/daily-assets 同一条 deps 线（锚点口径 + 在线日K + 实时市值覆盖）。

    need_account=False 供历史月归因用：只读落库/回补，不需要 /api/account-anchors
    的实时市值（_account_view 会拉行情，历史月纯属浪费）。
    """
    fx, fx_source = _ts_fx()
    computed = {}
    if need_account:
        try:
            computed = (_account_view().get("computed") or {})
        except Exception:
            computed = {}
    deps = {
        "today": lambda: today,
        "fx": lambda: fx,
        "load_anchors": account_anchors.load_store,
        "query_trades": lambda end: _query_trades(end=end),
        "list_flows": broker_cash.list_flows,
        "kline": _da_kline,
        "today_mv_cny": lambda: computed.get("holdings_mv_cny"),
    }
    return deps, fx_source


@app.get("/api/daily-pnl")
def daily_pnl_get(month: str = ""):
    """盈亏日历：某月每日投资盈亏（历史月落库直读，未落库则计算+回补+落库）。"""
    today = datetime.now().strftime("%Y-%m-%d")
    deps, fx_source = _daily_pnl_deps(today)
    conn = get_conn()
    try:
        out = daily_pnl.build_month(deps, conn, month.strip() or None, today=today)
        conn.commit()
    finally:
        conn.close()
    out["fx_source"] = fx_source
    return out


@app.get("/api/daily-pnl/months")
def daily_pnl_months():
    """已落库月份的月度盈亏聚合（年览条）。只读落库表，不触发计算。"""
    conn = get_conn()
    try:
        rows = daily_pnl.load_all_rows(conn)
    finally:
        conn.close()
    return {"ok": True, "months": daily_pnl.monthly_aggregates(rows)}


@app.post("/api/daily-pnl/recompute")
def daily_pnl_recompute(month: str = ""):
    """强制重算某月（fx 漂移 / 手工刷新用）。month=YYYY-MM，空=当月。"""
    today = datetime.now().strftime("%Y-%m-%d")
    m = month.strip() or today[:7]
    deps, fx_source = _daily_pnl_deps(today)
    conn = get_conn()
    try:
        daily_pnl.delete_month(conn, m)
        conn.commit()
        out = daily_pnl.build_month(deps, conn, m, today=today)
        conn.commit()
    finally:
        conn.close()
    out["fx_source"] = fx_source
    out["recomputed"] = m
    return out


# ---- 月度逐股盈亏归因（2026-11-24）：为什么这个月亏/赚，哪几只票造成的 ----
# 口径（用户裁决）：个股本月盈亏 = 期末市值 − 期初市值 + 期间净卖出（卖出为正）；
# 所有票加总 = /api/daily-pnl 的当月合计。历史月用落库时冻结的 fx，不拿今天汇率重算。
@app.get("/api/pnl-attribution")
def pnl_attribution_get(month: str = ""):
    """月度逐股盈亏归因，与盈亏日历的月度合计逐分对账。"""
    today = datetime.now().strftime("%Y-%m-%d")
    m = (month.strip() or today[:7])
    if (len(m) != 7 or m[4] != "-" or not m[:4].isdigit() or not m[5:].isdigit()
            or not 1 <= int(m[5:]) <= 12):
        raise HTTPException(400, "month 格式应为 YYYY-MM")
    # 先拿盈亏日历的月度合计（历史月落库 fast path）；归因必须能对上这个数。
    deps, fx_source = _daily_pnl_deps(today, need_account=(m == today[:7]))
    conn = get_conn()
    try:
        cal = daily_pnl.build_month(deps, conn, m, today=today)
        conn.commit()
    finally:
        conn.close()
    if not cal.get("ok"):
        return {"ok": False, "month": m, "rows": [], "summary": None,
                "error": cal.get("error") or "该月没有可归因的数据",
                "notes": list(cal.get("meta", {}).get("notes") or [])}

    fx = cal.get("fx") or deps["fx"]()
    adeps = {
        "today": lambda: today,
        "fx": lambda: fx,
        "query_trades": lambda end: _query_trades(end=end),
        "kline": _da_kline,
        "names": _stock_names,
    }
    ref = (cal.get("summary") or {}).get("pnl_cny")
    out = pnl_attribution.build(adeps, m, today=today, reference_total=ref)
    out["fx_source"] = fx_source
    out["partial"] = (m == today[:7])     # 当月未收官：期末价是今天的盘中价
    out["daily_pnl"] = {
        "pnl_cny": ref,
        "persisted": cal.get("persisted"),
        "trading_days": (cal.get("summary") or {}).get("days"),
    }
    return out


# ---- 清仓模拟（2026-11-24）：某日收盘清仓 vs 现在，累计总盈亏 ----
# 口径 = 持仓页「累计总盈亏(系统)」：已实现 + 浮动，逐笔可复算；未计费用/汇兑。
# 清仓假设：按所选日收盘价一次性卖光，之后空仓不动。差额拆「纯行情 / 后续交易」。
@app.get("/api/liquidation-sim")
def liquidation_sim_get(date: str = ""):
    """某日收盘清仓的累计盈亏，以及比现在少亏/少赚多少。"""
    today = datetime.now().strftime("%Y-%m-%d")
    d = (date.strip() or today)
    if (len(d) != 10 or d[4] != "-" or d[7] != "-" or not d[:4].isdigit()
            or not d[5:7].isdigit() or not d[8:].isdigit()):
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD")
    try:
        datetime.strptime(d, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "date 不是有效日期")
    if d > today:
        raise HTTPException(400, "未来日期还没有行情，无法模拟")
    fx, fx_source = _ts_fx()
    deps = {
        "today": lambda: today,
        "fx": lambda: fx,
        "query_trades": lambda end: _query_trades(end=end),
        "kline": _da_kline,
        "quotes": _ts_now_prices,
        "names": _stock_names,
    }
    out = liquidation_sim.build(deps, d, today=today)
    out["fx_source"] = fx_source
    return out


# ---- 自选股区间波动对比（2026-11-23）：指定日期→现在的涨跌幅，多选 ----
# 基准价 = 日期收盘（trade_snapshot.parse_close_on，≤date 回看周末/节假日）；
# 现价 = 实时 quote（失败兜底 K 线末根）；K 线复用 _da_kline（250 根、双市场、30 分钟缓存）。

@app.get("/api/watchlist-fluctuation")
def watchlist_fluctuation(date: str = "", codes: str = ""):
    """区间波动对比：date=YYYY-MM-DD 基准日；codes 逗号分隔，空=全部自选。"""
    d = _parse_trade_date(date, "基准日期")
    if not d:
        raise HTTPException(400, "基准日期必填（YYYY-MM-DD）")
    today = datetime.now().strftime("%Y-%m-%d")
    if d > today:
        raise HTTPException(400, "基准日期不能晚于今天")
    if codes.strip():
        code_list = codes
    else:
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT code FROM sa_watchlist")
                code_list = [r[0] for r in cur.fetchall()]
        finally:
            conn.close()
    deps = {
        "klines": _da_kline,
        "quotes": fetch_quotes,
        "names": _stock_names,
    }
    return watch_fluct.build_comparison(deps, d, code_list, today=today)


# ---- 自选股常用均线（2026-11-23）：MA5/10/20/30/60，前复权收盘 ----
# 复用 _da_kline（250 根、进程缓存 30 分钟）+ watch_fluct.fetch_klines 并发；
# 前端在自选表渲染后异步回填（同量能列模式），不拖慢主表首屏。

@app.get("/api/watchlist-ma")
def watchlist_ma():
    """自选全部代码的常用均线（ma5/ma10/ma20/ma30/ma60，不足 N 根为 null）。"""
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code FROM sa_watchlist")
            codes = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    kmap = watch_fluct.fetch_klines(_da_kline, codes)
    ma_out = {}
    for c in codes:
        closes = [p for _, p in watch_fluct.parse_series(kmap.get(c))]
        ma_out[c] = {f"ma{n}": watch_fluct.ma_last(closes, n)
                     for n in (5, 10, 20, 30, 60)}
    return {"ok": True, "ma": ma_out}


# ---- 自选表区间涨幅列（2026-11-28）：今年以来 / 2024-09-24以来 / 距今年最高点 ----
# 基准日可设置（前端 localStorage 持久化，随请求传参）。2024-09-24 距今 ~2 年，
# 250 根的 _da_kline 不够回看，这里按基准日动态加深取数（date,close,high 一次拿齐），
# 缓存键含 days（改基准日→换深度→自动重拉），TTL 与 _da_kline 同 30 分钟。

_DA_KLINE_DEEP_CACHE: dict = {}          # (code, days) -> (ts, lines)


def _da_kline_full(code: str, days: int = 630) -> list[str]:
    """深历史日K "date,close,high"（f51,f53,f54）。新股只有上市以来的根数
    （基准日早于上市 → perf_row 给 None 不编造）；港股走同一 101 /kline 链路。"""
    days = max(260, min(int(days), 2000))
    now = time.time()
    key = (code, days)
    with _DA_KLINE_LOCK:
        hit = _DA_KLINE_DEEP_CACHE.get(key)
        if hit and now - hit[0] < _DA_KLINE_TTL:
            return hit[1]
    lines = _em_kline_fields(_tx_symbol(code), days, "f51,f53,f54")
    with _DA_KLINE_LOCK:
        _DA_KLINE_DEEP_CACHE[key] = (now, lines)
    return lines


@app.get("/api/watchlist-perf")
def watchlist_perf(d1: str = "", nodes: str = "", freq: str = "daily", dca: int = 100):
    """自选全部代码的区间涨幅：现价较 d1 基准收盘涨跌 + 政策节点对比 + 距高点 + 定投。

    d1 默认当年 1 月 1 日（= 较上年末收盘的 YTD 惯例）；nodes = JSON 数组
    [{"label","date"}]，924 行情/关税冲击/降两融等政策节点（2026-11-29 用户要求
    「924 是政策性救市节点，把重要政策日加入对比」），≤6 个，默认仅 924。
    freq = daily/weekly/monthly（每周/每月取第一个交易日收盘），dca = 每次定投股数。
    K 线深度按更早的基准日动态计算（日历日×0.75+40 根）。
    """
    d1 = (d1 or "").strip() or f"{datetime.now().year}-01-01"
    try:
        datetime.strptime(d1, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, f"基准日1格式或日历日期不对：{d1}")
    try:
        node_list = json.loads(nodes) if (nodes or "").strip() else []
        if not isinstance(node_list, list):
            raise ValueError("应为 JSON 数组")
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"nodes 参数不对：{exc}")
    node_list = [{"label": str(nd.get("label") or "")[:12],
                  "date": str(nd.get("date") or "").strip()}
                 for nd in node_list if isinstance(nd, dict)][:10]
    if not node_list:
        node_list = [{"label": "924以来", "date": "2024-09-24"}]
    for nd in node_list:
        try:
            datetime.strptime(nd["date"], "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, f"节点[{nd['label']}]格式或日历日期不对：{nd['date']}")
    freq = (freq or "daily").strip().lower()
    if freq not in ("daily", "weekly", "monthly"):
        raise HTTPException(400, f"定投频率只支持 daily/weekly/monthly：{freq}")
    if not (1 <= int(dca) <= 100000):
        raise HTTPException(400, f"定投每次股数应在 1~100000：{dca}")
    today = datetime.now().strftime("%Y-%m-%d")
    earliest = min([d1] + [nd["date"] for nd in node_list])
    span = (datetime.strptime(today, "%Y-%m-%d")
            - datetime.strptime(earliest, "%Y-%m-%d")).days
    days = max(270, min(int(span * 0.75) + 40, 2000))
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT code FROM sa_watchlist")
            codes = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()
    perf: dict = {}
    failed: list = []
    if codes:
        kmap = watch_fluct.fetch_klines(lambda c: _da_kline_full(c, days), codes)
        quotes = fetch_quotes(codes)
        for c in codes:
            rows = kmap.get(c) or []
            if not rows:
                failed.append(c)
                continue
            price = (quotes.get(c) or {}).get("price")
            row = watch_fluct.perf_row(rows, d1, node_list, price, freq=freq, dca=int(dca))
            row["currency"] = (quotes.get(c) or {}).get("currency")   # 定投投入/现值的币种
            perf[c] = row
    return {"ok": True, "d1": d1, "nodes": node_list, "days": days, "freq": freq, "dca": int(dca),
            "perf": perf, "failed": failed}


# ---- 分钟级蜡烛K线（2026-11-23）：具体股票 × 具体日期，落库 ----
# 数据链二选一（用户裁决「加开关：本地请求还是远程获取，默认远程」）：
#   src=remote（默认）：本机 → 101 /kline（source=sina 新浪 A 股分钟）→ 港股/1分钟无源报错；
#   src=local：本机直连东财 push2his（101 出口东财被封锁、本机实测可用）——
#              A+港均支持、任意历史日期（klt=1 仍仅最近交易日）。
# 两种模式落同一张 sa_kline_minute（source=sina/em），历史日期库命中即回。

_EM_PUSH_HOSTS = (
    "push2his.eastmoney.com", "63.push2his.eastmoney.com",
    "91.push2his.eastmoney.com", "48.push2his.eastmoney.com",
    "34.push2his.eastmoney.com", "7.push2his.eastmoney.com",
)
_EM_HOST_LOCK = threading.Lock()
_EM_HOST_OK: str | None = None   # 最近一次成功的镜像（放队首先试，CDN 封锁随机且会漂移）


def _fetch_minute_kline(code: str, klt: int, date: str, src: str = "remote"):
    """分钟K原始行。返回 {"lines": [...], "source": "sina"|"em"}。

    remote 走 101 data_service（服务端已按 beg/end 过滤到该日）。
    local 直连东财 push2his——**多镜像轮换**：东财反爬按 (镜像×市场×时间) 间歇性
    RST（2026-11-23 实测：主域上午通下午断、63 号镜像港股 5/5 稳定而 A 股不通），
    逐镜像试 + 成功宿主记忆 + 两轮退避；全失败提示切回远程。
    """
    secid = _em_secid(_tx_symbol(code))
    if not secid:
        raise ValueError(f"无法转 secid（code={code}）")
    if src == "local":
        import requests as _rq
        with _EM_HOST_LOCK:
            first = _EM_HOST_OK
        hosts = ([first] if first else []) + [h for h in _EM_PUSH_HOSTS if h != first]
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Referer": "https://quote.eastmoney.com/",
        }
        last_err: Exception | None = None
        for round_no in range(2):        # 反爬间歇性：全镜像败一轮后稍候再试一轮
            for h in hosts:
                try:
                    sess = _rq.Session()
                    sess.trust_env = False
                    resp = sess.get(f"https://{h}/api/qt/stock/kline/get", params={
                        "secid": secid, "klt": int(klt), "fqt": 1, "lmt": 400,
                        "fields1": "f1,f2,f3",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57",
                        "beg": date.replace("-", ""), "end": date.replace("-", ""),
                        "source": "pc",
                    }, headers=headers, timeout=12)
                    resp.raise_for_status()
                    lines = ((resp.json() or {}).get("data") or {}).get("klines") or []
                    if lines:
                        with _EM_HOST_LOCK:
                            globals()["_EM_HOST_OK"] = h
                        return {"lines": lines, "source": "em"}
                    last_err = RuntimeError(f"{h} 返回 0 根")
                except Exception as exc:     # noqa: BLE001  换下一个镜像继续
                    last_err = exc
            if round_no == 0:
                time.sleep(1.5)
        raise ValueError(f"东财直连全部镜像失败（反爬间歇性 RST，封锁按分钟级漂移："
                         f"稍后重试本地、或切回「远程」；已落库的日期不受影响）: {last_err}")
    resp = _svc_get("/kline", {"secid": secid, "days": 1023,
                               "klt": int(klt), "beg": date, "end": date,
                               "source": "sina"})
    return {"lines": resp.get("klines") or [], "source": "sina"}


@app.get("/api/kline-candle")
def kline_candle_get(code: str = "", date: str = "", klt: int = 5,
                     refresh: int = 0, src: str = "remote"):
    """分钟K线蜡烛图数据。code=A股(6位)/港股(5位)；date=YYYY-MM-DD；klt=5/15/30/60；
    src=remote（默认，经101新浪，仅A股）| local（直连东财，A+港、任意历史日期）。"""
    c = _normalize_code(code)
    if not c:
        raise HTTPException(400, "code 必填（A股 6 位 / 港股 5 位）")
    src = (src or "remote").strip().lower()
    if src not in ("remote", "local"):
        raise HTTPException(400, "src 只能是 remote（默认，经101）或 local（直连东财）")
    if _market_of(c) == "hk" and src != "local":
        raise HTTPException(400, "港股分钟K需 src=local（直连东财）：101 出口东财被封锁、"
                                 "新浪港股分钟接口不可用，101 侧无港股分钟源")
    d = _parse_trade_date(date, "日期")
    if not d:
        raise HTTPException(400, "date 必填（YYYY-MM-DD）")
    today = datetime.now().strftime("%Y-%m-%d")
    if d > today:
        raise HTTPException(400, "date 不能晚于今天")
    deps = {
        "fetch": _fetch_minute_kline,
        "names": _stock_names,
    }
    conn = get_conn()
    try:
        out = kline_candle.build_candle(deps, c, klt, d, today=today,
                                        refresh=bool(refresh), conn=conn, src=src)
        conn.commit()
    finally:
        conn.close()
    if not out.get("ok"):
        raise HTTPException(400, out.get("error") or "分钟K获取失败")
    return out


def _chip_volume_mult(code: str) -> int:
    """日K成交量的「手 -> 股」换算倍数。

    A 股日K成交量单位是**手**（1 手 = 100 股），港股是**股**。
    混用会让流通盘反推差 100 倍 —— 套牢股数/市值直接错到离谱。
    """
    c = str(code or "")
    if len(c) == 5 or c.startswith("hk"):
        return 1
    return 100


def _load_chip_bars(c: str, n_days: int):
    """取日K -> 筹码计算层的 bars。返回 (bars, source, partial)。"""
    import market_data as _md
    now = datetime.now()
    end = now.strftime("%Y-%m-%d")
    # 交易日 ≈ 日历天的 0.72 倍，再留 10 天余量（周末+节假日）
    start = (now - timedelta(days=int(n_days * 1.6) + 10)).strftime("%Y-%m-%d")
    try:
        rows = _md.fetch_kline(c, start, end, timeout=45)
    except Exception as exc:      # noqa: BLE001
        raise HTTPException(502, "日K取数失败 %s: %s" % (c, str(exc)[:160]))
    if not rows:
        raise HTTPException(404, "没有 %s 的日K数据（%s~%s）" % (c, start, end))
    partial = rows[0].pop("_partial", None) or []
    src = rows[0].get("source") or ""
    mult = _chip_volume_mult(c)
    bars = []
    for r in rows:
        tr = r.get("turnover_rate")
        vol = r.get("volume")
        try:
            vol = float(vol) if vol is not None else None
        except (TypeError, ValueError):
            vol = None
        bars.append({"date": r.get("trade_date"),
                     "high": r.get("high"), "low": r.get("low"),
                     "close": r.get("close"),
                     # f61 是**百分数**（0.22 = 0.22%），计算层只认分数
                     "turnover": (float(tr) / 100.0) if tr is not None else None,
                     # 统一换算成**股**（A 股手 -> 股 x100），供流通盘反推用
                     "volume_shares": (vol * mult) if vol is not None else None})
    return bars, src, partial


def _chip_quote(c: str):
    """实时现价 + 名称。取不到就返回 (None, "")。

    行情接口偶发失败（101 的 em 源被重置 / 超时），一次失败就让整份筹码
    报告少了股票名 —— 所以失败重试一次，再放弃。
    """
    price, name = None, ""
    for _ in range(2):
        try:
            q = (fetch_quotes([c]) or {}).get(c) or {}
            if q.get("price") and not q.get("error"):
                price = float(q["price"])
            if q.get("name"):
                name = str(q["name"]).strip()
            if price or name:
                break
        except Exception:         # noqa: BLE001
            pass
    return price, name


_CHIP_CACHE: dict = {}
_CHIP_CACHE_TTL = 300          # 5 分钟：日K不变，只有现价在动


def _chip_fetch(c: str, n_days: int):
    """取日K + 现价 + 名称，带内存缓存。

    缓存的是**取数**（bars/src/现价/名称），不是最终结果 ——
    取数要走 101 行情服务，实测 6~9 秒，是整条链路的瓶颈；
    筹码计算本身是本地 numpy，不到 1 秒，所以每次都重算更准（现价实时）。
    """
    import time
    key = (c, n_days)
    hit = _CHIP_CACHE.get(key)
    if hit and (time.time() - hit[0]) <= _CHIP_CACHE_TTL:
        return hit[1]
    bars, src, partial = _load_chip_bars(c, n_days)
    cur_price, qname = _chip_quote(c)
    val = (bars, src, partial, cur_price, qname)
    _CHIP_CACHE[key] = (time.time(), val)
    return val


@app.get("/api/chip-distribution")
def chip_distribution_get(code: str = "", days: int = 250):
    """筹码分布（成本分布）：获利比例 / 平均成本 / 90%-70% 成本区间 / 筹码峰 / 密集区。

    口径（**自算**，不是抄官方接口）：三角分布 + 换手率衰减，前复权价，
    窗口默认 250 根日 K（≈1 年）。换手率取日 K 的 f61（经 101 data_service），
    **不是**交易所逐笔成交还原 —— 密集区是概率密度，不是真实持仓成本。
    code：A 股 6 位 / 港股 4-5 位；美股无换手率口径，不支持。
    """
    import chip_distribution as chip
    c = _normalize_code(code)
    if c.startswith("us"):
        raise HTTPException(400, "美股暂不支持筹码分布（缺换手率口径，衰减模型不成立）")
    try:
        n_days = max(30, min(int(days or 250), 1200))
    except (TypeError, ValueError):
        n_days = 250
    bars, src, partial, cur_price, qname = _chip_fetch(c, n_days)
    out = chip.compute_chip_distribution(bars, code=c, price=cur_price)
    if not out.get("ok"):
        raise HTTPException(400, out.get("error") or "筹码分布计算失败")
    # 名字优先用实时行情（101 /quote，毫秒级）。
    # _stock_names 只覆盖**自选股表**，非自选股会返回代码本身；而且它连远程共享
    # 云库（单次往返 ~65ms，连接慢时能拖几秒）—— 放在后面当兜底，不做主路径。
    nm = qname
    if not nm:
        try:
            nm = (_stock_names([c]) or {}).get(c) or ""
        except Exception:         # noqa: BLE001
            nm = ""
    if nm and nm != c:
        out["name"] = nm
    out["source"] = src
    out["notes"] = list(partial)
    out["window_days"] = n_days
    out["free_float_note"] = ("流通盘按『成交量/换手率』逐日反推取中位数"
                              "（窗口内历史中位值，非交易所登记口径）")
    out["disclaimer"] = "筹码分布为模型估算（三角分布+换手率衰减），非交易所真实持仓成本"
    # 修正层（需求 id=10）：十大股东 + 股东户数 → 对成本区间做校正。
    # 取不到数据就如实说，**绝不影响上面模型输出的读数**。
    try:
        import chip_correction as chipfix
        hr = _holder_research(c)
        base = dict(out)
        corr = chipfix.correct_chip_distribution(
            base, holders=hr.get("holders") or [],
            holder_counts=hr.get("counts") or [],
            code=c, name=str(nm or ""))
        if corr.get("ok"):
            out["correction"] = corr
            out["notes"] = list(out.get("notes") or []) + list(hr.get("notes") or [])
        else:
            out["correction_error"] = corr.get("error") or "修正层未产出"
    except Exception as exc:               # noqa: BLE001
        out["correction_error"] = "修正层失败：%s" % str(exc)[:140]
    return out


# ---------------- 需求 id=10 / id=11 / id=12：修正层 / 形态回测 / 股本口径 ----------------

def _chip_bars_from_service(code: str, days: int, timeout: int = 90):
    """取日 K 并转成计算层要的 {date, high, low, close, turnover(分数)}。

    换手率口径：101 /kline 的 f61 是**百分数**（0.22 表示 0.22%），
    计算层只认分数 → 这里除 100。**绝不把百分数当分数直接喂进去** ——
    那会让衰减模型算出的筹码分布完全失真却不报错。
    返回 (bars, source, notes)。
    """
    import market_data as _md
    now = datetime.now()
    end = now.strftime("%Y-%m-%d")
    # 交易日 ≈ 日历天的 0.72 倍，再留 10 天余量（周末+节假日）
    start = (now - timedelta(days=int(days * 1.6) + 10)).strftime("%Y-%m-%d")
    rows = _md.fetch_kline(code, start, end, timeout=timeout)
    if not rows:
        return [], "", ["没有 %s 的日K数据" % code]
    partial = rows[0].pop("_partial", None) or []
    src = rows[0].get("source") or ""
    bars = []
    for r in rows:
        tr = r.get("turnover_rate")
        bars.append({"date": r.get("trade_date"),
                     "high": r.get("high"), "low": r.get("low"),
                     "close": r.get("close"),
                     "turnover": (float(tr) / 100.0) if tr is not None else None})
    return bars, src, list(partial)


def _merge_holders(primary: list, extra: list) -> list:
    """合并两路股东明细：同一 (报告期, 股东名) 以 primary 为准，不重复计。"""
    seen = set()
    out = []
    for r in list(primary or []) + list(extra or []):
        k = (str(r.get("period") or ""), str(r.get("holder") or ""))
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def _holder_research(code: str, total_shares: float = None) -> dict:
    """股东研究数据（十大股东 + 股东户数）：先读库，库里没有再抓东财并落库。

    东财 F10 股东研究**只支持 A 股**（港股代码返回 status/message）。
    返回 {"holders": [...], "counts": [...], "notes": [...]}。
    """
    notes: list = []
    holders: list = []
    counts: list = []
    try:
        with get_conn() as conn, conn.cursor() as cur:
            holders = holder_data.load_top(cur, code, periods=4)
            counts = holder_data.load_counts(cur, code)
            if (not holders or not counts) and holder_data.em_secucode(code):
                try:
                    em = holder_data.fetch_em_holder_research(code)
                except Exception as exc:        # noqa: BLE001
                    em = {}
                    notes.append("东财股东研究取数失败：%s" % str(exc)[:100])
                if em:
                    hs = holder_data.normalize_holders(em.get("holders"),
                                                      total_shares)
                    cs = holder_data.normalize_counts(em.get("counts"))
                    if hs:
                        holder_data.save_top(cur, code, hs)
                        holders = holder_data.load_top(cur, code, periods=4)
                        notes.append("十大股东明细来自东财 F10 股东研究（已落库）")
                    if cs:
                        holder_data.save_counts(cur, code, cs)
                        counts = holder_data.load_counts(cur, code)
                        notes.append("股东户数来自东财 F10 股东研究（已落库）")
            # 库里 sa_holder_inst 存的是**机构**明细且有多期，比东财只有最近一期的
            # 十大股东更适合算机构锁仓比例 —— 但必须先过重复污染检测：
            # 2026-12-20 实测 9 个港股代码存的竟是同一份平安股东明细。
            inst_rows = holder_data.load_db_holders(cur, code, periods=4)
            if inst_rows:
                trusted, why = holder_data.trust_note(cur, code, inst_rows)
                if trusted:
                    holders = _merge_holders(holders, inst_rows)
                    notes.append("机构明细（多期）来自库里：%s" % why)
                else:
                    notes.append("库里机构明细未采用：%s" % why)
            conn.commit()
    except Exception as exc:               # noqa: BLE001
        notes.append("读股东研究数据失败：%s" % str(exc)[:120])
    # 比例统一按「占总股本」重算一次（有总股本时），口径才自洽
    if total_shares:
        holders = holder_data.recompute_ratios(holders, total_shares)
    return {"holders": holders, "counts": counts, "notes": notes}


@app.get("/api/holder-research")
def holder_research_api(code: str = ""):
    """股东研究（需求 id=10 的数据面）：十大股东明细 + 股东户数序列。

    口径：东财 F10 股东研究（**只支持 A 股**），季报频率、最新报告期通常滞后
    1~2 个月。十大股东只有前 10 名 ⇒ 机构持股比例是下限。
    """
    c = _normalize_code(code)
    if not c:
        raise HTTPException(400, "需要 code")
    total_shares = None
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT total_shares FROM sa_stock_valuation "
                        "WHERE code=%s ORDER BY trade_date DESC LIMIT 1", (c,))
            r = cur.fetchone()
            if r and r[0]:
                total_shares = float(r[0])
    except Exception:                      # noqa: BLE001
        total_shares = None
    hr = _holder_research(c, total_shares)
    inst = [h for h in hr["holders"] if h.get("htype")]
    return {"ok": True, "code": c,
            "holders": hr["holders"], "institutional_count": len(inst),
            "holder_counts": hr["counts"], "notes": hr["notes"],
            "caveats": ["十大股东只有前 10 名，机构持股比例是下限不是全量",
                        "港股没有这个接口（东财只覆盖 A 股），港股别照搬"]}


@app.get("/api/chip-pattern-backtest")
def chip_pattern_backtest_api(code: str = "", days: int = 750,
                               max_profit_ratio: float = 10.0,
                               drop_pct: float = 15.0,
                               lookback_high: int = 60,
                               horizons: str = "",
                               cost_target_pct: float = 35.0):
    """历史相似形态回测（需求 id=11）：破均线 + 获利盘低 + 跌幅大，之后怎么走。

    回答「回本几率大不大」——**用历史形态统计**，不靠筹码模型的推演。
    样本不足时接口会明确说样本不够、**不给结论**（不给不可信的百分比）。
    """
    import chip_pattern_backtest as pb
    c = _normalize_code(code)
    if not c:
        raise HTTPException(400, "需要 code")
    try:
        n_days = max(120, min(int(days or 750), 2000))
    except (TypeError, ValueError):
        n_days = 750
    params = {"max_profit_ratio": float(max_profit_ratio or 10.0),
              "drop_pct": float(drop_pct or 15.0),
              "lookback_high": int(lookback_high or 60),
              "cost_target_pct": float(cost_target_pct or 35.0)}
    if horizons.strip():
        try:
            hs = tuple(int(x) for x in horizons.split(",") if x.strip())
            if hs:
                params["horizons"] = hs
        except (TypeError, ValueError):
            pass
    bars, src, notes = _chip_bars_from_service(c, n_days)
    if not bars:
        raise HTTPException(404, "没有 %s 的日K数据（回测需要至少 %d 根）"
                            % (c, n_days))
    try:
        nm = (_stock_names([c]) or {}).get(c) or ""
    except Exception:                      # noqa: BLE001
        nm = ""
    out = pb.run_backtest(bars, code=c, name=nm, params=params)
    if not out.get("ok"):
        raise HTTPException(400, out.get("error") or "形态回测失败")
    out["source"] = src
    out["notes"] = list(out.get("notes") or []) + list(notes or [])
    out["window_days"] = n_days
    return out


@app.get("/api/share-capital")
def share_capital_api(code: str = "", target_mcap: float = 0.0):
    """股本与市值口径（需求 id=12）：登记总股本 / 流通股本 / 总市值 + 目标市值反推股价。

    ⚠ 两个口径都给，**默认口径是总股本**。用流通股本反推目标价会系统性偏高
    （智谱实测同一目标市值：总股本口径 510.0、流通口径 945.3，高 85%）。
    """
    c = _normalize_code(code)
    if not c:
        raise HTTPException(400, "需要 code")
    q: dict = {}
    try:
        q = (fetch_quotes([c]) or {}).get(c) or {}
    except Exception as exc:               # noqa: BLE001
        print("[share-capital] 取行情失败 %s: %s" % (c, exc))
    f10_rows: list = []
    if _market_of(c) == "hk":
        try:
            f10_rows = share_capital.fetch_hk_f10(c)
        except Exception as exc:           # noqa: BLE001
            print("[share-capital] 取港股 F10 失败 %s: %s" % (c, exc))
    vrow: dict = {}
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT total_shares, free_shares, total_market_cap, "
                        "circulating_market_cap, ps_ttm, last_price, trade_date "
                        "FROM sa_stock_valuation WHERE code=%s "
                        "ORDER BY trade_date DESC LIMIT 1", (c,))
            r = cur.fetchone()
            if r:
                vrow = {"total_shares": r[0], "free_shares": r[1],
                        "total_market_cap": r[2],
                        "circulating_market_cap": r[3], "ps_ttm": r[4],
                        "last_price": r[5], "trade_date": str(r[6] or "")[:10]}
    except Exception as exc:               # noqa: BLE001
        print("[share-capital] 读估值库失败 %s: %s" % (c, exc))
    bars: list = []
    try:
        with get_conn() as conn, conn.cursor() as cur:
            if _market_of(c) == "hk":
                cur.execute("SELECT trade_date, volume, turnover_rate "
                            "FROM sa_hk_kline WHERE code=%s "
                            "ORDER BY trade_date DESC LIMIT 120", (c,))
            else:
                cur.execute("SELECT trade_date, volume, turnover_rate "
                            "FROM sa_market_kline WHERE code=%s "
                            "ORDER BY trade_date DESC LIMIT 120", (c,))
            bars = [{"date": str(r[0])[:10], "volume": r[1],
                     "turnover_rate": r[2]} for r in cur.fetchall()]
    except Exception:                      # noqa: BLE001
        bars = []
    rep = share_capital.build_report(
        code=c, name=str(q.get("name") or ""), quote=q, f10_rows=f10_rows,
        valuation_row=vrow, bars=bars,
        target_mcap=(float(target_mcap) if target_mcap else None))
    rep["as_of"] = str(q.get("updated_at") or "")
    return rep


@app.get("/api/valuation-anchor")
def valuation_anchor_api(code: str = "", ps_low: float = 0.0, ps_high: float = 0.0,
                         revenue: float = 0.0, target_mcap: float = 0.0,
                         peer_code: str = "", peer_mcap: float = 0.0,
                         peer_revenue: float = 0.0):
    """收入 / PS 锚定（需求 id=13）：按 PS 区间反推合理市值 → 对应股价。

    典型用法：拿 Anthropic 的市值与收入算出它的 PS，再用这个 PS 给智谱/MiniMax
    锚定合理市值与股价。
    ⚠ **没有收入口径时不给结论**：接口会明确说「只能做市值比例→股价换算，
    给不出应该值多少亿」，而不是拿一个编出来的收入凑。
    """
    import company_valuation as cv
    c = _normalize_code(code)
    if not c:
        raise HTTPException(400, "需要 code")
    q: dict = {}
    try:
        q = (fetch_quotes([c]) or {}).get(c) or {}
    except Exception as exc:               # noqa: BLE001
        print("[valuation-anchor] 取行情失败 %s: %s" % (c, exc))
    f10_rows: list = []
    if _market_of(c) == "hk":
        try:
            f10_rows = share_capital.fetch_hk_f10(c)
        except Exception as exc:           # noqa: BLE001
            print("[valuation-anchor] 取港股 F10 失败 %s: %s" % (c, exc))
    vrow: dict = {}
    facts: list = []
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT total_shares, free_shares, total_market_cap, "
                        "circulating_market_cap, ps_ttm, last_price "
                        "FROM sa_stock_valuation WHERE code=%s "
                        "ORDER BY trade_date DESC LIMIT 1", (c,))
            r = cur.fetchone()
            if r:
                vrow = {"total_shares": r[0], "free_shares": r[1],
                        # market_cap 用**元**；company_valuation 只认元口径
                        "market_cap": r[2], "total_market_cap": r[2],
                        "circulating_market_cap": r[3], "ps_ttm": r[4],
                        "last_price": r[5]}
            facts = cv.load_facts(cur, c)
    except Exception as exc:               # noqa: BLE001
        print("[valuation-anchor] 读库失败 %s: %s" % (c, exc))
    periods = cv.parse_f10_periods(f10_rows) if f10_rows else []
    sc_rep = share_capital.build_report(code=c, quote=q, f10_rows=f10_rows,
                                        valuation_row=vrow)
    total_shares = sc_rep.get("total_shares")
    mcap = sc_rep.get("total_market_cap")
    if mcap is None and vrow.get("total_market_cap"):
        mcap = float(vrow["total_market_cap"])
    peer = None
    if peer_mcap and peer_revenue:
        peer = {"code": peer_code, "mcap": float(peer_mcap),
                "revenue": float(peer_revenue)}
    out = cv.build_report(
        code=c, name=str(q.get("name") or ""), periods=periods,
        valuation_row=vrow, table_facts=facts, quote=q,
        total_shares=total_shares, price=q.get("price"),
        market_cap=mcap,
        ps_low=(float(ps_low) if ps_low else None),
        ps_high=(float(ps_high) if ps_high else None),
        peer=peer, currency=str(q.get("currency") or ""))
    # 用户直接给了收入口径时，以用户口径为准（它可能是新闻里看到的更权威数字）
    if revenue:
        out["revenue"] = float(revenue)
        out["revenue_source"] = "caller"
        out["revenue_note"] = "调用方直接给定的收入口径（未经本模块校验）"
        out["ok"] = True
        out["error"] = None
        if out.get("market_cap") and out.get("revenue"):
            out["current_ps"] = cv.current_ps(market_cap=out["market_cap"],
                                              revenue=out["revenue"])
        if ps_low and ps_high and out.get("total_shares"):
            out["ps_anchor"] = cv.ps_anchor(
                revenue=float(revenue), ps_low=float(ps_low),
                ps_high=float(ps_high),
                total_shares=float(out["total_shares"]),
                price=out.get("price"), currency=out.get("currency") or "",
                code=c)
    # 按目标市值反推股价（总股本口径）—— 没有收入也能回答这一问
    if target_mcap and out.get("total_shares"):
        out["price_from_mcap"] = float(target_mcap) / float(out["total_shares"])
        out["target_mcap"] = float(target_mcap)
    out["share_capital"] = {k: sc_rep.get(k) for k in
                            ("total_shares", "total_shares_source",
                             "free_float_shares", "free_float_shares_source",
                             "float_ratio_pct", "caliber")}
    out["as_of"] = str(q.get("updated_at") or "")
    return out


@app.get("/api/chip-pressure")
def chip_pressure_get(code: str = "", low: float = 0, high: float = 0,
                      days: int = 250):
    """区间抛压：查 [low, high] 这个价位区间里压着多少筹码。

    回答的是「涨到 X 元会遇到多少卖盘」。除了占比，还给**股数与市值**
    （流通盘反推 -> 区间筹码占比 x 流通盘 = 区间套牢股数）。

    现价上方的区间 = 套牢盘（解套卖压）；现价下方 = 获利盘（了结压力）。
    """
    import chip_distribution as chip
    c = _normalize_code(code)
    if c.startswith("us"):
        raise HTTPException(400, "美股暂不支持筹码分布（缺换手率口径，衰减模型不成立）")
    try:
        lo = float(low)
        hi = float(high)
    except (TypeError, ValueError):
        raise HTTPException(400, "low/high 必须是数字")
    if not (lo > 0 and hi > 0):
        raise HTTPException(400, "请给出有效的价位区间（low/high 都必须大于 0）")
    if lo > hi:
        lo, hi = hi, lo
    try:
        n_days = max(30, min(int(days or 250), 1200))
    except (TypeError, ValueError):
        n_days = 250
    bars, src, partial, cur_price, qname = _chip_fetch(c, n_days)
    out = chip.compute_chip_distribution(bars, code=c, price=cur_price)
    if not out.get("ok"):
        raise HTTPException(400, out.get("error") or "筹码分布计算失败")
    leg = chip.pressure_between(out.get("grid") or [], lo, hi)
    free_float = out.get("free_float")
    shares = amount = None
    if free_float:
        shares = round(free_float * float(leg["pct"]) / 100.0, 0)
        if leg.get("avg_price"):
            amount = round(shares * float(leg["avg_price"]), 2)
    ref = out.get("price") or cur_price
    above = bool(ref and hi > ref)
    below = bool(ref and hi <= ref)
    return {
        "ok": True, "code": c, "name": out.get("name") or qname,
        "price": ref,
        "low": round(lo, 4), "high": round(hi, 4),
        "pct": leg["pct"], "avg_price": leg["avg_price"],
        "shares": shares, "amount": amount,
        "free_float": free_float,
        "side": "overhead" if above else ("below" if below else "mixed"),
        "side_label": "套牢盘（现价上方）" if above else "获利盘（现价下方）",
        "profit_ratio": out.get("profit_ratio"),
        "avg_cost": out.get("avg_cost"),
        "source": src, "notes": list(partial),
        "free_float_note": ("流通盘按『成交量/换手率』逐日反推取中位数"
                            "（窗口内历史中位值，非交易所登记口径）"),
        "disclaimer": "筹码分布为模型估算（三角分布+换手率衰减），非交易所真实持仓成本",
    }


def _parse_trade_date(value: str, field: str = "日期") -> str | None:
    """校验 YYYY-MM-DD，返回原串（空 → None）。

    只做正则不够：2026-13-45 能过正则，但会在 SQL 里变成 DataError（500）。
    所以再过一遍 strptime 做日历日校验。
    """
    v = (value or "").strip()
    if not v:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise HTTPException(400, f"{field}格式应为 YYYY-MM-DD（如 2026-11-11）")
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, f"{field}不存在：{v}")
    return v


def _parse_date_range(date: str = "", start: str = "",
                      end: str = "") -> tuple[str | None, str | None]:
    """把 date / start / end 归一成闭区间；date 有值时优先（单日）。"""
    day = _parse_trade_date(date, "日期")
    if day:
        return day, day
    s = _parse_trade_date(start, "开始日期")
    e = _parse_trade_date(end, "结束日期")
    if s and e and s > e:
        raise HTTPException(400, f"开始日期 {s} 晚于结束日期 {e}")
    return s, e


@app.get("/api/trades")
def list_trades(code: str = "", limit: int = 200, date: str = "",
                start: str = "", end: str = ""):
    """交易流水（新→旧），可按股票与日期区间筛选。每笔附带独立盈亏（lot_*）与关联策略。

    date 给值时等价于 start=end=date；start/end 可只给一边（开区间）。
    日期筛选必须落在 SQL 层（先截断再过滤会破坏 limit 语义）。
    """
    code = code.strip()
    if code and not re.fullmatch(r"\d{4,6}", code):
        raise HTTPException(400, "代码格式：A股 6 位；港股 4-5 位")
    target = _normalize_code(code) if code else None
    start, end = _parse_date_range(date, start, end)
    rows = _query_trades(target, start, end)
    rows.sort(key=lambda t: (t["trade_date"], t["id"]), reverse=True)
    rows = rows[:max(1, min(limit, 500))]
    # 日期筛选时，窗口内卖出笔的摊薄成本、以及「该股是否仍持有」都取决于窗口之前的流水，
    # 所以必须用完整流水回放（按 trade id 桥回展示行），不能拿子集自己回放。
    history = _query_trades(target) if (start or end) else None
    _attach_lot_pnl(rows, history)
    return rows


# ---------------- 交易记录截图存证（2026-12-13 需求 id 8） ----------------
# sa_trades.img_name 只存文件名；文件本体在 data/trade_evidence/（trade_evidence.py）。
#
# ⚠️ 路由顺序很重要：/api/trades/evidence/* 必须排在 /api/trades/{trade_id}/evidence
#    之前 —— FastAPI 按声明顺序匹配，"/api/trades/evidence/upload" 与
#    "/api/trades/{trade_id}/evidence" 段数一样；后者先声明会把 "evidence"
#    当 trade_id 解析成 int → 422，静态路由再也匹配不上。

class EvidenceUploadIn(BaseModel):
    data_b64: str = Field(description="图片内容的 base64（前端 FileReader 读出）")
    ext: str = Field(default="png", description="扩展名 png/jpg/jpeg/gif/webp/bmp")


class EvidenceRefIn(BaseModel):
    name: str = Field(max_length=160, description="存证目录下的文件名")
    # 来源：chat=网页对话附件（默认） / wx=微信入站图片（bot 记账时挂存证）
    source: str = Field(default="chat", description="来源：chat=聊天附件 / wx=微信入站图片")


@app.post("/api/trades/evidence/upload")
def trade_evidence_upload(body: EvidenceUploadIn):
    """上传一张成交截图（base64 走 JSON，不引 multipart 依赖；与 /api/chat/upload 同款）。

    返回的 name 直接填进 sa_trades.img_name，url 用来预览。
    """
    import base64 as _b64
    try:
        data = _b64.b64decode(body.data_b64, validate=False)
    except Exception as exc:
        raise HTTPException(400, f"base64 解析失败：{exc}")
    try:
        name = trade_evidence.save_image(bytes(data), body.ext)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"ok": True, "name": name, "url": f"/api/trades/evidence/{name}"}


@app.post("/api/trades/evidence/adopt")
def trade_evidence_adopt(body: EvidenceRefIn):
    """把已经上传过的图片复制一份进存证目录。

    聊天附件（chat_uploads）和微信入站原件（wx_media）都是临时的、随时可能被清理；
    交易存证要长期跟着交易行，所以复制一份而不是直接引用。

    source=chat（默认）取聊天附件；source=wx 取微信入站图片
    （2026-12-13：微信发图记账时，bot 把用户发来那张截图顺手挂成存证）。
    """
    src = None
    if (body.source or "chat").strip().lower() == "wx":
        import wx_media
        src = wx_media.image_path(body.name)
    else:
        src = web_chat.upload_path(body.name)
    if src is None:
        raise HTTPException(404, f"图片不存在：{body.name}")
    try:
        name = trade_evidence.copy_in(src)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"ok": True, "name": name, "url": f"/api/trades/evidence/{name}"}


@app.get("/api/trades/evidence/{name}")
def trade_evidence_get(name: str):
    """取一张存证截图（前端 <img> 直接用这个 URL）。"""
    p = trade_evidence.image_path(name)
    if p is None:
        raise HTTPException(404, "图片不存在")
    return FileResponse(p, media_type=trade_evidence.media_type(name))


@app.delete("/api/trades/evidence/{name}")
def trade_evidence_delete_unused(name: str):
    """删掉一张**还没被任何交易引用**的存证图（前端预览条上的「移除」用）。

    已被交易引用的必须拒绝 —— 那是证据本体，删了找不回来。
    ⚠️ 路由必须排在 @app.delete("/api/trades/{trade_id}/evidence") 之前：两者段数
    一样，谁先声明谁先生效（否则 "evidence" 被当 trade_id 解析 → 422）。
    """
    if trade_evidence.image_path(name) is None:
        return {"ok": True, "name": name, "deleted": False}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM sa_trades WHERE img_name = %s", (name,))
        used = cur.fetchone()[0]
    if used:
        raise HTTPException(409, f"这张截图已被 {used} 笔交易引用，不能直接删")
    deleted = trade_evidence.delete_image(name)
    return {"ok": True, "name": name, "deleted": deleted}


@app.post("/api/trades/{trade_id}/evidence")
def trade_evidence_attach(trade_id: int, body: EvidenceRefIn):
    """给已存在的交易行挂截图（补挂 / 换挂）。换挂时旧文件一并删掉，不留孤儿。"""
    if trade_evidence.image_path(body.name) is None:
        raise HTTPException(404, f"图片不存在：{body.name}")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT img_name FROM sa_trades WHERE id = %s", (trade_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"交易记录 #{trade_id} 不存在")
        old = row[0] or ""
        cur.execute("UPDATE sa_trades SET img_name = %s WHERE id = %s",
                    (body.name, trade_id))
    if old and old != body.name:
        trade_evidence.delete_image(old)
    return {"ok": True, "trade_id": trade_id, "img_name": body.name,
            "url": f"/api/trades/evidence/{body.name}"}


@app.delete("/api/trades/{trade_id}/evidence")
def trade_evidence_detach(trade_id: int):
    """摘掉这笔交易的截图存证（交易记录本身保留，文件删掉）。"""
    with get_conn() as conn, conn.cursor() as cur:
        # 先取旧文件名再改列：UPDATE ... RETURNING 返回的是**改完之后的新值**
        # （这里已经被清空），拿它去删文件会删不到 —— 真机自检就踩过这个坑。
        cur.execute("SELECT img_name FROM sa_trades WHERE id = %s", (trade_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"交易记录 #{trade_id} 不存在")
        old = row[0] or ""
        cur.execute("UPDATE sa_trades SET img_name = '' WHERE id = %s", (trade_id,))
    if old:
        trade_evidence.delete_image(old)
    return {"ok": True, "trade_id": trade_id, "img_name": ""}


@app.post("/api/trades")
def add_trade(trade: TradeIn):
    code = _normalize_code(trade.code)
    side = trade.side.strip().lower()
    if side not in ("buy", "sell"):
        raise HTTPException(400, "side 应为 buy（买入）或 sell（卖出）")
    # 2026-11-20 时间戳升级：接受 YYYY-MM-DD [HH:MM(:SS)]，归一带秒全串
    try:
        trade_date = broker_cash.norm_ts(
            trade.trade_date.strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))

    # 2026-12-13 截图存证：先确认文件真的在存证目录里，别写进一个打不开的名字。
    if trade.img_name and trade_evidence.image_path(trade.img_name) is None:
        raise HTTPException(400, f"截图不存在：{trade.img_name}")
    with LOCK:
        existing = _query_trades(code)
        # 卖出校验：按日期归位后回放，若该日还有更早插入的同日单，按 id 序自然处理
        replay = existing + [{"side": side, "shares": trade.shares, "price": trade.price,
                              "trade_date": trade_date, "id": 10**9}]
        try:
            calc_position(replay)
        except ValueError as exc:
            raise HTTPException(400, f"记账失败：{exc}")
        name = _stock_names([code]).get(code, code)
        if trade.strategy_id is not None:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT id FROM sa_strategies WHERE id = %s",
                            (trade.strategy_id,))
                row = cur.fetchone()
            if not row:
                raise HTTPException(404, f"止盈策略 #{trade.strategy_id} 不存在")
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO sa_trades (code, trade_date, side, shares, price, note, "
                "strategy_id, img_name) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (code, trade_date, side, trade.shares, trade.price, trade.note.strip(),
                 trade.strategy_id, trade.img_name or ""))
            trade_id = cur.fetchone()[0]
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    # 🔴 卖出后如果这只票**清仓**了且亏大钱 → **立刻**立一条接回监控。
    # 为什么不能只靠守护线程轮询：用户清仓的那一分钟就是「该接回」的窗口，
    # 而 11-18 那次（MiniMax 清仓 → 11-26 跌到 90.85 没人提醒）就是
    # 「清仓之后没人再管这只票」造成的。轮询只是兜底，这里才是正路。
    reentry = None
    if side == "sell":
        try:
            reentry = _reentry_on_clear(code)
        except Exception as exc:  # noqa: BLE001
            print(f"[reentry] 清仓后建监控失败 {code}: {exc}", flush=True)
    return {"ok": True, "id": trade_id, "code": code, "side": side,
            "shares": trade.shares, "price": trade.price, "trade_date": trade_date,
            "img_name": trade.img_name or "",
            "img_url": (f"/api/trades/evidence/{trade.img_name}" if trade.img_name else ""),
            "reentry_watch": reentry}


@app.delete("/api/trades/{trade_id}")
def remove_trade(trade_id: int):
    with get_conn() as conn, conn.cursor() as cur:
        # 2026-12-13 截图存证：先拿到文件名，删行之后好把文件一起带走（不留孤儿）。
        cur.execute("SELECT img_name FROM sa_trades WHERE id = %s", (trade_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"交易记录 #{trade_id} 不存在")
        cur.execute("DELETE FROM sa_trades WHERE id = %s", (trade_id,))
    if row[0]:
        trade_evidence.delete_image(row[0])
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    return {"ok": True, "removed": trade_id}


# ---------------- 交易记录「矫正」（2026-12-13 用户「除了记账，还要包含矫正」） ----------------
# agent 从截图/口述里读数字必然有偏差（最常见的是成交时刻差几十秒），已经落库之后
# 必须能**改**，而不是「删了重记」：删了会丢掉这笔挂着的成交截图存证、打乱已经
# 报给用户的 id、丢掉原始时点。
# 规则本体在 trade_amend.py（纯逻辑、不 import app、可离线单测）；
# 这里只做「取行 → 校验 → 回放账本 → 写库 → 留痕」这层接线。

class TradeAmendIn(BaseModel):
    trade_date: str = Field(default="",
        description="新的成交时刻 YYYY-MM-DD[ HH:MM[:SS]]；也可只给时刻或只给日期（缺的那半沿用原记录）")
    delta_seconds: int = Field(default=0, description="相对原时刻偏移的秒数（与 trade_date 二选一）")
    price: float | None = Field(default=None, description="新成交价（不改就别传）")
    shares: int | None = Field(default=None, description="新股数（不改就别传）")
    side: str | None = Field(default=None, description="新方向 buy / sell（不改就别传）")
    note: str | None = Field(default=None, description="新备注（不改就别传）")
    reason: str = Field(default="", max_length=255, description="改的理由（写进留痕）")
    source: str = Field(default="api", max_length=40, description="来源标记：api / wx / agent")


@app.patch("/api/trades/{trade_id}")
def amend_trade(trade_id: int, body: TradeAmendIn):
    """矫正已记的那一笔（改成交时刻 / 价 / 股数 / 方向 / 备注）。

    三道闸门（缺一不可）：
      1. 合法性 + **必须真的改到东西**（trade_amend.normalize_patch）；
      2. 改完**重放账本**：卖出不能超过持股（与 add_trade 同一把尺子）；
      3. 改完不能和该股另一笔撞成重复（同日 + 同向 + 同股数 + 同价）。

    **股票代码不可改**：把一笔成交搬到另一只票等于两笔不同的成交语义，
    代码错了只能删了重记（截图原件仍在 data/wx_media/，可重新 adopt 挂存证）。

    截图存证（img_name）**不动** —— 这正是「改」比「删了重记」强的地方。
    每次修改都留痕 data/trade_amends.jsonl（append-only，不建表）。
    """
    with LOCK:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, code, trade_date, side, shares, price, note, img_name "
                        "FROM sa_trades WHERE id = %s", (trade_id,))
            row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"交易记录 #{trade_id} 不存在")
        before = {"id": int(row[0]), "code": str(row[1]),
                  "trade_date": trade_amend.ts_str(row[2]),
                  "side": str(row[3] or ""), "shares": int(row[4] or 0),
                  "price": float(row[5] or 0), "note": str(row[6] or ""),
                  "img_name": str(row[7] or "")}
        changes, err = trade_amend.normalize_patch(before, body.model_dump())
        if err:
            raise HTTPException(400, err)

        # 闸门②：改完重放账本（卖出不能超过持股）—— 与记账同一把尺子
        code = before["code"]
        existing = _query_trades(code)
        replay = []
        for t in existing:
            t2 = dict(t)
            if int(t2.get("id") or 0) == trade_id:
                t2.update(changes)
            replay.append(t2)
        try:
            calc_position(replay)
        except ValueError as exc:
            raise HTTPException(400, f"改完账本不合法：{exc}")

        # 闸门③：不能和该股另一笔撞成重复
        target = {"code": code,
                  "day": (changes.get("trade_date") or before["trade_date"])[:10],
                  "side": changes.get("side") or before["side"],
                  "shares": changes.get("shares", before["shares"]),
                  "price": changes.get("price", before["price"])}
        dup = trade_amend.find_duplicate(existing, trade_id, target)
        if dup:
            raise HTTPException(409, f"改完会和 #{dup.get('id')} 那笔撞成重复"
                                      f"（同日同向同股数同价），先处理掉那一笔")

        sets = []
        params = []
        for k in ("trade_date", "price", "shares", "side", "note"):
            if k in changes:
                sets.append(f"{k} = %s")
                params.append(changes[k])
        params.append(trade_id)
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE sa_trades SET " + ", ".join(sets) + " WHERE id = %s", params)

        after = dict(before)
        after.update(changes)
        summary = trade_amend.describe_changes(before, changes)
        trade_amend.append_audit({
            "trade_id": trade_id, "code": code,
            "before": {k: before[k] for k in ("trade_date", "price", "shares", "side", "note", "img_name")},
            "after": {k: after[k] for k in ("trade_date", "price", "shares", "side", "note", "img_name")},
            "changes": changes, "summary": summary,
            "reason": (body.reason or "").strip(),
            "source": (body.source or "api").strip(),
        })
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    return {"ok": True, "id": trade_id, "code": code, "changes": changes,
            "summary": summary, "before": before, "after": after,
            "img_name": before["img_name"],
            "img_url": (f"/api/trades/evidence/{before['img_name']}" if before["img_name"] else "")}



# ---------------- 人工交易理由 + 理由蒸馏（2026-12-15） ----------------
# 每笔实盘交易挂一条「人工交易理由」：他在微信里说一句就记上，供后续蒸馏成教训。
# ⚠️ 与 trade_amend 分工明确：trade_amend 改的是**成交事实**（时刻/价/股数/方向），
# 要重放账本、要查重复；这里**只写 reason 一列**，不回放账本、不碰成交事实。
# ⚠️ 不复用现有 note 列：生产 310 笔里 174 笔已被自动备注占用，人工/自动混一起
# 就再也分不清哪些是「人说的」—— 而蒸馏要学的恰恰是人的判断。


class TradeReasonIn(BaseModel):
    reason: str = Field(default="", max_length=2000, description="人工交易理由（原文，不润色）")
    trade_id: int | None = Field(default=None, description="交易 id；不传就按 code 匹配最近一笔")
    code: str = Field(default="", description="股票代码（没给 id 时用）")
    side: str = Field(default="", description="方向 buy/sell（辅助消歧）")
    source: str = Field(default="api", max_length=40, description="来源标记：api / wx / agent")


class LessonStatusIn(BaseModel):
    status: str = Field(default="", description="adopted（采纳，会回注到 agent 上下文）/ rejected / new")


@app.patch("/api/trades/{trade_id}/reason")
def set_trade_reason(trade_id: int, body: TradeReasonIn):
    """给**指定 id** 的那笔交易写/改人工交易理由。

    只写 reason 一列：不重放账本、不校验持股、不碰价/股数/方向。
    理由原文存，不替他改词 —— 蒸馏要学的是当时的真实判断。
    """
    res = trade_reason.set_reason(trade_id, body.reason)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "写理由失败")
    return {"ok": True, **res}


@app.post("/api/trades/reason")
def set_trade_reason_auto(body: TradeReasonIn):
    """**不指定 id**：按股票代码匹配最近一笔写理由。

    同代码有多笔时按最近的一笔处理，并在 notice 里说清挑的是哪个 id
    （用户裁决「id 或代码都能说，agent 自己判断」—— 但不默默贴错）。
    """
    trades = trade_reason.list_trades_with_reason(code=body.code, limit=200)
    row, note = trade_reason.pick_target(trades, trade_id=body.trade_id,
                                        code=body.code, side=body.side)
    if row is None:
        raise HTTPException(400, note or "没找到对应的交易")
    res = trade_reason.set_reason(int(row["id"]), body.reason)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "写理由失败")
    out = {"ok": True, **res}
    if note:
        out["notice"] = note
    return out


@app.get("/api/trade-reasons")
def list_trade_reasons(code: str = "", limit: int = 100):
    """带人工理由的交易流水 + 配对后的已实现结果（蒸馏的输入）。"""
    trades = trade_reason.list_trades_with_reason(code=code, limit=limit)
    samples = trade_reason.build_samples(trades)
    return {"count": len(samples), "items": samples,
            "trades": trades,
            "note": "只列有理由的（无理由的不进蒸馏样本）"}


@app.get("/api/trade-lessons")
def list_trade_lessons(status: str = "", limit: int = 50):
    """蒸馏出的教训。只有 status=adopted 的会回注到 agent 上下文。"""
    rows = trade_reason.list_lessons(status=status, limit=limit)
    return {"count": len(rows), "items": rows}


@app.patch("/api/trade-lessons/{lesson_id}")
def update_trade_lesson(lesson_id: int, body: LessonStatusIn):
    """采纳 / 否决一条教训。采纳后才会进入 agent 的上下文。"""
    res = trade_reason.set_lesson_status(lesson_id, body.status)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "更新失败")
    return res


@app.post("/api/trade-lessons/distill")
def distill_trade_reasons():
    """手动跑一次理由蒸馏（定时任务每天也会自动跑一次）。"""
    res = trade_reason.distil_now()
    if not res.get("ok") and not res.get("skipped"):
        raise HTTPException(502, res.get("error") or "蒸馏失败")
    return res


# ---------------- 价格监控（定时任务，2026-12-24 用户裁决） ----------------
# 场景：用户在微信问「XX 现在能不能买」，机器人查完真实行情后回答
# 「基本面可以，但等跌到 18.5 元再建仓」——**这个条件只活在那轮对话里**，
# 用户关掉微信就再也没人检查它。这里把条件挂成**真会执行的定时任务**：
# 守护线程按分钟采样真实行情，命中就推微信。
#
# 红线：**只提醒、绝不下单**（不碰券商、不碰持仓、不产生成交）。
# 判定只用真实行情：拿不到 / 不新鲜就**不判定** —— 拿旧价硬判会误报，
# 而误报的代价是用户按一个不存在的信号下单。

class PriceWatchIn(BaseModel):
    code: str = Field(default="", description="股票代码，如 600519 / 02513")
    condition: str = Field(default="lte",
                           description="lte(价格≤目标价) | gte(价格≥目标价) | "
                                       "pct_drop(较现价跌N%) | pct_rise(较现价涨N%)")
    target: float = Field(default=0.0, description="目标价 或 百分比")
    name: str = Field(default="", max_length=64, description="名称（留空自动取）")
    note: str = Field(default="", max_length=500, description="原话理由（不润色）")
    days: int = Field(default=0, description="有效天数，0=用配置默认")
    source: str = Field(default="api", description="来源标记 wx/manual/api")


def _price_watch_conf() -> dict:
    """price_watch 段（config.yaml 顶层）。缺段/坏值 → 走默认。"""
    c = _conf_section("price_watch") or {}
    return {
        "enabled": bool(c.get("enabled", True)),
        "interval_minutes": max(1, int(c.get("interval_minutes") or 5)),
        "expire_days": max(1, int(c.get("expire_days") or 30)),
        "max_active": max(1, int(c.get("max_active") or 30)),
        "max_quote_age_min": max(0, int(c.get("max_quote_age_min") or 15)),
    }


def _price_watch_quote(code: str) -> dict:
    """取一只票的真实行情快照。拿不到就返回空 dict（**不猜、不用旧价**）。"""
    try:
        q = (fetch_quotes([code]) or {}).get(code) or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[price-watch] {code} 行情失败: {exc}", flush=True)
        return {}
    if q.get("error"):
        return {}
    return q


def _price_watch_notify(row: dict, price: float, change_pct=None, now=None) -> dict:
    """命中 → 推一条微信提醒（event=price_watch，渠道走通知事件矩阵）。"""
    now = now or datetime.now()
    code = price_watch.normalize_code(row.get("code"))
    title = "🔔 价格到了：%s（%s）" % (row.get("name") or code, code)
    msg = price_watch.build_message(row, price=price, change_pct=change_pct, now=now)
    try:
        return notifier.notify(title, msg, event="price_watch")
    except Exception as exc:  # noqa: BLE001
        print(f"[price-watch] 推送失败: {exc}", flush=True)
        return {"sent": False, "error": str(exc)}


@app.post("/api/price-watch")
def create_price_watch(body: PriceWatchIn):
    """挂一个价格监控（机器人调这个，把「等 XX 元再买」变成真会执行的定时任务）。

    幂等：同一只票 + 同一条件 + 同一目标已有监控时不重复创建。
    建完那一刻如果条件**已经满足**（用户问的时候正好跌到了），立刻推一条提醒，
    不让用户再等下一轮。
    """
    conf = _price_watch_conf()
    code = price_watch.normalize_code(body.code)
    if not code:
        raise HTTPException(400, "股票代码不能为空")
    cond, target, err = price_watch.normalize_condition(body.condition, body.target)
    if err:
        raise HTTPException(400, err)
    with get_conn() as conn:
        actives = price_watch.list_watches(conn, status="active", limit=200)
    if len(actives) >= conf["max_active"]:
        raise HTTPException(400, "监控数已达上限 %d 条，先取消几条再来"
                                  % conf["max_active"])
    quote = _price_watch_quote(code)
    try:
        price = float(quote.get("price") or 0)
    except (TypeError, ValueError):
        price = 0.0
    if cond in price_watch.PCT_CONDS and price <= 0:
        raise HTTPException(400, "拿不到 %s 的现价，百分比条件没法定基准，建不了监控" % code)
    name = str(body.name or quote.get("name") or "").strip()[:64]
    expires_at = price_watch.default_expires_at(days=body.days or conf["expire_days"])
    with get_conn() as conn:
        res = price_watch.add_watch(conn, code=code, condition=cond, target=target,
                                    name=name, note=body.note,
                                    source=body.source or "api",
                                    ref_price=price, expires_at=expires_at)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "挂监控失败")
    # 幂等命中时，回报的必须是**库里那一条**（条件/目标价），不能按本次请求回报。
    # 2026-12-25 实测踩到：去重键漏了目标价，用户说「改成 1300」被静默吞掉，
    # 接口却按请求回 1300 → 机器人承诺「到 1300 提醒你」，而库里挂的还是 1400。
    # 假承诺比不挂更坏 —— 用户会一直等一个永远不会来的提醒。
    stored = None
    if res.get("already"):
        with get_conn() as conn:
            stored = price_watch.get_watch(conn, res.get("id"))
    if stored:
        row = dict(stored)
        code = str(row.get("code") or code)
        name = str(row.get("name") or name)
        cond = str(row.get("condition") or cond)
        target = float(row.get("target") or 0)
    else:
        row = {"code": code, "name": name, "condition": cond, "target": target,
               "ref_price": price, "note": body.note}
    out = {"ok": True, "id": res.get("id"), "already": res.get("already", False),
           "notice": res.get("notice") or "", "code": code, "name": name,
           "condition": cond, "target": target,
           "condition_text": price_watch.condition_text(row),
           "current_price": price or None,
           "expires_at": expires_at.isoformat(timespec="seconds")}
    if stored:
        out["stored"] = True
        out["requested_target"] = float(body.target or 0)
        exp_stored = stored.get("expires_at")
        if isinstance(exp_stored, datetime):
            out["expires_at"] = exp_stored.isoformat(timespec="seconds")
        out["notice"] = ("已经挂着同样的监控了（#%s，%s），没有重复创建"
                          % (res.get("id"), out["condition_text"]))
    if price > 0 and not res.get("already") and not _IS_REPLICA:
        fresh, _why = price_watch.quote_is_fresh(
            quote, now=datetime.now(),
            max_age_minutes=conf["max_quote_age_min"])
        if fresh:
            hit, _detail = price_watch.eval_condition(row, price)
            if hit:
                with get_conn() as conn:
                    price_watch.mark_triggered(conn, res["id"], price)
                out["triggered"] = True
                out["notified"] = _price_watch_notify(row, price,
                                                     quote.get("change_pct"))
    return out


@app.get("/api/price-watch")
def list_price_watches(status: str = "", limit: int = 50, with_quotes: bool = True):
    """列价格监控。status 空 = 全部（active/triggered/expired/cancelled）。"""
    with get_conn() as conn:
        rows = price_watch.list_watches(conn, status=status, limit=limit)
    quotes = {}
    if with_quotes and rows:
        try:
            codes = [price_watch.normalize_code(r.get("code")) for r in rows
                     if r.get("code")]
            quotes = fetch_quotes(codes)
        except Exception as exc:  # noqa: BLE001
            print(f"[price-watch] 列表行情失败: {exc}", flush=True)
    items = []
    for r in rows:
        item = dict(r)
        q = (quotes or {}).get(price_watch.normalize_code(r.get("code"))) or {}
        item["price"] = q.get("price")
        item["change_pct"] = q.get("change_pct")
        item["condition_text"] = price_watch.condition_text(r)
        item["describe"] = price_watch.describe_watch(r, price=q.get("price"))
        items.append(item)
    return {"count": len(items), "items": items}


@app.delete("/api/price-watch/{watch_id}")
def cancel_price_watch(watch_id: int):
    """取消一个监控。"""
    with get_conn() as conn:
        res = price_watch.cancel_watch(conn, watch_id)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "取消失败")
    return {"ok": True, "id": watch_id}


@app.post("/api/price-watch/check")
def check_price_watches_now():
    """立刻跑一轮检查（不等守护线程；也供排查用）。"""
    return _price_watch_round()


# ---------------- 微信延迟出站队列（2026-12-26） ----------------
# 出站被服务端收回时消息不丢，进 sa_wx_outbox 等用户下次说话后补发。
# 这两个端点是**只读 + 手动触发**，用来查「到底哪些消息卡住了」。

def _wx_outbox_exec(sql, params=(), fetch=None):
    """wx_outbox 的 exec_sql 适配器（与 notifier._db_exec 同签名）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        if fetch == "one":
            return cur.fetchone()
        if fetch == "all":
            return cur.fetchall()
        conn.commit()
    return None


@app.get("/api/wx-outbox")
def list_wx_outbox(limit: int = 50):
    """列延迟队列里待补发的消息（连同「原定时间」，一眼看出卡了多久）。"""
    rows = wx_outbox.pending(_wx_outbox_exec, limit=limit)
    # ⚠️ 必须用**带时区**的时刻比较：库里的 created_at 是 aware（TIMESTAMPTZ），
    # 直接减 naive 的 datetime.now() 会 TypeError → age 永远是 null（2026-12-26 实测）。
    now = datetime.now(wx_outbox._local_tz())
    # 🔴 2026-12-31：超过这个分钟数就算「历史积压」，补发时会被**直接丢弃**
    # （notify.wx.outbox_max_age_min，默认 15；环境变量 WX_OUTBOX_MAX_AGE_MIN 可覆盖）。
    import notifier as _nt
    stale_min = _nt._outbox_max_age_min()
    stale_count = 0
    out = []
    for r in rows:
        created = wx_outbox._aware(r.get("created_at"))
        age_min = None
        try:
            age_min = int((now - created).total_seconds() // 60) if created else None
        except Exception:
            age_min = None
        out.append({
            "id": r.get("id"),
            "uid": r.get("uid"),
            "title": r.get("title"),
            "content": r.get("content"),
            "event": r.get("event"),
            "attempts": r.get("attempts"),
            "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
            "age_min": age_min,
            "expires_at": r.get("expires_at").isoformat()
            if hasattr(r.get("expires_at"), "isoformat") else r.get("expires_at"),
            "delivery_prefix": wx_outbox.delivery_prefix(r, now=now),
            "stale": wx_outbox.is_stale(r, now=now, max_age_min=stale_min),
        })
        if wx_outbox.is_stale(r, now=now, max_age_min=stale_min):
            stale_count += 1
    return {"ok": True, "count": len(out), "stale_count": stale_count,
            "stale_after_min": stale_min, "items": out}


@app.post("/api/wx-outbox/flush")
def flush_wx_outbox_now(limit: int = 10000, max_send: int = 10000,
                        max_age_min: int | None = None):
    """立刻补发一轮（不等守护线程；也供排查用）。

    🔴 2026-12-30 用户拍板：limit / max_send 放大到 10000 —— 通道断过之后
    积压的消息必须一次全发出去，不能再「每轮 2 条」慢慢磨（12-30 积压 45 条，
    其中 2 条是止损建议，用户整天没收到）。

    🔴 2026-12-31 用户拍板（覆盖上一条）：**历史积压直接丢弃，不再补发** ——
    微信出站额度约 10 条/次用户消息，历史噪音补发会把额度吃光，
    当下最该收的新消息反而发不出去（12-31 实测：10:29 收到的全是
    09:48 / 09:58 / 09:59 的三条历史补发）。
    口径：入队超过 max_age_min 分钟的待发消息直接丢弃（默认 15，
    notify.wx.outbox_max_age_min）；max_age_min=0 可临时关掉丢弃。
    """
    import notifier
    return notifier.flush_wx_outbox(limit=limit, max_send=max_send,
                                     max_age_min=max_age_min)


def _price_watch_round(conf: dict | None = None) -> dict:
    """跑一轮：取活跃监控 → 拉行情 → 判定 → 命中就推微信。

    判定前先过「行情新鲜度」这一关：快照不是今天的、或超过 max_quote_age_min
    的，一律**不判定**。命中后立刻置 triggered，同一个条件不重复提醒。
    """
    conf = conf or _price_watch_conf()
    now = datetime.now()
    # 🔴 replica 只读实例**不能判价**：它会把命中行置成 triggered，
    # 而 replica 的通知是被抑制的（notifier.SUPPRESS）—— 结果就是
    # 「监控被判掉、但用户一条提醒都没收到」。primary 之后看到的是
    # status='triggered'，不会再推。所以只读实例整轮跳过。
    if _IS_REPLICA:
        return {"checked": 0, "triggered": [], "expired": 0,
                "skipped": "replica 只读实例不判价（命中状态只能由 primary 写）"}
    with get_conn() as conn:
        expired = price_watch.expire_due(conn, now=now)
        rows = price_watch.due_watches(conn, now=now)
    if not rows:
        return {"checked": 0, "triggered": [], "expired": expired}
    try:
        codes = [price_watch.normalize_code(r.get("code")) for r in rows
                 if r.get("code")]
        quotes = fetch_quotes(codes)
    except Exception as exc:  # noqa: BLE001
        print(f"[price-watch] 行情拉取失败: {exc}", flush=True)
        quotes = {}
    triggered = []
    for row in rows:
        code = price_watch.normalize_code(row.get("code"))
        q = (quotes or {}).get(code) or {}
        fresh, _why = price_watch.quote_is_fresh(
            q, now=now, max_age_minutes=conf["max_quote_age_min"])
        if not fresh:
            continue
        try:
            price = float(q.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        hit, detail = price_watch.eval_condition(row, price)
        if not hit:
            if price > 0:
                with get_conn() as conn:
                    price_watch.touch_check(conn, row.get("id"), price, now=now)
            continue
        with get_conn() as conn:
            changed = price_watch.mark_triggered(conn, row.get("id"), price, now=now)
        if not changed:
            continue        # 别的轮次已经触发过 → 不重复提醒
        _price_watch_notify(row, price, q.get("change_pct"), now=now)
        triggered.append({"id": row.get("id"), "code": code, "price": price,
                          "detail": detail})
    return {"checked": len(rows), "triggered": triggered, "expired": expired}


def _price_watch_loop():
    """价格监控守护线程：每 interval_minutes 跑一轮，命中即推微信。

    只提醒、绝不下单；行情不新鲜就跳过本轮（不拿旧价硬判）。
    """
    while True:
        try:
            conf = _price_watch_conf()
            if conf.get("enabled"):
                res = _price_watch_round(conf)
                if res.get("triggered"):
                    print("[price-watch] 命中 %d 条: %s"
                          % (len(res["triggered"]),
                             ", ".join("%s@%s" % (t["code"], t["price"])
                                       for t in res["triggered"])), flush=True)
            time.sleep(max(60, int(conf.get("interval_minutes") or 5) * 60))
        except Exception as exc:  # noqa: BLE001
            print(f"[price-watch] loop error: {exc}", flush=True)
            time.sleep(60)


# ---------------- 清仓接回监控（2026-12-27 用户裁决）----------------
# 「我十一月份把 MINIMAX 卖完之后，后面跌到八十九的时候怎么没提醒我买回去？」
# —— 这条链路系统里**从来没做过**（查生产库 sa_price_watch 0 行，
#   且清仓 = 退出做T引擎的扫描范围 = 这只票再也不会产生任何接回建议）。
# 本段补上：清仓且亏大钱 → 自动立监控 → 跌到位且止跌 → 推微信。

def _reentry_watch_conf() -> dict:
    """reentry_watch 段（config.yaml 顶层）。缺段/坏值 → 走默认。"""
    c = _conf_section("reentry_watch") or {}
    return {
        "enabled": bool(c.get("enabled", True)),
        "interval_minutes": max(1, int(c.get("interval_minutes") or 10)),
        "expire_days": max(1, int(c.get("expire_days") or reentry_watch.DEFAULT_TTL_DAYS)),
        "max_active": max(1, int(c.get("max_active") or reentry_watch.DEFAULT_MAX_ACTIVE)),
        "min_loss_cny": float(c.get("min_loss_cny") or reentry_watch.DEFAULT_MIN_LOSS_CNY),
        "max_quote_age_min": max(0, int(c.get("max_quote_age_min") or 15)),
        "auto_create": bool(c.get("auto_create", True)),
        # 命中后冷却天数（机会会来也会走，不能一次消耗）
        "cooldown_days": max(0, int(c.get("cooldown_days")
                                   or reentry_watch.DEFAULT_COOLDOWN_DAYS)),
        # 超跌三维度（2026-12-27 用户口径：「还得看他的同行，以及他自身的估值」）
        # 🔴 用**扁平 key**（配置页只认平铺字段，嵌套 dict 显示不出来）
        "oversold": {
            "window_days": max(5, int(c.get("oversold_window_days") or 20)),
            "min_peers": max(2, int(c.get("oversold_min_peers") or 5)),
            "rel_ret_threshold": float(c.get("oversold_rel_ret") or -5.0),
            "rank_threshold": float(c.get("oversold_rank") or 25.0),
            "dd_threshold": float(c.get("oversold_dd") or -30.0),
            "vs_clear_threshold": float(c.get("oversold_vs_clear") or -15.0),
            "val_pct_threshold": float(c.get("oversold_val_pct") or 30.0),
            "min_val_history": max(5, int(c.get("oversold_min_hist") or 30)),
            "max_stale_days": max(1, int(c.get("oversold_max_stale_days") or 7)),

            # 周期顶部否决阈值（%）：TTM 净利高分位 ⇒ 低估值是分母撑的，

            # D2/D3 不再算错杀证据（2026-12-28 用户拍板 85%）

            "cycle_peak_profit_pct": float(c.get("oversold_cycle_peak_pct") or 85.0),


        },
        # 弱提醒档（系统判 watch/avoid，但超跌+政策环境+止跌都成立时也提示）
        "weak_alert": {
            "enabled": bool(c.get("weak_alert_enabled", True)),
            "policy_env_days": max(1, int(c.get("policy_env_days") or 5)),
            "policy_env_min": max(1, int(c.get("policy_env_min") or 50)),
        },
    }


def _reentry_chip(code: str, price: float = 0.0,
                  as_of: str = "") -> dict:
    """取一只票的筹码分布诊断（接回位的唯一来源）。

    `as_of` = 以哪天为视角算筹码。**清仓监控必须传清仓日期** ——
    理由（2026-12-27 实测钉死）：接回位是「清仓那一刻该在哪接回」，
    用**清仓当天的**筹码算才准：

    - 00100 清仓日 11-18 → 成本中枢 116.00~178.60，接回位 116.00；
    - 11-26 最低点时中枢 100.20~179.20 —— 系统**当时就能算出来**；
    - 但用今天（12-24，现价 258.8）算 → 支撑区 160.20，要跌 61.5%。

    一只票从 116 涨到 258 之后，「等它跌回 116 附近」才接回才有意义；
    拿今天的支撑区当接回位，等于让它跌 61.5% —— 那是另一个世界的事。

    **拿不到就返回空 dict** —— 调用方据此不建监控，绝不拿猜的价位硬判。
    """
    try:
        import chip_distribution as CD
        bars = _daily_bars_for_chip(code, end=as_of or "")
        if not bars:
            return {}
        return CD.compute_chip_distribution(bars, code=code, price=price or None)
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] {code} 筹码诊断失败: {exc}", flush=True)
        return {}


def _daily_bars_for_chip(code: str, days: int = 250, end: str = "") -> list[dict]:
    """取日 K（带换手率），筹码分布需要 turnover 才有意义。

    `end` = 截止日期（清仓监控要传清仓日，算「当时」的筹码结构）。
    """
    try:
        end = end or datetime.now().strftime("%Y-%m-%d")
        start = (datetime.strptime(end, "%Y-%m-%d")
                 - timedelta(days=days * 2)).strftime("%Y-%m-%d")
        rows = market_data.fetch_kline(code, start, end)
        out = []
        for r in rows or []:
            try:
                out.append({
                    "date": str(r.get("date") or r.get("trade_date") or "")[:10],
                    "high": float(r.get("high")), "low": float(r.get("low")),
                    "close": float(r.get("close")),
                    "turnover": (float(r["turnover_rate"]) / 100.0
                                 if r.get("turnover_rate") not in (None, "") else None),
                })
            except (TypeError, ValueError, KeyError):
                continue
        return out
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] {code} 日K失败: {exc}", flush=True)
        return []


# 🔴 `_cleared_losers` 已删除（2026-12-27）。它按 `_derive_holdings` 的
#     「net_shares == 0」判定 —— 会漏掉 11-18 那种「卖到只剩 20 股」的真清仓，
#     而且亏损口径（全局累计）与 clear_events（本轮）互相打架。
#     现在统一走 _reentry_cleared_codes（按清仓事件判定）。


def _reentry_cleared_codes(min_loss_cny: float) -> list[dict]:
    """扫出「已清仓 + 亏大钱」的票 —— 口径按**清仓事件**而不是「净持仓归零」。

    🔴 为什么不看净持仓（2026-12-27 实测踩到）：
    00100 在 11-18 卖到只剩 20 股（峰值 3780 的 0.5%），**净持仓 ≠ 0**，
    按「归零」判定会漏掉**恰恰是用户最在意的那次** —— 用户复盘时说
    「我十一月份割在 116.75」，而系统取到的是 12-04 那次。

    ⇒ 口径全部交给 reentry_watch.clear_events（纯逻辑、可离线单测）：
      · **归零**：卖出后净持仓 = 0 → 清仓（12-04 / 12-11 那两次）；
      · **打穿**：卖出把净持仓打到本轮峰值 5% 以下 → 清仓（11-18 那次）；
      · **同日买回作废**：当天又买回来 = 日内做 T，不是止损清空（11-10 那次）。

    亏损门槛按**亏得最狠那次清仓**的本轮已实现盈亏算 ——
    「我哪一次割得最疼」才是这个监控要回答的问题。
    """
    out = []
    rate = _hkd_cny_rate()
    try:
        all_trades = _query_trades()
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] 流水查询失败: {exc}", flush=True)
        return out
    groups: dict[str, list] = {}
    for t in all_trades or []:
        groups.setdefault(t.get("code"), []).append(t)
    names = _stock_names(list(groups))
    for code, ts in groups.items():
        try:
            ev = reentry_watch.worst_clear_event(ts)
        except ValueError as exc:
            # 账目不合法（卖出超过当时持股）→ 跳过这一只。
            # 🔴 不能让一只脏票把整轮扫描带崩（那样所有票都建不上监控）。
            print(f"[reentry] {code} 流水不合法，跳过: {exc}", flush=True)
            continue
        if not ev:
            continue          # 从没清仓过 → 不是「清仓票」
        net, peak = reentry_watch.position_after(ts)
        if not reentry_watch.is_cleared(net, peak):
            continue          # 后来又买回来了 → 现在有持仓，走做T引擎
        pnl = float(ev.get("realized") or 0.0)
        is_hk = _is_hk_code(code)
        cny = pnl * (rate if is_hk and rate else 1.0)
        ok, _why = reentry_watch.qualifies_for_reentry(cny, min_loss_cny)
        if not ok:
            continue
        out.append({"code": code, "name": names.get(code, code),
                    "loss_cny": round(cny, 2), "loss_raw": pnl,
                    "clear_date": str(ev.get("date") or "")[:10],
                    "clear_price": float(ev.get("price") or 0.0),
                    "net_after": net, "peak": peak})
    out.sort(key=lambda x: x["loss_cny"])
    return out


def _is_hk_code(code: str) -> bool:
    """港股判定 —— **直接用系统的 `_market_of`**，不自己发明一套。

    踩过的坑（2026-12-27）：本函数原来写的是「5 位数字且首位不是 0/3」，
    于是 **00100（MiniMax）被判成 A 股** —— 它的港币亏损 -119974 HKD
    被当成 -12 万人民币去比门槛（现为 2 万），差着 0.85 的汇率，结论直接错。
    口径统一走 `_market_of`：5 位 = 港股，6 位 = A 股。
    """
    return _market_of(str(code or "").strip()) == "hk"


# 🔴 `_reentry_clear_price` 已删除（2026-12-27）：清仓事件的均价与日期
#     现在由 reentry_watch.worst_clear_event() 直接给出（同一个口径、同一次回放），
#     不再单独开一条查询路径。


def _reentry_on_clear(code: str) -> dict | None:
    """卖出后判断这只票是否**清仓 + 亏大钱**，是就立刻立一条接回监控。

    返回 {"created": bool, "watch_id", "target", "why"} 或 None（没触发条件）。
    接回位按**清仓当天**的筹码分布算（见 _reentry_chip 的实测依据）。
    """
    conf = _reentry_watch_conf()
    if not conf.get("enabled") or not conf.get("auto_create"):
        return None
    if _IS_REPLICA:
        return None
    code = reentry_watch.normalize_code(code)
    try:
        trades = _query_trades(code)
        if not trades:
            return None
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] {code} 流水查询失败: {exc}", flush=True)
        return None
    # 刚卖出清仓 → 取**最近一次**清仓事件（就是刚才这次）
    ev = reentry_watch.latest_clear_event(trades)
    if not ev:
        return None
    # 🔴 必须是**最后一笔**交易对应的那次清仓 —— 否则用户只是小卖一笔，
    # 却拿历史上某次清仓的价去接回位（口径会错到别的日期）。
    last_date = str(trades[-1].get("trade_date") or "")[:10] if trades else ""
    if str(ev.get("date") or "") != last_date:
        return None
    net, peak = reentry_watch.position_after(trades)
    if not reentry_watch.is_cleared(net, peak):
        return None          # 还没清仓（还有持仓）→ 不该立接回监控
    pnl = float(ev.get("realized") or 0.0)
    rate = _hkd_cny_rate()
    cny = pnl * (rate if _is_hk_code(code) and rate else 1.0)
    ok, why = reentry_watch.qualifies_for_reentry(cny, conf["min_loss_cny"])
    if not ok:
        return None
    clear_px = float(ev.get("price") or 0.0)
    clear_date = str(ev.get("date") or "")
    chip = _reentry_chip(code, price=0.0, as_of=clear_date)
    target, lo, hi, src, chip_why = reentry_watch.derive_target(chip)
    if target <= 0:
        # ⚠️ 算不出接回位**也要建监控**（2026-12-27 改口径）：触发条件是
        #    「系统机会判断 + 止跌确认」，不依赖价格；算不出价只是少一条参考。
        #    老语义在这里直接丢掉一条监控 —— 那正是漏报的来源。
        print(f"[reentry] {code} 算不出接回位（不影响监控，仅少一条参考）: "
              f"{chip_why}", flush=True)
    with get_conn() as conn:
        if code in reentry_watch.active_codes(conn):
            return {"created": False, "why": "该票已有接回监控"}
        res = reentry_watch.add_watch(
            conn, code=code, target=target, target_low=lo, target_high=hi,
            target_src=src, loss_cny=round(cny, 2), clear_price=clear_px,
            clear_date=clear_date, name=_stock_names([code]).get(code, code),
            note="止损清仓，亏 %.0f 元（触发：系统判「可考虑新建仓」+ 止跌确认）"
                 % (-cny), source="auto",
            expires_at=reentry_watch.default_expires_at(days=conf["expire_days"]))
    if not res.get("ok"):
        return {"created": False, "why": res.get("error")}
    print(f"[reentry] {code} 清仓接回监控已建: 接回位 {target}（{src}）", flush=True)
    return {"created": True, "watch_id": res.get("id"), "target": target,
            "target_low": lo, "target_high": hi, "src": src, "why": chip_why}


def _reentry_auto_create(conf: dict) -> dict:
    """扫清仓亏钱票 → 算接回位 → 建监控。返回统计。

    幂等：已有 active 监控的票跳过（同票唯一索引也兜底）。
    """
    stats = {"scanned": 0, "created": 0, "skipped": 0, "items": []}
    if _IS_REPLICA:
        return stats
    try:
        losers = _reentry_cleared_codes(conf["min_loss_cny"])
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] 扫清仓票失败: {exc}", flush=True)
        return stats
    stats["scanned"] = len(losers)
    if not losers:
        return stats
    with get_conn() as conn:
        active = reentry_watch.active_codes(conn)
        actives = reentry_watch.list_watches(conn, status="active", limit=200)
    if len(actives) >= conf["max_active"]:
        stats["skipped"] = len(losers)
        return stats
    for item in losers:
        code = reentry_watch.normalize_code(item["code"])
        if code in active:
            stats["skipped"] += 1
            continue
        if len(actives) + stats["created"] >= conf["max_active"]:
            stats["skipped"] += 1
            continue
        clear_px = float(item.get("clear_price") or 0.0)
        clear_date = str(item.get("clear_date") or "")
        # 接回位用**清仓当天**的筹码算（见 _reentry_chip 的实测依据）——
        # 「清仓那一刻该在哪接回」才是这个监控要回答的问题。
        chip = _reentry_chip(code, price=0.0, as_of=clear_date)
        target, lo, hi, src, why = reentry_watch.derive_target(chip)
        if target <= 0:
            # 算不出接回位**照样建**（2026-12-27 改口径）：触发看系统判断，
            # 不看价格；少一条参考信息不该让这条监控消失。
            print(f"[reentry] {code} 算不出接回位（不影响监控）: {why}", flush=True)
        price = 0.0
        try:
            q = (fetch_quotes([code]) or {}).get(code) or {}
            price = float(q.get("price") or 0)
        except Exception:  # noqa: BLE001
            price = 0.0
        with get_conn() as conn:
            res = reentry_watch.add_watch(
                conn, code=code, target=target, target_low=lo, target_high=hi,
                target_src=src, loss_cny=item["loss_cny"], clear_price=clear_px,
                clear_date=clear_date, name=item["name"],
                note="止损清仓，亏 %.0f 元（触发：系统判「可考虑新建仓」+ 止跌确认）"
                     % (-item["loss_cny"]),
                source="auto",
                expires_at=reentry_watch.default_expires_at(days=conf["expire_days"]))
        if res.get("ok"):
            stats["created"] += 1
            stats["items"].append({"code": code, "ok": True, "id": res.get("id"),
                                   "target": target, "src": src, "why": why})
        else:
            stats["skipped"] += 1
            stats["items"].append({"code": code, "ok": False, "why": res.get("error")})
    return stats


def _reentry_picker_verdicts(codes: list) -> dict:
    """接回监控这几只票，跑一遍**实盘那套「这只票能不能买」的判断**。

    复用 `stock_picker`（**不新造一把尺子**）：真实胜率回测 + R1/R2 风控闸门
    + 市场温度择时 ⇒ 三档结论 buy / watch / avoid。只有它给 buy 才算
    「系统认为有机会」。

    🔴 打分池**必须限定**成接回监控的这几只：全池 121 只实测会把单 worker
    行情服务打出 30~40s read timeout（一轮 >10 分钟），定时任务扛不住。
    """
    cl = [str(c) for c in dict.fromkeys(codes or []) if c]
    if not cl:
        return {}
    conf = stock_picker.conf_of(_picker_conf())
    # build_result 只返回 top_n ⇒ 必须把 top_n 提到票数，否则会被截断
    conf["top_n"] = max(len(cl), int(conf.get("top_n") or 0))
    try:
        deps = _picker_deps(conf, run_backtest=False, codes=cl)
        ctx = stock_picker.collect(deps, conf)
        res = stock_picker.build_result(ctx, conf)
    except Exception as exc:                    # noqa: BLE001
        print("[reentry] 实盘选股判定失败: %s: %s"
              % (type(exc).__name__, str(exc)[:150]), flush=True)
        return {}
    out: dict = {}
    for it in (res.get("candidates") or []):
        code = reentry_watch.normalize_code(it.get("code"))
        if not code:
            continue
        out[code] = {
            "action": str(it.get("action") or ""),
            "action_text": str(it.get("action_text") or ""),
            "total": it.get("total"),
            "confidence": it.get("confidence"),
            "components": it.get("components") or {},
            "reasons": it.get("reasons") or [],
            "gates": it.get("gates") or [],
        }
    return out


def _reentry_verdict_why(v: dict, action: str) -> str:
    """把 picker 的结论压成一句人话，落库用（回答「为什么没提醒」）。"""
    parts = ["系统判断：%s" % reentry_watch.ACTION_LABEL.get(action, action)]
    if v.get("total") is not None:
        try:
            parts.append("评分 %.1f" % float(v.get("total")))
        except (TypeError, ValueError):
            pass
    for r in (v.get("reasons") or [])[:3]:
        parts.append(str(r)[:120])
    return "；".join(parts)


def _reentry_zone(code: str, price: float = 0.0) -> dict:
    """命中那一刻现算「当前筹码支撑区」（只作文案参考，不参与判定）。

    为什么在**命中时**才算而不是清仓时算一次：接回位是清仓那天冻结的，
    现在的支撑区早就变了 —— 给用户看的是**当下**能作参考的位置。
    """
    try:
        chip = _reentry_chip(code, price=price, as_of="")
    except Exception as exc:                    # noqa: BLE001
        print("[reentry] %s 支撑区计算失败: %s" % (code, exc), flush=True)
        return {}
    return reentry_watch.derive_zone(chip)


def _reentry_notify(row: dict, price: float, change_pct=None, now=None,
                    stab_why: str = "", verdict: dict | None = None,
                    zone: dict | None = None, weak: bool = False,
                    oversold: dict | None = None,
                    policy_env: dict | None = None) -> dict:
    """命中 → 推一条微信提醒（event=price_watch，复用同一条通道）。

    🔴 标题口径随 2026-12-27 改口径一起换掉：不再说「跌到位可接回」
    （那是价格闸的说法），改成「**系统判断可以接回**」。

    🔴 弱提醒档（weak=True）标题写「**跌到位提示（系统不看好）**」——
    系统判的是 avoid/watch，文案必须如实说，**不许写成「可以接回」**。
    """
    now = now or datetime.now()
    code = reentry_watch.normalize_code(row.get("code"))
    if weak:
        title = "⚠️ 跌到位提示（系统不看好）：%s（%s）" % (row.get("name") or code, code)
    else:
        title = "🔔 系统判断可以接回：%s（%s）" % (row.get("name") or code, code)
    msg = reentry_watch.build_message(row, price=price, change_pct=change_pct,
                                      now=now, stab_why=stab_why,
                                      verdict=verdict, zone=zone, weak=weak,
                                      oversold=oversold, policy_env=policy_env)
    try:
        return notifier.notify(title, msg, event="price_watch")
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] 推送失败: {exc}", flush=True)
        return {"sent": False, "error": str(exc)}


# ---------------- 超跌三维度（2026-12-27 用户口径） ----------------
# 「超跌不能只按我清仓价格，还得看他的同行，以及他自身的估值」
# ⇒ 自身跌幅 + 同行相对 + 自身估值，判定逻辑全在 oversold.py（纯逻辑、可离线单测）。

# 超跌判定**每天算一次**就够：三个维度用的都是日K口径，
# 每 10 分钟重算一遍只是白烧数据库（远端库一行往返 ~65ms）。
_OVERSOLD_CACHE: dict = {}
_OVERSOLD_LOCK = threading.Lock()

# 市场级「稳市/救市」关键词（2026-12-27 实测：tight 词表近 5 日命中
# 11-26 = 87 条、11-16 = 36 条、12-24 = 61 条，有区分度）。
# 🔴 词表要**紧**：太宽会把「资本市场/增持/回购」这类日常新闻全算进来，
# 政策环境就变成「每天都成立」的废话信号（replay 那次踩过：policy 恒定 65）。
POLICY_ENV_KEYWORDS = (
    "稳市", "救市", "平准基金", "汇金", "国家队", "融资保证金",
    "做市商", "提振", "稳预期", "中长期资金入市", "降费", "国常会",
)


def _reentry_oversold(row: dict, code: str, as_of: str = "") -> dict:
    """超跌三维度判定。**按天缓存**（三个维度都是日K口径）。"""
    oc = (_reentry_watch_conf().get("oversold") or {})
    today = (as_of or datetime.now().strftime("%Y-%m-%d"))[:10]
    with _OVERSOLD_LOCK:
        hit = _OVERSOLD_CACHE.get(code)
        if hit and hit.get("date") == today:
            return hit.get("res") or {}
    try:
        with get_conn() as conn:
            res = oversold.evaluate_code(
                conn, code, price=None,
                clear_price=(row or {}).get("clear_price"),
                as_of=today, conf=oc)
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] {code} 超跌判定失败: {exc}", flush=True)
        return {}
    with _OVERSOLD_LOCK:
        _OVERSOLD_CACHE[code] = {"date": today, "res": res}
    return res


def _reentry_oversold_why(res: dict) -> str:
    """超跌判定压成一句人话（落库/文案用）。"""
    if not res:
        return "超跌判定不可用"
    dims = res.get("dims") or {}
    bits = []
    for key, label in (("self_drop", "自身跌幅"),
                       ("peer_relative", "同行相对"),
                       ("valuation", "自身估值")):
        d = dims.get(key) or {}
        mark = "成立" if d.get("ok") else ("不成立" if d.get("data_ok") else "判不了")
        why = str(d.get("why") or "")
        bits.append("%s%s%s" % (label, mark, ("（%s）" % why) if why else ""))
    extra = ""


    cyc = res.get("cycle_peak") or {}

    if cyc:

        _mark = ("周期顶部否决" if cyc.get("ok") else

                 ("周期顶部不成立" if cyc.get("data_ok") else "周期顶部判不了"))

        bits.append("%s（%s）" % (_mark, cyc.get("why") or ""))

    if res.get("data_date") and res.get("as_of") and res["data_date"] != res["as_of"]:
        extra = "；数据截至 %s" % res["data_date"]
    return "%s（%d 分）%s" % ("超跌成立" if res.get("ok") else "超跌不成立",
                            int(res.get("score") or 0),
                            "；".join(bits) + extra)


def _reentry_policy_env(conf: dict | None = None, now=None) -> dict:
    """市场级「政策环境」：近 N 日全市场稳市/救市政策原文条数。

    🔴 为什么是**市场级**而不是逐股关联（2026-12-27 用户定调）：
       「这些政策就是为超跌股吹起的信号」—— 稳市政策抬的是**超跌股整体
       的重估空间**，把它逐条挂到某只票上，是把市场级 beta 当个股 alpha
       用，口径就错了（这正是 policy 分项对超跌票天然无效的原因）。
    """
    conf = conf or _reentry_watch_conf()
    wc = (conf.get("weak_alert") or {})
    days = int(wc.get("policy_env_days") or 5)
    need = int(wc.get("policy_env_min") or 50)
    now = now or datetime.now()
    since = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM sa_news"
                " WHERE publish_time >= %s AND title LIKE ANY(%s)",
                (since, ["%" + k + "%" for k in POLICY_ENV_KEYWORDS]))
            n = int(cur.fetchone()[0] or 0)
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] 政策环境取数失败: {exc}", flush=True)
        return {"count": None, "ok": False,
                "why": "政策环境取数失败：%s" % exc}
    ok = n >= need
    return {"count": n, "ok": ok, "days": days, "need": need,
            "why": "近%d日稳市政策原文 %d 条（门槛 %d，%s）"
                   % (days, n, need, "已到线" if ok else "没到线")}


def _reentry_stabilizing(code: str, ref_price: float | None = None) -> tuple[bool, str]:
    """分时止跌确认（复用做T引擎口径，不发明第二套）。

    下行方向必须先确认止跌才接回 —— 否则会在下跌途中一路接回、越接越低。

    🔴 2026-12-30：与做T接回腿统一到**严格口径**（≥30 分钟交易窗口 +
    站上当日均价 + 深跌保护）。旧口径只要 7 根 1 分钟 bar（≈开盘 6 分钟），
    清仓接回监控同样会被开盘那几分钟的小反弹骗过去。
    ref_price = 清仓价 ⇒ 用来判「深跌」。
    """
    try:
        import t_trading as TT
        intraday = market_data.fetch_intraday(code, "m5", 320)
        bars = (intraday or {}).get("bars") or []
        _price = None
        if bars:
            try:
                _price = float(bars[-1].get("close") or 0) or None
            except (TypeError, ValueError):
                _price = None
        _deep = False
        if ref_price and _price:
            try:
                _deep = (_price / float(ref_price) - 1) * 100.0 <= -8.0
            except (TypeError, ValueError, ZeroDivisionError):
                _deep = False
        return TT.stabilizing(bars, n=6, vwap=(intraday or {}).get("vwap"),
                               price=_price, min_span_minutes=30, deep=_deep)
    except Exception as exc:  # noqa: BLE001
        return False, "止跌判定失败：%s" % exc


def _reentry_watch_round(conf: dict | None = None) -> dict:
    """跑一轮接回监控。

    🔴 口径（2026-12-27 用户改）：主档触发 = **系统机会判断（实盘 stock_picker
    判「可考虑新建仓」）+ 分时止跌确认**。接回位**不再**是价格门槛，
    只在文案里当参考（现价相对你割的时候贵/便宜多少、当前支撑区在哪）。

    🔴 口径（2026-12-27 用户二次改）：**超跌不能只按我清仓价格，还得看
    它的同行，以及它自身的估值** ⇒ 加了「超跌三维度」（oversold.py）：
    自身跌幅 + 同行相对 + 自身估值。

    🔴 弱提醒档（2026-12-27 用户定调「政策就是为超跌股吹起的信号」）：
    系统判 watch/avoid 时，如果**超跌成立 + 政策环境成立 + 止跌成立**，
    也提示一次，但文案必须写明「系统不看好，这只是跌到位，你自己决定」。

    顺序（每一步都省调用）：新鲜行情闸 → 系统判定（批量，一次）→
    超跌三维度（按天缓存）→ 政策环境（一轮一次）→ 只有闸门齐了才拉分时
    做止跌确认 → 冷却 → 推微信 + 落库。
    """
    conf = conf or _reentry_watch_conf()
    now = datetime.now()
    if _IS_REPLICA:
        return {"checked": 0, "triggered": [], "expired": 0,
                "skipped": "replica 只读实例不判价"}
    out = {"checked": 0, "triggered": [], "expired": 0, "verdicts": {}}
    with get_conn() as conn:
        out["expired"] = reentry_watch.expire_due(conn, now=now)
        rows = reentry_watch.due_watches(conn, now=now)
    if not rows:
        return out
    out["checked"] = len(rows)
    try:
        codes = [reentry_watch.normalize_code(r.get("code")) for r in rows
                 if r.get("code")]
        quotes = fetch_quotes(codes)
    except Exception as exc:  # noqa: BLE001
        print(f"[reentry] 行情拉取失败: {exc}", flush=True)
        quotes = {}
    # ── 第一步：系统机会判断（实盘那把尺子；打分池限定为接回这几只） ──
    verdicts = _reentry_picker_verdicts(codes)
    # ── 第二步：市场级政策环境（一轮只查一次，所有票共用） ──
    weak_conf = conf.get("weak_alert") or {}
    weak_enabled = bool(weak_conf.get("enabled", True))
    if weak_enabled:
        pol = _reentry_policy_env(conf, now=now)
    else:
        pol = {"count": None, "ok": False, "why": "弱提醒档已关闭"}
    stale = 0
    skipped_st = 0
    not_buy = 0
    not_stab = 0
    no_verdict = 0
    no_quote = 0
    cooldown = 0
    weak_try = 0
    for row in rows:
        code = reentry_watch.normalize_code(row.get("code"))
        q = (quotes or {}).get(code) or {}
        # 🔴 ST/退市风险票**不推接回提醒** —— 用户 2026-12-27 给的例外：
        #    「除非它变 ST 要退市」。这种票没有「跌到位就能接回」的前提，
        #    推提醒等于劝他在退市风险股上抄底。
        nm = str(q.get("name") or row.get("name") or "")
        if reentry_watch.is_risk_warning(nm):
            skipped_st += 1
            continue
        # ── 第二步之二：超跌三维度（自身跌幅 + 同行相对 + 自身估值）**每轮必落库** ──
        #    🔴 必须放在「行情取不到 / 行情旧 / 系统无结论」三个 continue **之前**：
        #    超跌是**日K口径**的判断（读日K收盘价），跟实时行情新不新鲜**无关**。
        #    2026-12-28 实测：夜盘休市时 7 条全部「行情旧跳过」⇒ 落库那一步
        #    一次都没执行 ⇒ oversold_action/score/policy_env 三列全空 ⇒
        #    用户问「为什么没提醒」时答不出来（正是本轮要修的老毛病）。
        ov = _reentry_oversold(row, code)
        ov_why = _reentry_oversold_why(ov)
        with get_conn() as conn:
            reentry_watch.record_oversold(
                conn, row.get("id"), bool(ov.get("ok")), ov.get("score"),
                ov_why, pol.get("count"), pol.get("why"), now=now)
        try:
            price = float(q.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        # ── 判定结果**每轮都落库**，不管后面判不判 ──
        #    「为什么没提醒我」的答案就在这几列里；不落库就只能说「没触发」。
        v = verdicts.get(code) or {}
        action = str(v.get("action") or "")
        if not action:
            no_verdict += 1
            with get_conn() as conn:
                reentry_watch.record_verdict(
                    conn, row.get("id"), "", None, None,
                    "系统判断不可用（实盘选股本轮没给出结论）", price or None, now=now)
            continue
        out["verdicts"][code] = action
        if price <= 0:
            # 🔴 行情取不到（源挂了/超时）→ 本轮不判，但**必须计数**。
            no_quote += 1
            with get_conn() as conn:
                reentry_watch.record_verdict(
                    conn, row.get("id"), action, v.get("total"), v.get("confidence"),
                    "系统判断：%s，但行情取不到（%s）"
                    % (reentry_watch.ACTION_LABEL.get(action, action),
                       q.get("error") or "无报价"), None, now=now)
            continue
        fresh, why_fresh = price_watch.quote_is_fresh(
            q, now=now, max_age_minutes=conf["max_quote_age_min"])
        if not fresh:
            stale += 1
            with get_conn() as conn:
                reentry_watch.record_verdict(
                    conn, row.get("id"), action, v.get("total"), v.get("confidence"),
                    "系统判断：%s，但行情不能用：%s"
                    % (reentry_watch.ACTION_LABEL.get(action, action), why_fresh),
                    price, now=now)
            continue
        # ── 第四步：主档（系统判可买）/ 弱提醒档（系统不看好但跌到位） ──
        weak = False
        if action == reentry_watch.ACTION_BUY:
            stab_ok, stab_why = _reentry_stabilizing(code, row.get("clear_price"))
            hit, detail = reentry_watch.eval_opportunity(row, action, stab_ok, stab_why)
        else:
            not_buy += 1
            if not (weak_enabled and ov.get("ok") and pol.get("ok")):
                with get_conn() as conn:
                    reentry_watch.record_verdict(
                        conn, row.get("id"), action, v.get("total"), v.get("confidence"),
                        _reentry_verdict_why(v, action)
                        + "；弱提醒档未成立（超跌/政策环境没同时成立）",
                        price, now=now)
                continue
            # 只有「超跌 + 政策环境」都成立才去拉分时（省网络调用）
            weak_try += 1
            stab_ok, stab_why = _reentry_stabilizing(code, row.get("clear_price"))
            hit, detail = reentry_watch.eval_weak_opportunity(
                row, action, bool(ov.get("ok")), ov_why,
                stab_ok, stab_why, bool(pol.get("ok")), pol.get("why"))
            weak = True
        if not hit:
            not_stab += 1
            with get_conn() as conn:
                reentry_watch.record_verdict(
                    conn, row.get("id"), action, v.get("total"), v.get("confidence"),
                    detail, price, now=now)
            continue
        # ── 第五步：冷却（机会会来也走，不一次消耗） ──
        cd, cd_why = reentry_watch.in_cooldown(row, now=now)
        if cd:
            cooldown += 1
            with get_conn() as conn:
                reentry_watch.record_verdict(
                    conn, row.get("id"), action, v.get("total"), v.get("confidence"),
                    "命中但冷却中：%s" % cd_why, price, now=now)
            continue
        with get_conn() as conn:
            changed = reentry_watch.mark_alerted(conn, row.get("id"), price, now=now)
        if not changed:
            continue
        zone = _reentry_zone(code, price)
        _reentry_notify(row, price, q.get("change_pct"), now=now, stab_why=stab_why,
                        verdict=v, zone=zone, weak=weak,
                        oversold={"why": ov_why},
                        policy_env={"why": pol.get("why")})
        out["triggered"].append({"id": row.get("id"), "code": code, "price": price,
                                  "weak": weak, "detail": detail})
    # 心跳：让「系统在盯着」这件事**可见**。
    # 2026-12-27 用户问「为什么没提醒我」—— 静默的守护线程没法自证，
    # 一行心跳就能在日志里看到「N 条在盯、系统判了几只、命中几条」。
    print("[reentry] 轮询 %d 条：系统判定 %d（可买 %d，观望/不买 %d，"
          "可买但未止跌 %d），超跌+政策成立进弱提醒 %d，行情取不到 %d，"
          "行情旧跳过 %d，ST跳过 %d，无结论 %d，冷却 %d，命中 %d，"
          "政策环境 %s"
          % (out["checked"], len(out["verdicts"]),
             sum(1 for a in out["verdicts"].values() if a == "buy"),
             not_buy, not_stab, weak_try, no_quote, stale, skipped_st,
             no_verdict, cooldown, len(out["triggered"]),
             pol.get("why") or "-"), flush=True)
    return out


def _reentry_watch_loop():
    """清仓接回监控守护线程：每轮先补建监控，再判价。

    只提醒、绝不下单。
    """
    while True:
        try:
            conf = _reentry_watch_conf()
            if conf.get("enabled"):
                if conf.get("auto_create"):
                    st = _reentry_auto_create(conf)
                    if st.get("created"):
                        print("[reentry] 新建监控 %d 条: %s"
                              % (st["created"],
                                 ", ".join("%s@%s" % (i.get("code"), i.get("target"))
                                           for i in st.get("items", [])
                                           if i.get("ok"))), flush=True)
                res = _reentry_watch_round(conf)
                if res.get("triggered"):
                    print("[reentry] 命中 %d 条: %s"
                          % (len(res["triggered"]),
                             ", ".join("%s@%s" % (t["code"], t["price"])
                                       for t in res["triggered"])), flush=True)
            time.sleep(max(60, int(conf.get("interval_minutes") or 10) * 60))
        except Exception as exc:  # noqa: BLE001
            print(f"[reentry] loop error: {exc}", flush=True)
            time.sleep(60)


def _oversold_clear_price(conn, code: str) -> float:
    """该票的清仓价（接回监控里的清仓卖出均价）。没有 ⇒ 0。

    🔴 为什么端点也要查它（2026-12-28 实测）：接回轮询 _reentry_oversold()
       传的是 row['clear_price']，端点原来传 None ⇒ **同一只票两套结论**
       （600478：落库 ok/65 分，端点只有 25 分「不成立」）。
       D1 的定义（AGENTS.md）本来就含「现价比你清仓价低 >=15%」这一半，
       端点漏了 ⇒ 补上，口径与轮询完全一致。
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT clear_price FROM sa_reentry_watch "
                "WHERE code = %s AND clear_price > 0 "
                "ORDER BY (status = 'active') DESC, created_at DESC LIMIT 1",
                (code,))
            row = cur.fetchone()
    except Exception as exc:                       # noqa: BLE001
        print(f"[oversold] 查 {code} 清仓价失败: {exc}", flush=True)
        return 0.0
    try:
        return float(row[0]) if row and row[0] is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _oversold_result(code: str, as_of: str = "") -> dict:
    """超跌三维度 + 周期顶部否决（端点与微信指令共用这一份逻辑）。

    🔴 口径：判定逻辑全在 oversold.py（纯逻辑、可离线单测），这里只负责
       喂配置与连接；**不造第二把尺子**。
    """
    oc = (_reentry_watch_conf().get("oversold") or {})
    day = (as_of or datetime.now().strftime("%Y-%m-%d"))[:10]
    with get_conn() as conn:
        cp = _oversold_clear_price(conn, code)
        return oversold.evaluate_code(conn, code, price=None,
                                      clear_price=(cp or None),
                                      as_of=day, conf=oc)


def _data_freshness_result() -> dict:
    """四张表 × 买过的票 的新鲜度巡检（只读；补拉由 cron / --repair 做）。"""
    with get_conn() as conn:
        return data_freshness.check_all(conn)


@app.get("/api/oversold")
def api_oversold(code: str = "", as_of: str = ""):
    """超跌三维度 + 周期顶部否决。code 必填（A 股 6 位 / 港股 5 位）。

    微信机器人的 oversold_check 工具与「超跌 <代码>」指令都走这里。
    """
    code = (code or "").strip()
    if not code:
        raise HTTPException(400, "code 必填（A 股 6 位 / 港股 5 位）")
    return _oversold_result(code, as_of=as_of)


@app.get("/api/data-freshness")
def api_data_freshness():
    """数据新鲜度巡检（四张表 × 买过的票）。只读。"""
    return _data_freshness_result()


@app.get("/api/reentry-watch")
def list_reentry_watches(status: str = "", limit: int = 50, with_quotes: bool = True):
    """列清仓接回监控。status 空 = 全部（active/triggered/expired/cancelled）。"""
    with get_conn() as conn:
        rows = reentry_watch.list_watches(conn, status=status, limit=limit)
    quotes = {}
    if with_quotes and rows:
        try:
            codes = [reentry_watch.normalize_code(r.get("code")) for r in rows
                     if r.get("code")]
            quotes = fetch_quotes(codes)
        except Exception as exc:  # noqa: BLE001
            print(f"[reentry] 列表行情失败: {exc}", flush=True)
    items = []
    for r in rows:
        item = dict(r)
        q = (quotes or {}).get(reentry_watch.normalize_code(r.get("code"))) or {}
        item["price"] = q.get("price")
        item["change_pct"] = q.get("change_pct")
        item["describe"] = reentry_watch.describe_watch(r, price=q.get("price"))
        items.append(item)
    return {"count": len(items), "items": items}


@app.delete("/api/reentry-watch/{watch_id}")
def cancel_reentry_watch(watch_id: int):
    """取消一条接回监控。"""
    with get_conn() as conn:
        res = reentry_watch.cancel_watch(conn, watch_id)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "取消失败")
    return {"ok": True, "id": watch_id}


@app.post("/api/reentry-watch/check")
def check_reentry_watches_now():
    """立刻跑一轮接回监控（不等守护线程；也供排查用）。"""
    return _reentry_watch_round()


@app.post("/api/reentry-watch/scan")
def scan_reentry_watches_now():
    """立刻扫一遍清仓亏钱票并补建监控（不等守护线程；也供排查用）。"""
    return _reentry_auto_create(_reentry_watch_conf())



@app.delete("/api/holdings/{code}")
def remove_holding(code: str):
    """清账：删除该股票的全部交易流水（持仓由流水推导，删完即清）。"""
    normalized = _normalize_code(code)
    with get_conn() as conn, conn.cursor() as cur:
        # 2026-12-13 截图存证：清账要把这批流水的截图文件一并清掉。
        cur.execute("SELECT img_name FROM sa_trades WHERE code = %s", (normalized,))
        imgs = [r[0] for r in cur.fetchall() if r and r[0]]
        cur.execute("DELETE FROM sa_trades WHERE code = %s", (normalized,))
        if cur.rowcount == 0:
            raise HTTPException(404, f"{normalized} 无交易流水")
    for _img in imgs:
        trade_evidence.delete_image(_img)
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    return {"ok": True, "removed": normalized, "trades_deleted": cur.rowcount,
            "evidence_deleted": len(imgs)}


# ---------------- 实盘快照 & 操作胜率（trade_snapshot.py，只读复盘） ----------------
# 快照走侧车 data/trade_snapshots.json，不改 schema、不碰 sa_trades 写入路径。
# 完整口径（差额公式 / 胜率定义 / 币种）见 trade_snapshot.py 的模块 docstring。

class SnapshotIn(BaseModel):
    date: str = Field(default="", description="YYYY-MM-DD；留空=今天，可补打历史")
    label: str = Field(default="", max_length=40)


def _ts_fx() -> tuple[float, str]:
    rate = _hkd_cny_rate()
    return (float(rate), "quote") if rate else (0.851, "fallback")


def _ts_now_prices(codes) -> dict[str, float]:
    """批量实时/收盘价（一次 /quote；缺价的不进字典，报告会点名）。"""
    codes = sorted({c for c in codes if c})
    if not codes:
        return {}
    quotes = fetch_quotes(codes)
    out = {}
    for c, q in quotes.items():
        try:
            p = float(q.get("price"))
            if p > 0:
                out[c] = p
        except (TypeError, ValueError):
            continue
    return out


def _ts_close_on(code: str, date: str, days: int = 400):
    """取 <= date 的最后一根日K收盘（前复权，经 101 /kline）→ (price, price_date)。"""
    try:
        # 解析交给 trade_snapshot.parse_close_on（有离线单测）：101 的行是
        # 「日期,收盘价」，自己 split 手滑按「价格,日期」解包会让基准价全空。
        return trade_snapshot.parse_close_on(
            _em_kline_fields(_tx_symbol(code), days, "f51,f53"), date)
    except Exception as exc:
        print(f"[snapshot] {code} 历史收盘价失败: {exc}", flush=True)
        return (None, None)


def _ts_snapshot_prices(codes: list[str], date: str):
    """补打历史快照时并发取各票当日（或前一交易日）收盘价。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    prices, pdates = {}, {}
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        futs = {pool.submit(_ts_close_on, c, date): c for c in codes}
        done = set()
        try:
            for fut in as_completed(futs, timeout=75):
                c = futs[fut]
                done.add(c)
                try:
                    p, d = fut.result()
                except Exception:
                    p, d = None, None
                if p:
                    prices[c], pdates[c] = p, d
        except Exception as exc:
            print(f"[snapshot] 历史收盘价批量超时/异常: {exc}", flush=True)
        for c in codes:
            if c not in done:
                print(f"[snapshot] {c} 未取到 {date} 收盘价（超时）", flush=True)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return prices, pdates


def _ts_pick_snapshot(date: str) -> dict | None:
    return next((s for s in trade_snapshot.list_snapshots() if s.get("date") == date), None)


@app.get("/api/trade-snapshots")
def trade_snapshots_list():
    snaps = trade_snapshot.list_snapshots()
    return {"ok": True, "status": trade_snapshot.store_status(),
            "latest": snaps[0]["date"] if snaps else None,
            "snapshots": [{"date": s.get("date"), "label": s.get("label"),
                           "created_at": s.get("created_at"), "fx": s.get("fx"),
                           "baseline_value_cny": s.get("baseline_value_cny"),
                           "positions_count": len(s.get("positions") or []),
                           "missing_prices": s.get("missing_prices") or []}
                          for s in snaps],
            "hint": "快照记录某日收盘的持仓与价格；之后随时可对比「不动」与「实际操作」。"}


@app.post("/api/trade-snapshots")
def trade_snapshots_create(body: SnapshotIn):
    date = (body.date or datetime.now().strftime("%Y-%m-%d")).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    today = datetime.now().strftime("%Y-%m-%d")
    if date > today:
        raise HTTPException(400, "不能给未来日期打快照")
    trades = _query_trades()
    positions = trade_snapshot.replay_positions(trades, date)
    if not positions:
        raise HTTPException(400, f"{date} 收盘无持仓（该日之前没有任何流水）")
    codes = sorted(positions)
    if date == today:
        # 今天直接用实时/收盘快照，1 次请求；历史日才逐票翻日K
        prices = _ts_now_prices(codes)
        pdates = {c: today for c in prices}
    else:
        prices, pdates = _ts_snapshot_prices(codes, date)
    fx, fx_source = _ts_fx()
    snap = trade_snapshot.build_snapshot(
        date, positions, prices, fx, _stock_names(codes),
        label=body.label.strip(), price_dates=pdates)
    return {"ok": True, "snapshot": snap, "fx_source": fx_source,
            "price_dates": pdates,
            "hint": ("缺价代码已记在 missing_prices，报告不会把它们当 0 算赢；"
                     "同一天重复打会覆盖，不会堆重复快照。")}


@app.delete("/api/trade-snapshots")
def trade_snapshots_delete(date: str = ""):
    date = date.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(400, "date 应为 YYYY-MM-DD")
    if not trade_snapshot.delete_snapshot(date):
        raise HTTPException(404, f"没有 {date} 的快照")
    return {"ok": True, "removed": date}


@app.get("/api/cumulative-pnl")
def cumulative_pnl_get():
    """逐票累计盈亏（从每只票的**第一笔成交**算到现在）+ 合计。

    与快照页的「累计收益」是两层：
      · 累计收益卡片 = 账户级（从开户日 2026-01-09 起，系统口径）
      · 本端点     = **逐票级**（每只票从自己的第一笔成交起），且**含已清仓的票**
        （持仓接口里清仓票的盈亏已归零，历史亏损查不到了 —— 这里只看全部流水重算）。
    口径：移动平均成本法；累计 = 已实现 + 浮动；收益率分母 = 累计买入成交额；
    港股按 fx 折人民币后再合计（HKD/CNY 不直接相加）。
    """
    import cumulative_pnl as cp
    trades = _query_trades()
    codes = sorted({str(t.get("code")) for t in trades if t.get("code")})
    prices, names = {}, {}
    if codes:
        try:
            quotes = fetch_quotes(codes)
        except Exception:              # noqa: BLE001
            quotes = {}
        for c, q in (quotes or {}).items():
            try:
                p = float(q.get("price"))
                if p > 0:
                    prices[c] = p
            except (TypeError, ValueError):
                pass
            if q.get("name"):
                names[c] = str(q["name"]).strip()
    fx, fx_source = _ts_fx()
    out = cp.compute_cumulative(trades, prices=prices, fx=fx, names=names)
    out["fx_source"] = fx_source
    out["asof"] = datetime.now().isoformat(timespec="seconds")
    return out


@app.get("/api/trade-snapshots/summary")
def trade_snapshots_summary():
    """全历史操作胜率：不依赖任何快照，以「不动」为对手盘给每笔买卖打分。"""
    trades = _query_trades()
    codes = {t["code"] for t in trades}
    prices = _ts_now_prices(codes)
    fx, fx_source = _ts_fx()
    score = trade_snapshot.score_trades(trades, prices, fx, _stock_names(sorted(codes)))
    return {"ok": True, "asof": datetime.now().isoformat(timespec="seconds"),
            "fx": round(fx, 4), "fx_source": fx_source, **score}


@app.get("/api/trade-snapshots/report")
def trade_snapshots_report(date: str = ""):
    """某份快照的「躺平 vs 实际」对照 + 该区间操作胜率。date 留空取最新快照。"""
    date = date.strip()
    snap = _ts_pick_snapshot(date) if date else (
        trade_snapshot.list_snapshots() or [None])[0]
    if not snap:
        raise HTTPException(404, "没有快照，请先打一份（可补打历史日期）")
    trades = _query_trades()
    # 2026-11-20 时间戳升级：_query_trades 的 trade_date 已带时刻，
    # 必须按「日」与快照基准日比较（[:10]），否则基准日当天的盘中流水
    # 会被误判成「基准日之后」。
    after = [t for t in trades if str(t["trade_date"])[:10] > snap["date"]]
    codes = {r["code"] for r in snap.get("positions", [])} | {t["code"] for t in after}
    prices = _ts_now_prices(codes)
    fx, fx_source = _ts_fx()
    flows = broker_cash.load_store().get("flows", [])
    rep = trade_snapshot.build_report(snap, trades, prices, fx,
                                      _stock_names(sorted(codes)), cash_flows=flows)
    # 今年累计盈亏（2026-11-23 用户指正「实际亏损 −66.07万对不上」后改主口径）：
    #   主口径 = **系统口径**（Σ total_pnl_cny：浮动+已实现，1-9 起全流水，
    #   未计费用/汇兑）——与报告里的躺平段、操作差额同一套推演口径，分解才自洽。
    #   用户实测券商 −66.07万 vs 系统 −65.51万，差 ≈5.6k ≈ 费用+汇兑折算（已知边界）。
    #   锚点口径（real_pnl_now_cny，手填基准联动）降级为参考行——它与系统口径差
    #   ≈8万 = 未覆盖缺口（手填基准 vs 系统推演，含 9-9 前盈亏/费用/手填误差）。
    #   若快照后不操作 = 快照前盈亏(= 系统累计 − 该快照操作差额) ＋ 躺平段盈亏
    #   （「保持这个快照持仓不动，今年应该亏多少」——用户公式）。
    #   差额 = 实际 − 不动 = 快照后操作比躺平多亏/少赚。
    view = _account_view()
    computed = view.get("computed") or {}
    delta_cny = rep["totals"]["delta_cny"]
    flat_gain = rep["totals"].get("flat_gain_cny")
    ytd_total = round(float(computed.get("system_total_pnl_cny") or 0.0), 2)
    anchor_real = computed.get("real_pnl_now_cny")
    before = round(ytd_total - delta_cny, 2)
    flat_total = (round(before + float(flat_gain), 2)
                  if flat_gain is not None else None)
    ytd = {"total": ytd_total, "delta": delta_cny, "before": before,
           "flat_gain": flat_gain, "flat_total": flat_total,
           "gap_vs_flat": (round(ytd_total - flat_total, 2)
                           if flat_total is not None else None),
           "anchor_real_pnl": anchor_real,
           "anchor_gap": (round(float(anchor_real) - ytd_total, 2)
                          if anchor_real is not None else None),
           "source": "system", "snap_date": snap["date"]}
    return {"ok": True, "report": rep, "fx_source": fx_source,
            "external_flow_count": rep["totals"]["external_flow_count"],
            "account": view,                  # 真实现金/总参考收益锚点，供对账行使用
            "ytd": ytd,
            "asof": datetime.now().isoformat(timespec="seconds")}


# ---------------- 银证转账（银行 ↔ 券商）入金/出金台账 ----------------
# 侧车 data/broker_cash_flows.json，不改 schema、不碰 sa_trades。
# 用途：把 trade_snapshot 里那笔「按流水推算的虚拟现金」修正成真实资金流，
# 让快照报告的「调整后账户资产」能和券商 App 对账。

class CashFlowIn(BaseModel):
    date: str = Field(default="", description="YYYY-MM-DD [HH:MM:SS]；留空=现在")
    side: str = Field(default="in", description="in 入金 / out 出金")
    amount: float = Field(default=0, gt=0, description="金额，原币")
    currency: str = Field(default="CNY", description="CNY / HKD")
    account: str = Field(default="", max_length=40)
    note: str = Field(default="", max_length=120)


class CashFlowUpdate(BaseModel):
    """2026-11-19：转账流水支持修改。id 必填，其余只传要改的字段。"""
    id: str
    date: str | None = Field(default=None, description="YYYY-MM-DD")
    side: str | None = Field(default=None, description="in 入金 / out 出金")
    amount: float | None = Field(default=None, gt=0, description="金额，原币")
    currency: str | None = Field(default=None, description="CNY / HKD")
    account: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=120)


@app.get("/api/cash-flows")
def cash_flows_list(start: str = "", end: str = ""):
    flows = broker_cash.list_flows(start=start.strip() or None, end=end.strip() or None)
    fx, fx_source = _ts_fx()
    return {"ok": True, "flows": flows, "status": broker_cash.store_status(),
            "summary": broker_cash.summarize(flows, fx=fx),
            "fx": round(fx, 4), "fx_source": fx_source,
            "hint": "只记银行↔券商之间的入金/出金；账户内买卖股票由 sa_trades 负责，不要重复记。"}


@app.post("/api/cash-flows")
def cash_flows_add(body: CashFlowIn):
    try:
        flow = broker_cash.add_flow(
            body.date.strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            body.side, body.amount, body.currency, body.note, body.account)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（出入金不算盈亏但要平移现金）
    return {"ok": True, "flow": flow}


@app.put("/api/cash-flows")
def cash_flows_update(body: CashFlowUpdate):
    """改一笔转账：保留原 id / created_at，只覆盖真正传了的字段。

    显式传 null 也视为「不修改」；要清空备注/账户请传空串。日期改到锚点基准日
    的前后会自动改变净出入金计入区间 —— 下游都是实时读侧车算的，无需额外重算。
    """
    fid = body.id.strip()
    if not fid:
        raise HTTPException(400, "id 不能为空")
    changes = {k: v for k, v in
               body.model_dump(exclude_unset=True, exclude={"id"}).items()
               if v is not None}
    try:
        flow = broker_cash.update_flow(fid, changes)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if flow is None:
        raise HTTPException(404, f"没有这笔转账 #{fid}")
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    return {"ok": True, "flow": flow}


@app.delete("/api/cash-flows")
def cash_flows_delete(id: str = ""):
    if not id.strip():
        raise HTTPException(400, "id 不能为空")
    if not broker_cash.delete_flow(id.strip()):
        raise HTTPException(404, f"没有这笔转账 #{id.strip()}")
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    return {"ok": True, "removed": id.strip()}


@app.get("/api/cash-flows/summary")
def cash_flows_summary(start: str = "", end: str = ""):
    fx, fx_source = _ts_fx()
    flows = broker_cash.list_flows(start=start.strip() or None, end=end.strip() or None)
    return {"ok": True, "summary": broker_cash.summarize(flows, fx=fx),
            "fx": round(fx, 4), "fx_source": fx_source}


# ---------------- 加仓摊薄成本预估（买入前试算，不写库） ----------------
# 为什么要单独做而不是让前端自己算：
#   1) **费用规则只在一处**。佣金最低 5 元、印花税仅卖出、港股印花税双向、
#      基金免印花税 —— 前端算一遍、后端记账算一遍，两份实现必然漂移，
#      而漂移的方向是「前端显示的回本价比真实低」。已有
#      `paper_trading.trade_fees` 是模拟盘那侧的，cost_estimate 是本工具的，
#      判据测试里断言了两者默认费率一致。
#   2) 页面要能传「分批加仓」和「预算档位」，那是多笔模拟，纯前端写易错。
#
# 口径提示（前端展示时要说明，否则用户会困惑）：
#   avg_cost_gross 账面摊薄成本 = 持仓页那个「摊薄成本」（不含任何费用）
#   avg_cost_net   真实回本价 = 含买入费用的现金 / 总股数
# 两者不一样，差额就是累计已付的佣金+过户费。

def _fee_conf_from_config() -> dict:
    """交易费用从 `fees` 配置段读（`_conf_section` 是项目里唯一的配置入口）。

    键名与 config_schema 的 `fees.*` 一致；缺段/缺键/坏值一律回落到
    `cost_estimate.FeeConf` 的默认值 —— 宁可用市场通行费率，也不要 0
    （费率 0 会让「回本价」凭空低一个数量级）。
    """
    fees = _conf_section("fees") or {}
    d = cost_estimate.FeeConf()
    mapping = {
        "commission_rate": ("a_commission_rate", d.commission_rate),
        "commission_min": ("a_commission_min", d.commission_min),
        "stamp_duty_sell": ("a_stamp_duty", d.stamp_duty_sell),
        "transfer_fee": ("transfer_fee", d.transfer_fee),
    }
    out: dict = {}
    for field_name, (key, default) in mapping.items():
        raw = fees.get(key, default)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = default
        out[field_name] = val if val >= 0 else default
    return out


def _current_cash_paid(conn, code: str, pos: dict) -> float:
    """持仓的**累计已付现金**（含历史所有买入费用）。

    `pos` 只有不含费的 `avg_cost`（`calc_position` 的口径），用它反推费用
    会得到 0，于是 `estimate()` 算出的 `total_fees_paid` 永远只有本次那一笔 ——
    多次加仓时历史费用被"忘掉"，分 10 笔的净成本会收敛到 10.005 而不是
    10.0501。所以这里直接回放流水求 Σ(price×shares + 买入费用)。
    """
    if pos.get("net_shares", 0) <= 0:
        return 0.0
    cur = conn.cursor()
    cur.execute("SELECT price, shares FROM sa_trades "
                "WHERE code = %s AND side = 'buy' ORDER BY trade_date, id", (code,))
    buys = cur.fetchall()
    cur.close()
    if not buys:
        return 0.0
    fee = cost_estimate.FeeConf(**_fee_conf_from_config())
    total = 0.0
    for price, shares in buys:
        value = float(price) * int(shares)
        total += value + cost_estimate.buy_fees(value, fee)["total"]
    return total


class CostEstimateIn(BaseModel):
    """单笔加仓试算。持仓（shares/avg_cost）不传就从账本取。"""
    code: str = ""
    price: float = Field(gt=0, description="拟买入价")
    shares: int = Field(gt=0, description="拟买入股数")
    old_shares: int | None = Field(default=None, ge=0,
                                   description="现有持股；不传则按 code 取")
    old_avg_cost: float | None = Field(default=None, ge=0,
                                       description="现有账面成本；不传则取账本")
    current_price: float = Field(default=0.0, ge=0,
                                 description="现价；不传则自动取实时行情")
    is_fund: bool = Field(default=False, description="场内基金（免印花税）")


class CostPlanIn(BaseModel):
    """分批加仓计划：按预算档位算，或按给定笔序列逐步模拟。

    `price` 只在 budgets 模式需要（legs 模式每笔自带价格）。
    第一版把它设成必填，结果只传 legs 的请求直接 422 ——
    「换个调用方式就报参数缺失」是最容易误导人的一种错。
    """
    code: str = ""
    price: float | None = Field(default=None, gt=0,
                                description="budgets 模式必填；legs 模式不需要")
    budgets: list[float] = Field(default_factory=list, description="预算档位（元）")
    legs: list[dict] | None = Field(default=None,
                                   description='分批明细 [{"price":15,"shares":500}]')
    old_shares: int | None = Field(default=None, ge=0)
    old_avg_cost: float | None = Field(default=None, ge=0)
    current_price: float = Field(default=0.0, ge=0)
    is_fund: bool = False


def _resolve_position(code: str, old_shares, old_avg_cost) -> tuple[str, int, float, float]:
    """归一化 code、决定用传入的持仓还是账本的，返回 (code, shares, avg, 现价)。

    现价取不到就返回 0 —— 上层据此不算「回本涨幅」，
    而不是拿成本价当现价给出一个假的 0%。
    """
    normalized = _normalize_code(code) if code else ""
    pos = {"net_shares": 0, "avg_cost": 0.0}
    if normalized:
        for p in _derive_holdings():
            if p.get("code") == normalized:
                pos = p
                break
    shares = int(old_shares if old_shares is not None else pos["net_shares"])
    avg = float(old_avg_cost if old_avg_cost is not None else pos["avg_cost"])
    price = 0.0
    if normalized:
        try:
            q = fetch_quotes([normalized]).get(normalized) or {}
            p = q.get("price")
            price = float(p) if isinstance(p, (int, float)) and p > 0 else 0.0
        except Exception as exc:
            print(f"[cost-estimate] 取现价失败 {normalized}: {exc}", flush=True)
    return normalized, shares, avg, price


@app.post("/api/cost-estimate")
def cost_estimate_api(req: CostEstimateIn):
    """预估「按 price 买 shares 股」之后的摊薄成本。只读，不写库。

    返回里同时给账面成本（与持仓页同口径）与真实回本价（含买入费用）。
    """
    code, shares, avg, cur_price = _resolve_position(
        req.code, req.old_shares, req.old_avg_cost)
    current = req.current_price or cur_price
    market = "HK" if _market_of(code) == "hk" else "A"
    fee = cost_estimate.FeeConf(**_fee_conf_from_config(), is_fund=req.is_fund)
    est = cost_estimate.estimate(shares, avg, req.price, req.shares,
                                  current_price=current, market=market, fee=fee)
    # 账本里该票的历史已付现金（含费用）—— 传进去才不会丢掉历史费用
    cash_paid = 0.0
    if code and shares > 0:
        try:
            with get_conn() as conn:
                cash_paid = _current_cash_paid(conn, code, {"net_shares": shares})
        except Exception as exc:
            print(f"[cost-estimate] 回放流水失败 {code}: {exc}", flush=True)
    if cash_paid > 0:
        est = cost_estimate.estimate(
            shares, avg, req.price, req.shares, current_price=current,
            market=market, fee=fee, old_cash_paid=cash_paid)
    d = est.to_dict()
    d["code"] = code
    d["current_price"] = round(current, 4) if current else None
    d["price_source"] = "provided" if req.current_price else (
        "quote" if current else "unavailable")
    d["lines"] = cost_estimate.render_lines(est)
    d["caveats"] = [
        "avg_cost_gross 不含费用，与持仓页「摊薄成本」同口径；"
        "avg_cost_net 含买入费用，是真正的回本价。",
        "卖出印花税只在卖出时收，已单独列在 exit_cost，不摊进 avg_cost_net。",
        "不含分红送转 —— 要算含分红得按交易流水回放（app.calc_position）。",
    ]
    return d


@app.post("/api/cost-plan")
def cost_plan_api(req: CostPlanIn):
    """分批加仓计划：预算档位 → 每档买多少股、摊薄到多少。

    与单笔预估的差别：**账面成本与笔数无关，真实成本与笔数有关**。
    同样 1000 股，1 笔佣金 5 元，分 10 笔就是 50 元 —— 最低佣金按笔收。
    所以分批计划必须逐步模拟，不能只算加权平均价。
    """
    code, shares, avg, cur_price = _resolve_position(
        req.code, req.old_shares, req.old_avg_cost)
    market = "HK" if _market_of(code) == "hk" else "A"
    fee = cost_estimate.FeeConf(**_fee_conf_from_config(), is_fund=req.is_fund)
    cash_paid = 0.0
    if code and shares > 0:
        try:
            with get_conn() as conn:
                cash_paid = _current_cash_paid(conn, code, {"net_shares": shares})
        except Exception:
            pass

    if req.legs:
        legs = [cost_estimate.Leg(float(l.get("price") or 0),
                                  int(l.get("shares") or 0))
                for l in req.legs]
        legs = [l for l in legs if l.price > 0 and l.shares > 0]
        steps = cost_estimate.simulate(
            legs, start_shares=shares, start_avg_cost=avg,
            start_cash_paid=cash_paid or None, market=market, fee=fee)
        return {"code": code, "mode": "legs",
                "steps": [s.to_dict() for s in steps],
                "final": steps[-1].to_dict() if steps else None}

    rows = cost_estimate.ladder(
        shares, avg, req.price, req.budgets, market=market, fee=fee,
        old_cash_paid=cash_paid or None)
    return {"code": code, "mode": "budgets", "rows": rows,
            "current_price": round(cur_price, 4) if cur_price else None}


# ---------------- 止盈策略（与股票无关的模板，供「记一笔」引用；触发即通知） ----------------
# 内置常见量化退出策略（kind）：
#   pct        固定止盈：现价 >= 成本*(1+target_pct%)。
#   drawdown   回撤止盈：盈利超 target_pct%（激活线）后跟踪峰值，离峰值回撤
#              drawdown_pct% 触发（利润落袋型，先扬后抑场景）。
#   trailing   移动止盈：买入即跟踪峰值，无激活线，回撤 drawdown_pct% 触发。
#   stop_loss  止损：现价 <= 成本*(1-target_pct%)（target_pct 存的是损失%）。
#   ladder     分批止盈：config.steps=[{pct, ratio}...]，涨幅逐档到达逐档通知
#              （通知不终结策略，strategy_ladder_step 记录已到档位）。
#   time_stop  时间止盈：config.hold_days 个交易日后通知复盘卖出。

STRATEGY_KINDS = ("pct", "drawdown", "trailing", "stop_loss", "ladder", "time_stop")

STRATEGY_KIND_LABEL = {
    "pct": "固定止盈", "drawdown": "回撤止盈", "trailing": "移动止盈",
    "stop_loss": "止损", "ladder": "分批止盈", "time_stop": "时间止盈",
}


def _strategy_config_display(row: dict) -> str:
    """把一行策略翻译成人话（列表/通知共用）。"""
    kind, tp = row["kind"], float(row["target_pct"])
    dd = float(row["drawdown_pct"]) if row.get("drawdown_pct") else None
    cfg = row.get("config") or {}
    if kind == "pct":
        return f"+{tp:g}% 止盈"
    if kind == "stop_loss":
        return f"-{tp:g}% 止损"
    if kind == "drawdown":
        return f"盈利>{tp:g}%后回撤{dd:g}%触发" if dd else f"回撤 {tp:g}%"
    if kind == "trailing":
        return f"峰值回撤{dd:g}%触发" if dd else f"回撤 {tp:g}%"
    if kind == "ladder":
        steps = cfg.get("steps") or []
        return " ".join(f"{s['pct']:g}%卖{s['ratio']*100:g}%" for s in steps) or "未配置档位"
    if kind == "time_stop":
        return f"持有 {cfg.get('hold_days', tp):g} 个交易日"
    return "?"


class StrategyIn(BaseModel):
    name: str = Field(default="", max_length=128, description="策略名，空则自动生成")
    kind: str = Field(default="pct")
    target_pct: float = Field(gt=0, description="止盈涨幅%/止损幅度%/回撤激活线")
    drawdown_pct: float | None = Field(default=None, gt=0, lt=100,
                                       description="drawdown/trailing 型：峰值回撤%")
    steps: list | None = Field(default=None, description="ladder 型：[{pct, ratio}] 档位数组")
    hold_days: int | None = Field(default=None, gt=0, description="time_stop 型：持有交易日数")
    note: str = Field(default="", max_length=255)


@app.get("/api/strategies")
def list_strategies():
    """止盈策略模板列表（新→旧），附引用它们的交易数与整仓持仓数。"""
    sql = ("SELECT s.*, COUNT(DISTINCT t.id) FILTER (WHERE t.id IS NOT NULL) AS used_count, "
           "COUNT(DISTINCT t.id) FILTER (WHERE t.strategy_triggered_at IS NOT NULL) AS triggered_count, "
           "COUNT(DISTINCT ps.id) AS pos_count "
           "FROM sa_strategies s "
           "LEFT JOIN sa_trades t ON t.strategy_id = s.id "
           "LEFT JOIN sa_position_strategies ps ON ps.strategy_id = s.id "
           "GROUP BY s.id ORDER BY s.created_at DESC, s.id DESC")
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql)
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["kind_label"] = STRATEGY_KIND_LABEL.get(r["kind"], r["kind"])
        r["target_display"] = _strategy_config_display(r)
    return rows


@app.post("/api/strategies")
def create_strategy(s: StrategyIn):
    kind = (s.kind or "pct").strip().lower()
    if kind not in STRATEGY_KINDS:
        raise HTTPException(400, f"kind 应为 {'/'.join(STRATEGY_KINDS)}")
    cfg: dict = {}
    if kind in ("drawdown", "trailing"):
        if not s.drawdown_pct or s.drawdown_pct <= 0:
            raise HTTPException(400, "该策略需要填回撤% drawdown_pct（如 5）")
    elif kind == "ladder":
        steps = s.steps or []
        if not steps or any(not st.get("pct") or not st.get("ratio") for st in steps):
            raise HTTPException(400, "分批止盈需要至少一档 {pct: 涨幅%, ratio: 卖出比例0~1}")
        if sum(float(st["ratio"]) for st in steps) > 1.0001:
            raise HTTPException(400, "各档卖出比例之和不能超过 100%")
        cfg["steps"] = sorted(
            [{"pct": float(st["pct"]), "ratio": float(st["ratio"])} for st in steps],
            key=lambda x: x["pct"])
    elif kind == "time_stop":
        if not s.hold_days or s.hold_days <= 0:
            raise HTTPException(400, "时间止盈需要填 hold_days（持有交易日数）")
        cfg["hold_days"] = int(s.hold_days)
    name = s.name.strip() or {
        "pct": f"止盈 +{s.target_pct:g}%",
        "stop_loss": f"止损 -{s.target_pct:g}%",
        "drawdown": f"回撤止盈 盈利>{s.target_pct:g}%回撤{s.drawdown_pct:g}%",
        "trailing": f"移动止盈 回撤{s.drawdown_pct:g}%",
        "ladder": f"分批止盈 {len(cfg.get('steps', []))} 档",
        "time_stop": f"时间止盈 {cfg.get('hold_days', '?')} 交易日",
    }.get(kind, "策略")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_strategies (name, kind, target_pct, drawdown_pct, config, note) "
            "VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
            (name, kind, s.target_pct,
             s.drawdown_pct if kind in ("drawdown", "trailing") else None,
             json.dumps(cfg), s.note.strip()))
        sid = cur.fetchone()[0]
    return {"ok": True, "id": sid, "name": name}


@app.delete("/api/strategies/{strategy_id}")
def delete_strategy(strategy_id: int):
    """删除策略模板。若已有交易/持仓引用则拒绝（先解绑），避免历史悬空。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM sa_trades WHERE strategy_id = %s", (strategy_id,))
        used = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM sa_position_strategies WHERE strategy_id = %s",
                    (strategy_id,))
        used_pos = cur.fetchone()[0]
        if used or used_pos:
            raise HTTPException(
                400, f"该策略被 {used} 笔交易、{used_pos} 个持仓引用，不能删除（可先解绑）")
        cur.execute("DELETE FROM sa_strategies WHERE id = %s RETURNING id", (strategy_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, f"策略 #{strategy_id} 不存在")
    return {"ok": True, "removed": strategy_id}


# ---------------- 持仓（整仓级）关联策略 ----------------
# 一笔一笔引用太繁琐：直接给某只股票的当前持仓挂一个策略，按整仓摊薄成本判定，
# 触发状态记在 sa_position_strategies 行上（peak_price/ladder_step/triggered_at）。

class PositionStrategyIn(BaseModel):
    strategy_id: int = Field(description="要关联的策略模板 id")


def _position_strategies_rows() -> list[dict]:
    """全部持仓级策略关联（join 策略模板），NUMERIC/JSONB 已转 python 类型。"""
    sql = ("SELECT ps.id, ps.code, ps.strategy_id, ps.triggered_at, ps.peak_price, "
           "ps.ladder_step, s.name AS strategy_name, s.kind, s.target_pct, "
           "s.drawdown_pct, s.config "
           "FROM sa_position_strategies ps JOIN sa_strategies s ON s.id = ps.strategy_id")
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql)
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["peak_price"] = float(r["peak_price"]) if r.get("peak_price") is not None else None
        r["target_pct"] = float(r["target_pct"])
        r["drawdown_pct"] = float(r["drawdown_pct"]) if r.get("drawdown_pct") else None
        cfg = r.get("config")
        r["config"] = cfg if isinstance(cfg, dict) else (json.loads(cfg or "{}"))
        if r.get("triggered_at"):
            r["triggered_at"] = r["triggered_at"].isoformat(timespec="seconds")
    return rows


@app.get("/api/position-strategies")
def list_position_strategies():
    return _position_strategies_rows()


@app.post("/api/holdings/{code}/strategies")
def add_position_strategy(code: str, body: PositionStrategyIn):
    """给持仓整仓挂策略。要求：当前有持股、策略存在、同股同策略不重复。"""
    normalized = _normalize_code(code)
    held = {p["code"]: p for p in _derive_holdings()}
    pos = held.get(normalized)
    if not pos or pos["net_shares"] <= 0:
        raise HTTPException(400, f"{normalized} 当前无持股，不能挂策略")
    with LOCK, get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, name FROM sa_strategies WHERE id = %s", (body.strategy_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"止盈策略 #{body.strategy_id} 不存在")
        try:
            cur.execute(
                "INSERT INTO sa_position_strategies (code, strategy_id) VALUES (%s,%s)",
                (normalized, body.strategy_id))
        except psycopg2.IntegrityError:
            raise HTTPException(400, f"该持仓已关联策略「{row[1]}」")
    return {"ok": True, "code": normalized, "strategy_id": body.strategy_id,
            "strategy_name": row[1]}


@app.delete("/api/position-strategies/{ps_id}")
def remove_position_strategy(ps_id: int):
    """解绑持仓级策略（含已触发的，触发历史随关联行一起删除——通知已发过，不留悬档）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sa_position_strategies WHERE id = %s RETURNING id", (ps_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, f"持仓策略关联 #{ps_id} 不存在")
    return {"ok": True, "removed": ps_id}


def _eval_strategy(kind: str, target_pct: float, drawdown_pct, cfg: dict,
                   base: float, price: float, peak, gain_pct: float,
                   held_days) -> tuple[bool, str, float]:
    """按策略类型判定一次。返回 (hit终结, note_extra, 新峰值)。

    hit=True 表示本轮触发且策略终结（记 triggered_at）；ladder 到档不终结，
    由调用方处理档位推进。peak 未被该类型使用时原样返回。
    """
    if kind == "pct":
        return price >= base * (1 + target_pct / 100), "", peak
    if kind == "stop_loss":
        return price <= base * (1 - target_pct / 100), "", peak
    if kind == "time_stop":
        need = cfg.get("hold_days") or 10**9
        if held_days is not None and held_days >= need:
            return True, f"已持有 {held_days} 个交易日", peak
        return False, "", peak
    if kind in ("drawdown", "trailing"):
        armed = peak is not None or (kind == "trailing" or gain_pct >= target_pct)
        if not armed:
            return False, "", peak
        new_peak = max(price, peak or price)
        dd = (new_peak - price) / new_peak * 100 if new_peak > 0 else 0
        if peak is not None and dd > drawdown_pct:
            return True, f"较峰值 {new_peak:g} 回撤超 {drawdown_pct:g}%", new_peak
        return False, "", new_peak
    return False, "", peak


def _trading_days_between(start: str, end: datetime) -> int:
    """start(YYYY-MM-DD) 到 now 之间经过了多少个交易日（粗算：跳过周末）。"""
    try:
        d0 = datetime.strptime(str(start)[:10], "%Y-%m-%d").date()
    except ValueError:
        return 0
    days, d = 0, d0
    while d < end.date():
        d = d.fromordinal(d.toordinal() + 1)
        if holiday_calendar.is_trading(d):
            days += 1
    return days


def check_strategies_once() -> list[dict]:
    """扫一遍引用了策略且未触发的买入笔，按策略类型分派判定。

    返回本轮触发（或到档）的交易列表。通知在函数尾部统一发送。
    ladder 分批止盈特殊：到档不终结策略，只更新 strategy_ladder_step 并通知该档。
    """
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT t.id AS trade_id, t.code, t.trade_date, t.strategy_id, t.shares, t.price, "
            "t.strategy_peak_price, t.strategy_ladder_step, "
            "s.kind, s.target_pct, s.drawdown_pct, s.config, s.name AS strategy_name "
            "FROM sa_trades t JOIN sa_strategies s ON s.id = t.strategy_id "
            "WHERE t.strategy_triggered_at IS NULL AND t.side = 'buy'")
        pending = [dict(r) for r in cur.fetchall()]
    if not pending:
        return []
    for p in pending:  # NUMERIC/JSONB -> python 类型
        p["strategy_peak_price"] = (float(p["strategy_peak_price"])
                                    if p.get("strategy_peak_price") else None)
        p["target_pct"] = float(p["target_pct"])
        p["drawdown_pct"] = float(p["drawdown_pct"]) if p.get("drawdown_pct") else None
        cfg = p.get("config")
        p["config"] = cfg if isinstance(cfg, dict) else (json.loads(cfg or "{}"))
        p["trade_date_iso"] = p["trade_date"].isoformat() if hasattr(p["trade_date"], "isoformat") \
            else str(p["trade_date"])
    quotes = fetch_quotes(sorted({p["code"] for p in pending}))
    triggered: list[dict] = []
    for p in pending:
        q = quotes.get(p["code"], {})
        price = q.get("price")
        if not isinstance(price, (int, float)) or price <= 0:
            continue
        base = None
        ts = [t for t in _query_trades(p["code"]) if t["id"] == p["trade_id"]]
        if ts and ts[0].get("lot_cost"):
            base = ts[0]["lot_cost"]
        if base is None:
            for h in _derive_holdings():
                if h["code"] == p["code"] and h["net_shares"] > 0 and h["avg_cost"]:
                    base = h["avg_cost"]
                    break
        if not base:
            continue
        gain_pct = (price / base - 1) * 100
        peak = p.get("strategy_peak_price")
        hit, note_extra = False, ""
        kind = p["kind"]

        if kind == "pct":
            hit = price >= base * (1 + p["target_pct"] / 100)
        elif kind == "stop_loss":
            hit = price <= base * (1 - p["target_pct"] / 100)
        elif kind == "time_stop":
            held = _trading_days_between(p["trade_date_iso"], datetime.now())
            if held >= (p["config"].get("hold_days") or 10**9):
                hit, note_extra = True, f"已持有 {held} 个交易日"
        elif kind in ("drawdown", "trailing"):
            # drawdown 有激活线（target_pct=盈利%），trailing 无（买入即跟踪）
            armed = peak is not None or (kind == "trailing"
                                         or gain_pct >= p["target_pct"])
            if armed:
                new_peak = max(price, peak or price)
                dd = (new_peak - price) / new_peak * 100 if new_peak > 0 else 0
                if peak is not None and dd > p["drawdown_pct"]:
                    hit = True
                else:
                    # 未触发也要把峰值推进持久化（跨轮次跟踪最高利润）
                    with get_conn() as conn, conn.cursor() as cur:
                        cur.execute(
                            "UPDATE sa_trades SET strategy_peak_price = %s "
                            "WHERE id = %s AND strategy_triggered_at IS NULL "
                            "AND (strategy_peak_price IS NULL OR strategy_peak_price < %s)",
                            (new_peak, p["trade_id"], new_peak))
                    peak = new_peak
        elif kind == "ladder":
            steps = p["config"].get("steps") or []
            done = p.get("strategy_ladder_step") or 0
            for i, st in enumerate(steps[done:], start=done):
                if price >= base * (1 + float(st["pct"]) / 100):
                    with get_conn() as conn, conn.cursor() as cur:
                        cur.execute(
                            "UPDATE sa_trades SET strategy_ladder_step = %s "
                            "WHERE id = %s AND strategy_triggered_at IS NULL", (i + 1, p["trade_id"]))
                    if cur.rowcount:
                        note_extra = (f"到第 {i + 1} 档（涨幅 {float(st['pct']):g}%），"
                                      f"建议卖出 {float(st['ratio']) * 100:g}% 仓位")
                        p["ladder_hit"] = {"step": i + 1, "ratio": float(st["ratio"])}
                        p["note_extra"] = note_extra
                        triggered.append({**p, "triggered_price": price, "cost": base,
                                          "peak_price": peak})
                    if i + 1 >= len(steps):  # 最后一档：终结策略
                        with get_conn() as conn, conn.cursor() as cur:
                            cur.execute(
                                "UPDATE sa_trades SET strategy_triggered_at = now() "
                                "WHERE id = %s AND strategy_triggered_at IS NULL", (p["trade_id"],))
                        hit = True
                    break
            continue  # ladder 已自行 append，不走统一的 hit 分支
        if hit:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE sa_trades SET strategy_triggered_at = now() "
                    "WHERE id = %s AND strategy_triggered_at IS NULL", (p["trade_id"],))
            if cur.rowcount:
                p["triggered_price"] = price
                p["cost"] = base
                p["peak_price"] = peak
                triggered.append({**p, "note_extra": note_extra})
    if triggered:
        names = _stock_names(sorted({t["code"] for t in triggered}))
        lines = []
        for t in triggered:
            nm = names.get(t["code"], t["code"])
            cost = t["cost"]
            extra = t.get("note_extra") or ""
            if t["kind"] == "stop_loss":
                lines.append(f"• {nm}（{t['code']}）现价 {t['triggered_price']:g} "
                             f"跌破止损线（成本 {cost:g} 的 -{float(t['target_pct']):g}%），"
                             f"交易 #{t['trade_id']}（{t['shares']}股）{extra}")
            elif t["kind"] in ("drawdown", "trailing"):
                lines.append(f"• {nm}（{t['code']}）现价 {t['triggered_price']:g}，"
                             f"较峰值 {t['peak_price']:g} 回撤超 {float(t['drawdown_pct']):g}%"
                             f"（买入成本 {cost:g}），交易 #{t['trade_id']}（{t['shares']}股）{extra}")
            elif t["kind"] == "ladder":
                lh = t.get("ladder_hit") or {}
                lines.append(f"• {nm}（{t['code']}）现价 {t['triggered_price']:g}，"
                             f"{extra}（成本 {cost:g}），交易 #{t['trade_id']}（{t['shares']}股）")
            elif t["kind"] == "time_stop":
                lines.append(f"• {nm}（{t['code']}）{extra}（成本 {cost:g}，现价 {t['triggered_price']:g}），"
                             f"交易 #{t['trade_id']}（{t['shares']}股），请复盘是否离场")
            else:  # pct
                lines.append(f"• {nm}（{t['code']}）现价 {t['triggered_price']:g} ≥ "
                             f"买入成本 {cost:g} × (1+{float(t['target_pct']):g}%)，"
                             f"交易 #{t['trade_id']}（{t['shares']}股 @ {float(t['price']):g}）{extra}")
        try:
            notifier.notify(
                "🎯 止盈/止损触发提醒",
                f"以下买入笔触发策略条件，请处理：\n\n" + "\n".join(lines) + "\n\n"
                f"（来自 stock-advisor 策略监控，触发时间 "
                f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）",
                event="take_profit")
        except Exception as exc:
            print(f"[strategy] 触发通知失败: {exc}", flush=True)
    return triggered


def check_position_strategies_once() -> list[dict]:
    """扫一遍持仓级（整仓）策略关联，判定逻辑与逐笔一致，基准=整仓摊薄成本。

    触发状态（peak_price/ladder_step/triggered_at）记在 sa_position_strategies 行上。
    已清仓的股票跳过判定（关联保留，回补后自动继续跟踪；列表里会标记）。
    """
    pending = [r for r in _position_strategies_rows() if r["triggered_at"] is None]
    if not pending:
        return []
    positions = {p["code"]: p for p in _derive_holdings() if p["net_shares"] > 0}
    quotes = fetch_quotes(sorted({r["code"] for r in pending}))
    triggered: list[dict] = []
    for r in pending:
        pos = positions.get(r["code"])
        price = quotes.get(r["code"], {}).get("price")
        if not pos or not isinstance(price, (int, float)) or price <= 0:
            continue
        base = pos["avg_cost"]
        if not base:
            continue
        gain_pct = (price / base - 1) * 100
        held_days = _trading_days_between(str(pos["first_date"]), datetime.now()) \
            if pos.get("first_date") else None
        kind, peak = r["kind"], r["peak_price"]

        if kind == "ladder":
            steps = r["config"].get("steps") or []
            done = r.get("ladder_step") or 0
            for i, st in enumerate(steps[done:], start=done):
                if price >= base * (1 + float(st["pct"]) / 100):
                    with get_conn() as conn, conn.cursor() as cur:
                        cur.execute(
                            "UPDATE sa_position_strategies SET ladder_step = %s "
                            "WHERE id = %s AND triggered_at IS NULL", (i + 1, r["id"]))
                    if cur.rowcount:
                        triggered.append({**r, "triggered_price": price, "cost": base,
                                          "shares": pos["net_shares"], "peak_price": peak,
                                          "ladder_hit": {"step": i + 1},
                                          "note_extra": (f"到第 {i + 1} 档（涨幅 "
                                                         f"{float(st['pct']):g}%），建议卖出 "
                                                         f"{float(st['ratio']) * 100:g}% 仓位")})
                    if i + 1 >= len(steps):  # 最后一档：终结
                        with get_conn() as conn, conn.cursor() as cur:
                            cur.execute("UPDATE sa_position_strategies SET triggered_at = now() "
                                        "WHERE id = %s AND triggered_at IS NULL", (r["id"],))
                    break
            continue
        hit, note_extra, new_peak = _eval_strategy(
            kind, r["target_pct"], r["drawdown_pct"], r["config"],
            base, price, peak, gain_pct, held_days)
        if new_peak != peak and new_peak is not None:  # 峰值推进持久化
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE sa_position_strategies SET peak_price = %s "
                    "WHERE id = %s AND triggered_at IS NULL "
                    "AND (peak_price IS NULL OR peak_price < %s)",
                    (new_peak, r["id"], new_peak))
            peak = new_peak
        if hit:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("UPDATE sa_position_strategies SET triggered_at = now() "
                            "WHERE id = %s AND triggered_at IS NULL", (r["id"],))
            if cur.rowcount:
                triggered.append({**r, "triggered_price": price, "cost": base,
                                  "shares": pos["net_shares"], "peak_price": peak,
                                  "note_extra": note_extra})
    if triggered:
        lines = []
        for t in triggered:
            tag = f"{t['strategy_name']}（{t['code']}，整仓 {t['shares']}股）"
            lines.append(f"• {tag} 现价 {t['triggered_price']:g}，"
                         f"成本 {t['cost']:g}，{t.get('note_extra') or '触发条件达成，请处理'}")
        try:
            notifier.notify(
                "🎯 持仓策略触发提醒",
                "以下持仓的整仓策略触发条件，请处理：\n\n" + "\n".join(lines) + "\n\n"
                f"（来自 stock-advisor 策略监控，触发时间 "
                f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）",
                event="position_strategy")
        except Exception as exc:
            print(f"[strategy] 持仓策略通知失败: {exc}", flush=True)
    return triggered


def _strategy_loop():
    """止盈监控守护线程：交易时段（9:15-15:05 工作日）每 60s 扫一次，其余时段 5 分钟一扫。"""
    while True:
        try:
            now = datetime.now()
            # 三态闸门（2026-10-04 改）：日历源不可用（None）时**不扫**。
            # 原来用 is_trading() 把 None 折叠成周一~周五，日历源间歇性失败时
            # 会在真实假日用 stale 价标记 strategy_triggered_at（真实资金信号）。
            # 未知=不安全：跳过本轮，日历恢复后下一轮（60s/5min 内）自然补上。
            is_weekday = holiday_calendar.is_trading_day(now.date()) is True
            in_session = is_weekday and (
                now.hour > 9 or (now.hour == 9 and now.minute >= 15)
            ) and (now.hour < 15 or (now.hour == 15 and now.minute <= 5))
            if in_session:
                check_strategies_once()
                check_position_strategies_once()
                time.sleep(60)
            elif is_weekday:
                check_position_strategies_once()  # 非交易时段也扫（time_stop/补触发）
                time.sleep(300)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[strategy] loop error: {exc}", flush=True)
            time.sleep(300)


@app.post("/api/strategies/check")
def strategies_check():
    """手动触发一次止盈检查（逐笔 + 整仓；也供 Claude 定时任务调用）。"""
    return {"ok": True,
            "triggered": check_strategies_once() + check_position_strategies_once()}


# ---------------- 提款计划（某日期前提出多少钱，系统给达成路径） ----------------
# 思路：**双进度**——
#   已变现  从 sa_trades 推导（卖出净额），卖出就动，不用另外记
#   已转出  sa_withdrawals 手动记（钱真的出了券商账户才算）
# 两个进度都对着同一个目标：需要变现多少、还需要转出多少分别是多少。
# 为什么要两个而不是一个：卖出 ≠ 提现。卖掉了钱还在券商账户里，只有转出才算
# 真的达成。之前只有一个「已提款」进度，卖出完全不体现（买卖流水只被回放成
# 净持仓余额），于是买入反而能让计划看起来更接近达成——那是加本金，不是贡献。
# 达成路径仍拿「还需变现」对比持仓市值：
#   市值够        -> 直接按建议卖出凑钱（按浮盈排序，优先兑现赚得多的）
#   市值不够      -> 算缺口、所需总收益率、剩余交易日、复合日收益率，分级判定难度
#      （轻松/正常/积极/风险极高/不可能），提醒「要么降目标、要么延日期、要么补本金」
# 每日收盘后检查一次：达标/临近截止(10/5/1交易日)/逾期/已变现未转出 推微信，
# 里程碑键记在 notified JSONB 里防重复轰炸。

class PlanIn(BaseModel):
    target_date: str = Field(description="截止日期 YYYY-MM-DD")
    target_amount: float = Field(gt=0, description="目标提款金额（元）")
    note: str = Field(default="", max_length=255)


class WithdrawalIn(BaseModel):
    amount: float = Field(gt=0, description="本次提款金额（元）")
    wd_date: str = Field(default="", description="提款日期 YYYY-MM-DD，空=今天")
    note: str = Field(default="", max_length=255)


def _trading_days_until(end_date: str) -> int:
    """今天到 end_date(YYYY-MM-DD) 之间还剩多少个交易日（粗算跳过周末，含当日不算）。"""
    try:
        d1 = datetime.strptime(str(end_date)[:10], "%Y-%m-%d").date()
    except ValueError:
        return 0
    today = datetime.now().date()
    days, d = 0, today
    while d < d1:
        d = d.fromordinal(d.toordinal() + 1)
        if holiday_calendar.is_trading(d):
            days += 1
    return days


def _sell_suggestion(held: list[dict], need: float) -> list[dict]:
    """按浮盈收益率降序给出「卖哪些、卖多少」凑钱建议，直到凑满 need（人民币口径）。

    need 与累计都用 *_cny；港股回笼资金同时给出原币（HKD）金额。
    """
    ranked = sorted(held, key=lambda h: (h.get("pnl_pct") is None,
                                         -(h.get("pnl_pct") or 0)))
    out, acc = [], 0.0
    for h in ranked:
        if acc >= need:
            break
        mv_cny = h.get("market_value_cny", h["market_value"])
        take = min(mv_cny, need - acc)
        rate = h.get("fx_rate") or 1.0
        out.append({"code": h["code"], "name": h["name"],
                    "pnl_pct": h.get("pnl_pct"), "price": h.get("price"),
                    "currency": "HKD" if rate != 1.0 else "CNY",
                    "sell_value": round(take, 2),                    # 折人民币
                    "sell_value_hkd": round(take / rate, 2) if rate != 1.0 else None,
                    "sell_shares": int(take / rate / h["price"]) if h.get("price") else None,
                    "held_value": mv_cny})
        acc += take
    return out


def _net_cash_curve() -> tuple[list[tuple[str, float]], float]:
    """净变现现金曲线：([(交易日, 当日净额), ...] 按日升序, 当日正现金合计)。

    一笔交易的净额 = 卖出 shares*price 为正、买入为负。
    为什么用净额而不是累计卖出额：卖出→买回→再卖出时累计卖出额会把同一笔钱算两遍。
    提款计划关心「从市场里真正取出来多少现金」，所以买入要扣掉。
    数据全部来自 sa_trades（记一笔流水），**不新建表**——存派生值就得跟着补录/删账
    同步，迟早对不上；直接算没有同步问题。
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT trade_date::date::text, "
            "COALESCE(SUM(CASE WHEN side = 'sell' THEN shares * price "
            "                  ELSE -(shares * price) END), 0) "
            "FROM sa_trades GROUP BY trade_date::date ORDER BY trade_date::date")
        rows = cur.fetchall()
    curve = [(d, float(a)) for d, a in rows]
    return curve, sum(a for _, a in curve if a > 0)


def _realized_allocations(plans: list[dict]) -> dict[int, float]:
    """把净变现按计划**独占**分配：同一笔钱只能落在一个计划上，且买入会冲减它。

    这是账户现金的**滚动余额**模型，不是「每天净额各算各的」——后者会漏掉
    「卖完又买回」：09-23 卖出 44,520 认领进计划，09-24 买入 39,396，如果按独立
    正负日累加，显示仍是 44,520，可那 39,396 已经把钱放回市场了，真实可提现只有
    5,124。买入在这里必须**冲减已认领的额度**，否则进度虚高（2026-09-29 实测踩过）。

    两条规则同时成立：
      1. **独占**  每一笔到账现金最多被一个计划认领（按计划创建顺序先到先得）
      2. **可冲减** 买入先花未认领的现金，不够的部分从**最近认领**的那笔回收
                    （刚卖出的钱最可能就是被这次买入吃掉的那部分）

    计划还只能认领**自己创建日当天及以后**到账的现金：创建前已有的钱不算它的功劳。

    于是不变量 Σ分配 ≤ Σ正现金 恒成立，且「卖出又买回 = 没变现」能被正确反映。
    """
    curve, _ = _net_cash_curve()
    alloc = {p["id"]: 0.0 for p in plans}
    order = sorted(plans, key=lambda x: (x.get("created_date") or "", x["id"]))
    unclaimed: list[list] = []   # [到账日, 剩余可用金额]，按到达顺序
    claims: list[list] = []      # [plan_id, 金额]，按认领顺序（尾部=最新）
    for d, delta in curve:
        if delta > 0:
            unclaimed.append([d, delta])
            for p in order:
                start = p.get("created_date") or "1970-01-01"
                if start > d:
                    continue                       # 计划还没诞生，这天的钱不算它的
                need = float(p["target_amount"]) - alloc[p["id"]]
                if need <= 1e-9:
                    continue
                for lot in unclaimed:             # 同一笔钱先到先得
                    if lot[1] <= 1e-9 or lot[0] < start:
                        continue
                    take = min(lot[1], need)
                    lot[1] -= take
                    need -= take
                    alloc[p["id"]] += take
                    claims.append([p["id"], take])
                    if need <= 1e-9:
                        break
        elif delta < 0:
            spend = -delta
            for lot in reversed(unclaimed):       # 先花还没算进任何计划的钱
                if spend <= 1e-9:
                    break
                take = min(lot[1], spend)
                lot[1] -= take
                spend -= take
            while spend > 1e-9 and claims:        # 不够就从最近认领的那笔回收
                cid, amt = claims[-1]
                take = min(amt, spend)
                claims[-1][1] = amt - take
                alloc[cid] -= take
                spend -= take
                if claims[-1][1] <= 1e-9:
                    claims.pop()
            # 还差的部分（超出所有已认领+未认领的现金）视为动用初始本金，
            # 不追扣任何计划——本金不是卖出来的，不该算谁的成绩
    return {pid: round(max(0.0, v), 2) for pid, v in alloc.items()}


def _plan_view(plan: dict, held_mv: float, held: list[dict], realized: float) -> dict:
    """把一个计划行 + 当前持仓汇总成「达成路径」视图（列表/详情共用）。

    realized 必须由调用方从 _realized_allocations 传入——**不要**在这里自己按
    created_date 再算一遍：那正是会让每个计划都独占同一笔卖出的写法。
    """
    target = float(plan["target_amount"])
    withdrawn = plan["withdrawn"]
    realized_pct = round(realized / target * 100, 1) if target else 0.0
    withdrawn_pct = round(withdrawn / target * 100, 1) if target else 0.0
    need_realize = round(target - realized, 2)      # 还要卖多少才够
    need_now = round(target - withdrawn, 2)          # 还要转出多少
    gap = round(need_realize - held_mv, 2)           # >0 = 市值不够
    tdays = _trading_days_until(plan["target_date"])
    deadline_passed = plan["target_date"] < datetime.now().strftime("%Y-%m-%d")
    view = {**{k: plan[k] for k in ("id", "target_date", "target_amount", "note", "status")},
            "withdrawn": withdrawn, "need_now": need_now,
            "realized": realized, "need_realize": need_realize,
            "realized_pct": realized_pct, "withdrawn_pct": withdrawn_pct,
            # 卖掉了但还没转出、此刻躺在账户里能直接提走的钱
            "available_to_withdraw": round(max(0.0, min(realized, need_now)), 2),
            "holdings_mv": round(held_mv, 2), "gap": gap,
            "trading_days_left": tdays, "deadline_passed": deadline_passed,
            "required_total_pct": None, "required_daily_pct": None,
            "difficulty": None, "sell_plan": []}
    if withdrawn >= target:
        view["difficulty"] = "✅ 已完成"
        return view
    if need_realize <= 0:
        # 卖够了但没转出——最容易忘的一件事，单独点出来
        view["difficulty"] = "💵 已变现，尚未转出"
        return view
    if held_mv <= 0:
        view["difficulty"] = "🚫 无持仓可变现"
        return view
    need_ratio = need_realize / held_mv
    view["required_total_pct"] = round((need_ratio - 1) * 100, 2)
    if need_ratio <= 1:  # 市值够：直接卖就行
        view["difficulty"] = "💰 现在就能提"
        view["required_daily_pct"] = 0.0
        view["sell_plan"] = _sell_suggestion(held, need_realize)
        return view
    # 市值不够：需要组合整体涨 need_ratio-1。按剩余交易日折算复合日收益率
    if tdays <= 0:
        view["difficulty"] = "⛔ 已逾期，市值仍不足"
        return view
    r = need_ratio ** (1 / tdays) - 1
    view["required_daily_pct"] = round(r * 100, 4)
    tot = view["required_total_pct"]
    if tot <= 10:
        view["difficulty"] = "🟢 轻松（涨幅要求 ≤10%）"
    elif tot <= 30:
        view["difficulty"] = "🟡 正常（需涨 ≤30%，一两个月牛熊转换级别）"
    elif tot <= 100:
        view["difficulty"] = "🟠 积极（需翻倍以内，要踩对主线）"
    elif tdays < 60:
        view["difficulty"] = "🔴 风险极高（短期翻倍以上不现实，建议降目标/延日期/补本金）"
    else:
        view["difficulty"] = "🟠 积极（时间换空间，需持续复利）"
    return view


def _query_plans(withdrawn_map: dict | None = None) -> list[dict]:
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM sa_withdrawal_plans ORDER BY status, target_date, id")
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        r["target_date"] = r["target_date"].isoformat()
        r["target_amount"] = float(r["target_amount"])
        r["withdrawn"] = (withdrawn_map or {}).get(r["id"], 0.0)
        # 净变现的起算点：计划创建那天。缺失（老数据 created_at 为 null）时退化为
        # 全量流水起点，宁可多算也别让进度显示 0
        r["created_date"] = (r["created_at"].isoformat()[:10] if r.get("created_at")
                             else "1970-01-01")
        cfg = r.get("notified")
        r["notified"] = cfg if isinstance(cfg, dict) else (json.loads(cfg or "{}"))
    return rows


def _withdrawn_totals() -> dict[int, float]:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT plan_id, COALESCE(SUM(amount),0) FROM sa_withdrawals "
                    "GROUP BY plan_id")
        return {pid: float(v) for pid, v in cur.fetchall()}


def _active_held():
    """当前持仓（有股且有有效市值）：返回 held 列表与总市值（统一人民币口径）。"""
    held = [p for p in _holdings_with_pnl(_derive_holdings())
            if p["net_shares"] > 0 and p.get("market_value_cny", p["market_value"]) > 0]
    return held, sum(p.get("market_value_cny", p["market_value"]) for p in held)


@app.get("/api/plans")
def list_plans():
    held, mv = _active_held()
    plans = _query_plans(_withdrawn_totals())
    rm = _realized_allocations(plans)
    return [_plan_view(p, mv, held, rm.get(p["id"], 0.0)) for p in plans]


@app.post("/api/plans")
def create_plan(plan: PlanIn):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", plan.target_date.strip()):
        raise HTTPException(400, "截止日期格式应为 YYYY-MM-DD")
    if plan.target_date < datetime.now().strftime("%Y-%m-%d"):
        raise HTTPException(400, "截止日期不能是过去的日期")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_withdrawal_plans (target_date, target_amount, note) "
            "VALUES (%s,%s,%s) RETURNING id",
            (plan.target_date, plan.target_amount, plan.note.strip()))
        pid = cur.fetchone()[0]
    return {"ok": True, "id": pid}


@app.delete("/api/plans/{plan_id}")
def delete_plan(plan_id: int):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sa_withdrawal_plans WHERE id = %s RETURNING id", (plan_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, f"计划 #{plan_id} 不存在")  # 提款流水随外键级联删
    return {"ok": True, "removed": plan_id}


@app.post("/api/plans/{plan_id}/withdrawals")
def add_withdrawal(plan_id: int, w: WithdrawalIn):
    """记一笔已提款。提满目标金额自动把计划置为 done。"""
    wd_date = w.wd_date.strip() or datetime.now().strftime("%Y-%m-%d")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", wd_date):
        raise HTTPException(400, "提款日期格式应为 YYYY-MM-DD")
    with LOCK, get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, target_amount FROM sa_withdrawal_plans WHERE id = %s",
                    (plan_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"计划 #{plan_id} 不存在")
        cur.execute("INSERT INTO sa_withdrawals (plan_id, wd_date, amount, note) "
                    "VALUES (%s,%s,%s,%s) RETURNING id",
                    (plan_id, wd_date, w.amount, w.note.strip()))
        wid = cur.fetchone()[0]
        cur.execute("SELECT COALESCE(SUM(amount),0) FROM sa_withdrawals WHERE plan_id = %s",
                    (plan_id,))
        total = float(cur.fetchone()[0])
        if total >= float(row[1]):
            cur.execute("UPDATE sa_withdrawal_plans SET status = 'done' WHERE id = %s",
                        (plan_id,))
    return {"ok": True, "id": wid, "withdrawn_total": total,
            "completed": total >= float(row[1])}


@app.get("/api/plans/{plan_id}/detail")
def plan_detail(plan_id: int):
    """计划详情：达成路径 + 卖出凑钱建议 + 提款流水。"""
    totals = _withdrawn_totals()
    plans = [p for p in _query_plans(totals) if p["id"] == plan_id]
    if not plans:
        raise HTTPException(404, f"计划 #{plan_id} 不存在")
    held, mv = _active_held()
    rm = _realized_allocations(plans)
    view = _plan_view(plans[0], mv, held, rm.get(plans[0]["id"], 0.0))
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT id, wd_date, amount, note FROM sa_withdrawals "
                    "WHERE plan_id = %s ORDER BY wd_date DESC, id DESC", (plan_id,))
        view["withdrawals"] = [
            {**{k: r[k] for k in ("id", "note")},
             "wd_date": r["wd_date"].isoformat(), "amount": float(r["amount"])}
            for r in cur.fetchall()]
    return view


def check_withdrawal_once(notify: bool = True, auto_ai: bool = False) -> list[dict]:
    """每日盘后跑一次：给每个 active 计划算达标状态，推里程碑提醒。

    里程碑键：done（已转出达标）/ cash_ready（**已变现但还没转出**）/ ready（现在就能提）
    / d10 d5 d1（剩余交易日首次 ≤N）/ deadline（逾期）。
    同键只推一次（记在 notified JSONB）；「现在就能提」回落后再次达标会重新推
    （键带日期后缀）。auto_ai=True 时（后台盘后循环）对触发了里程碑的计划
    自动补一条 LLM 提款建议（llm.auto_advice 开启 + 当日未生成过才跑）。
    """
    alerts: list[dict] = []
    totals = _withdrawn_totals()
    held, mv = _active_held()
    today = datetime.now().strftime("%Y-%m-%d")
    plans = _query_plans(totals)
    # 分配必须对**全部**计划一起做（含 done 的），否则删掉一个已完成计划会让
    # 后面计划的独占份额凭空变大——钱不会因为计划被删就多出来
    rm = _realized_allocations(plans)
    for p in plans:
        if p["status"] != "active":
            continue
        v = _plan_view(p, mv, held, rm.get(p["id"], 0.0))
        milestones = []
        if v["need_now"] <= 0:
            milestones.append(("done", "已提满目标金额，计划完成"))
        elif v["need_realize"] <= 0:
            # 卖够了但没转出：钱在账户里躺着一分没动目标，这种最容易被忘掉
            milestones.append((
                f"cash_ready:{today}",
                f"已变现 {v['realized']:,.0f} 元够目标，但只转出了 {v['withdrawn']:,.0f} 元，"
                f"还差 {v['need_now']:,.0f} 元（钱还躺在账户里）"))
        elif v["gap"] <= 0:
            milestones.append((f"ready:{today}",
                               f"市值已够（{v['holdings_mv']:,.0f} ≥ {v['need_realize']:,.0f}），可着手卖出提款"))
        tleft = v["trading_days_left"]
        if not v["deadline_passed"] and v["gap"] > 0:
            for n in (10, 5, 1):
                if tleft <= n:
                    milestones.append((f"d{n}", f"距截止仅剩 {tleft} 个交易日且市值不足"))
                    break
        if v["deadline_passed"]:
            milestones.append(("deadline", "已过截止日仍未提满"))
        for key, msg in milestones:
            if p["notified"].get(key):
                continue
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE sa_withdrawal_plans SET notified = notified || %s::jsonb "
                    "WHERE id = %s",
                    (json.dumps({key: today}), p["id"]))
            alerts.append({"plan_id": p["id"], "milestone": key, "message": msg, **v})
            if notify:
                try:
                    notifier.notify(
                        "🏧 提款计划提醒",
                        f"计划 #{p['id']}（{p['target_date']} 前提取 "
                        f"{p['target_amount']:,.0f} 元）\n\n• {msg}\n"
                        f"• 还需 {v['need_now']:,.0f} 元，当前持仓市值 {v['holdings_mv']:,.0f} 元\n"
                        f"• 状态：{v['difficulty'] or '—'}"
                        + (f"\n• 已变现 {v['realized']:,.0f} / 已转出 {v['withdrawn']:,.0f}"
                           f"（还差 {v['need_now']:,.0f}）"
                           if v.get("realized") is not None else "")
                        + (f"\n• 需涨 {v['required_total_pct']:g}%（剩 {tleft} 个交易日）"
                           if v.get("required_total_pct") and v["gap"] > 0 else ""),
                        event="withdrawal")
                except Exception as exc:
                    print(f"[withdrawal] 通知失败: {exc}", flush=True)
    if auto_ai and alerts:
        _auto_plan_advice(alerts)
    return alerts


def _auto_plan_advice(alerts: list[dict]) -> None:
    """盘后里程碑触发后自动补 LLM 建议（llm.auto_advice 开关 + 当日去重）。

    去重用计划行的 notified JSONB（ai:{plan_id}:{date} 键），不另建状态文件。
    每个计划独立 try/except：一个失败（无 key / API 超时）不影响其余与主流程。
    """
    try:
        conf = llm_advisor.load_llm_conf()
    except Exception:
        return
    if not (conf.get("enabled") and conf.get("auto_advice")):
        return
    today = datetime.now().strftime("%Y-%m-%d")
    done: set[int] = set()
    for a in alerts:
        pid = a["plan_id"]
        if pid in done:
            continue
        done.add(pid)
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT notified -> %s FROM sa_withdrawal_plans WHERE id = %s",
                            (f"ai:{today}", pid))
                row = cur.fetchone()
            if not row or row[0] is None:
                generate_plan_advice(pid, auto=True)
                with get_conn() as conn, conn.cursor() as cur:
                    cur.execute("UPDATE sa_withdrawal_plans "
                                "SET notified = notified || %s::jsonb WHERE id = %s",
                                (json.dumps({f"ai:{today}": datetime.now().isoformat(
                                    timespec="seconds")}), pid))
                print(f"[withdrawal] AI 建议已生成（计划 #{pid}）", flush=True)
        except Exception as exc:
            print(f"[withdrawal] AI 建议生成失败（计划 #{pid}）: {exc}", flush=True)


def _withdrawal_loop():
    """提款计划守护线程：交易日 check_time（默认 15:10，可网页改）之后每半小时查一次
    达标/临期状态（当日只推一次）。"""
    while True:
        try:
            now = datetime.now()
            ch, cm = _sched_time("withdrawal", "check_time")
            if (_conf_enabled("withdrawal", True)
                    and holiday_calendar.is_trading(now.date())
                    and (now.hour, now.minute) >= (ch, cm)):
                check_withdrawal_once(auto_ai=True)
            time.sleep(1800)
        except Exception as exc:
            print(f"[withdrawal] loop error: {exc}", flush=True)
            time.sleep(300)


@app.post("/api/plans/check")
def plans_check():
    """手动跑一次提款计划检查（也供 Claude 定时任务调用）。"""
    return {"ok": True, "alerts": check_withdrawal_once()}


# ---------------- LLM 提款建议（llm_advisor.py：Claude API，配置在 config.yaml llm 段） ----------------

import llm_advisor


class LLMConfIn(BaseModel):
    enabled: bool | None = None
    api_key: str | None = None      # 留空/不传 = 不修改已存的 key
    base_url: str | None = None
    model: str | None = None
    auto_advice: bool | None = None
    timeout: int | None = None      # 客户端超时（秒）
    tiers: dict | None = None       # {fast, standard, deep}；空串 = 沿用 model
    # 兜底端点（第二端点）：主端点失败时自动切过去重试一次。空串 = 不修改。
    fallback_base_url: str | None = None
    fallback_model: str | None = None
    fallback_api_key: str | None = None


def _plan_market_note() -> str:
    """给模型的市况一句话：大盘量能 + 指数涨跌 + 涨停家数（失败静默降级）。"""
    parts = []
    try:
        mv = market_volume_status()
        if mv.get("overall_ratio") is not None:
            parts.append(f"大盘量能{mv['overall_label']}（均量比 {mv['overall_ratio']}x）")
    except Exception:
        pass
    try:
        ov = sector_mod.build_overview(with_details=False)
        idx = [f"{i['name']} {i['pct']:+.2f}%" for i in (ov.get("indexes") or [])
               if isinstance(i.get("pct"), (int, float))]
        if idx:
            parts.append("、".join(idx[:4]))
        zt_total = (ov.get("zt") or {}).get("total")
        breadth = ov.get("breadth") or {}
        if zt_total:
            parts.append(f"涨停 {zt_total} 家")
        if breadth.get("up") is not None and breadth.get("down") is not None:
            parts.append(f"涨跌家数 {breadth['up']}:{breadth['down']}")
    except Exception:
        pass
    return "；".join(parts)


def _plan_recent_news_titles(held: list[dict]) -> list[str]:
    """持仓股近 3 天新闻标题（最多 12 条，去重），给模型判断消息面。

    未来时间上界与 `_paper_news_rows` 同一道闸门（原因见那里的第四条）：
    写入侧已改成带 +08:00，但库里仍有历史坏行，坏时间戳会挤掉最新名额。
    """
    codes = [h["code"] for h in held][:12]
    if not codes:
        return []
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT title FROM ("
                "  SELECT DISTINCT ON (n.url) n.title, n.publish_time"
                "    FROM sa_news n "
                "    LEFT JOIN sa_news_related r ON r.url = n.url "
                "   WHERE (n.code = ANY(%s) OR r.code = ANY(%s)) "
                "     AND n.publish_time IS NOT NULL "
                "     AND n.publish_time <= now() + interval '1 hour' "
                "     AND n.publish_time > now() - interval '3 days' "
                "   ORDER BY n.url, n.publish_time DESC"
                ") t ORDER BY publish_time DESC LIMIT 12",
                (codes, codes))
            return [r[0] for r in cur.fetchall()]
    except Exception:
        return []


def _advice_watch_lines() -> list[str]:
    """自选观察池（排除已持仓）格式化行：行情快照 + 市值 + 量能 + 行业板块。"""
    held_codes = {p["code"] for p in _derive_holdings() if p["net_shares"] > 0}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT code, name, note FROM sa_watchlist")
        rows = [r for r in cur.fetchall() if r[0] not in held_codes]
    if not rows:
        return []
    quotes = fetch_quotes([r[0] for r in rows])
    try:
        vols = watchlist_volume_status([r[0] for r in rows])
    except Exception:
        vols = {}
    try:
        boards = sector_mod.stock_board_exposure([r[0] for r in rows])
    except Exception:
        boards = {}
    lines = []
    for code, name, note in rows:
        q = quotes.get(code) or {}
        if q.get("error") or not q.get("price"):
            continue
        vol = (vols.get(code) or {}).get("label") or ""
        ind = (boards.get(code) or {}).get("industry") or ""
        bits = [f"- {name or q.get('name', code)}（{code}）：现价 {q['price']:g} "
                f"{signed_pct_str(q.get('change_pct'))}，总市值 {q.get('market_cap') or '—'}亿"
                f" {q.get('currency', '')}"]
        if vol:
            bits.append(f"量能{vol}")
        if ind:
            bits.append(f"行业:{ind}")
        if note:
            bits.append(f"备注:{note}")
        lines.append("，".join(bits))
    return lines


def signed_pct_str(v) -> str:
    return f"（{v:+.2f}%）" if isinstance(v, (int, float)) else ""


def _advice_sector_lines(held_codes: list[str]) -> list[str]:
    """板块轮动摘要：当日评分前 5 板块 + 持仓股的行业归属（判断卖出时点/买入方向）。"""
    lines = []
    try:
        ov = sector_mod.build_overview(with_details=False)
        for b in (ov.get("boards") or [])[:5]:
            mom = f"，3日{b['mom3']:+.1f}%" if b.get("mom3") is not None else ""
            lines.append(f"- 轮动评分前5：{b['name']}（评分{b['score']}，"
                         f"今日{b['pct']:+.2f}%{mom}）" if isinstance(b.get('pct'), (int, float))
                         else f"- 轮动评分前5：{b['name']}（评分{b['score']}）")
    except Exception:
        pass
    try:
        exp = sector_mod.stock_board_exposure(held_codes)
        for code, info in exp.items():
            if info.get("industry"):
                lines.append(f"- {code} 所属行业板块：{info['industry']}")
    except Exception:
        pass
    return lines


def _advice_event_lines(codes: list[str]) -> list[str]:
    """未来 21 天解禁/增发 + 近 N 天减持的事件行（提款计划的 LLM 上下文）。

    ⚠️ 这里刻意**不用** alerts.DEFAULT_DAYS（半年）。页面给人看要看半年
    （什么时候会砸下来），但 LLM 决策只关心近期：把 6 个月后的解禁塞进
    prompt 只会稀释重点、烧 token，还可能让模型为半年后的事提前动作。
    两者窗口不同是**有意的**，别当漏改的 bug「顺手统一」掉。
    """
    LLM_EVENT_DAYS = 21
    try:
        conf = _alerts_conf()
        evs = alerts_mod.all_events(
            codes, days=LLM_EVENT_DAYS,
            reduce_lookback_days=int(conf.get("reduce_lookback_days",
                                              alerts_mod.DEFAULT_REDUCE_LOOKBACK)),
            include_reduce=bool(conf.get("reduce_enabled", True)))
    except Exception:
        return []
    return [f"- {alerts_mod.KIND_META.get(e['type'], ('•', e['type']))[1]} "
            f"{e['event_date']} {e['name']}（{e['code']}）"
            f"{' '.join(x for x in (e.get('shares_txt') or '', e.get('cap_txt') or '') if x)} "
            f"{e.get('detail') or ''}".strip()
            for e in evs[:10]]


def generate_plan_advice(plan_id: int, auto: bool = False) -> dict:
    """组上下文 -> 调 Claude -> 存 sa_plan_advice。返回存好的行。失败抛 HTTPException。"""
    totals = _withdrawn_totals()
    all_plans = _query_plans(totals)
    plans = [p for p in all_plans if p["id"] == plan_id]
    if not plans:
        raise HTTPException(404, f"计划 #{plan_id} 不存在")
    held, mv = _active_held()
    # 必须在**全部**计划上分配完再取这一个。只拿单行去分配会让它独占整池变现额，
    # 与 /api/plans 里显示的进度对不上（同一计划两个页面两个数）。
    rm = _realized_allocations(all_plans)
    view = _plan_view(plans[0], mv, held, rm.get(plans[0]["id"], 0.0))
    conf = llm_advisor.load_llm_conf()
    if not conf["enabled"]:
        raise HTTPException(400, "LLM 建议未启用（通知/提款页的 AI 配置里打开开关并填 API key）")
    # 量能信息对凑钱顺序有用：按持仓码批量取（失败不阻塞）
    try:
        vols = watchlist_volume_status([h["code"] for h in held])
        for h in held:
            h["vol_ratio"] = (vols.get(h["code"]) or {}).get("ratio")
    except Exception:
        pass
    held_codes = [h["code"] for h in held]
    # 融合全系统信息：自选观察池（买入候选）/ 板块轮动 / 解禁增发事件，全部失败降级不阻塞
    try:
        watch_lines = _advice_watch_lines()
    except Exception:
        watch_lines = []
    try:
        sector_lines = _advice_sector_lines(held_codes)
    except Exception:
        sector_lines = []
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT code FROM sa_watchlist")
            all_codes = sorted(held_codes + [r[0] for r in cur.fetchall()])
        event_lines = _advice_event_lines(all_codes)
    except Exception:
        event_lines = []
    context = llm_advisor.build_context_text(
        view, held, _plan_recent_news_titles(held), _plan_market_note(),
        watch_lines=watch_lines, event_lines=event_lines, sector_lines=sector_lines)
    try:
        content = llm_advisor.ask_advice(context, conf)
    except RuntimeError as exc:
        raise HTTPException(502, str(exc))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_plan_advice (plan_id, content, model, auto) "
            "VALUES (%s,%s,%s,%s) RETURNING id, created_at",
            (plan_id, content, conf["model"], auto))
        aid, created = cur.fetchone()
    return {"ok": True, "id": aid, "plan_id": plan_id, "model": conf["model"],
            "auto": auto, "created_at": created.isoformat(timespec="seconds"),
            "content": content}


@app.post("/api/plans/{plan_id}/advice")
def plan_advice_generate(plan_id: int):
    """手动生成一条 AI 提款建议（前端按钮触发，约 10-60s）。"""
    return generate_plan_advice(plan_id)


@app.get("/api/plans/{plan_id}/advice")
def plan_advice_latest(plan_id: int):
    """取某计划最新一条 AI 建议（无则 content=None，前端显示「生成建议」按钮）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, content, model, auto, created_at FROM sa_plan_advice "
                    "WHERE plan_id = %s ORDER BY created_at DESC, id DESC LIMIT 1",
                    (plan_id,))
        row = cur.fetchone()
    if not row:
        return {"content": None}
    return {"id": row[0], "content": row[1], "model": row[2], "auto": row[3],
            "created_at": row[4].isoformat(timespec="seconds")}


@app.get("/api/plans/{plan_id}/advice/history")
def plan_advice_history(plan_id: int, limit: int = 20):
    """某计划的 AI 建议历史（新→旧）。每次生成都存一行，页面默认只显示最新一条。"""
    limit = max(1, min(limit, 100))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, model, auto, created_at, left(content, 400) AS brief "
                    "FROM sa_plan_advice WHERE plan_id = %s "
                    "ORDER BY created_at DESC, id DESC LIMIT %s", (plan_id, limit))
        rows = cur.fetchall()
    return [{"id": r[0], "model": r[1], "auto": r[2],
             "created_at": r[3].isoformat(timespec="seconds"), "brief": r[4]}
            for r in rows]


@app.get("/api/llm/config")
def llm_get_config():
    conf = llm_advisor.load_llm_conf()
    conf.pop("api_key")  # 不回显 key 本体
    conf.update(llm_advisor.mask_key(llm_advisor.load_llm_conf()["api_key"]))
    # 兜底端点的令牌同理：不回显本体，只报是否已配 + 尾 4 位
    fb_key = str(conf.pop("fallback_api_key", "") or "")
    conf.update({"has_fallback_key": bool(fb_key),
                 "fallback_key_tail": fb_key[-4:] if fb_key else ""})
    return conf


@app.put("/api/llm/config")
def llm_update_config(body: LLMConfIn):
    conf = llm_advisor.load_llm_conf()
    if body.enabled is not None:
        conf["enabled"] = body.enabled
    if body.api_key:                      # 空串视为不修改
        conf["api_key"] = body.api_key.strip()
    if body.base_url is not None:
        conf["base_url"] = body.base_url.strip()
    if body.model:
        conf["model"] = body.model.strip()
    if body.auto_advice is not None:
        conf["auto_advice"] = body.auto_advice
    if body.timeout is not None:
        try:
            conf["timeout"] = max(10, min(int(body.timeout), 3600))
        except (TypeError, ValueError):
            pass  # 非法值当作未传，不报错、不写坏配置
    if body.tiers is not None:
        cur = dict(conf.get("tiers") or {})
        for t in llm_advisor.TIERS:
            v = body.tiers.get(t)
            if v is None:                  # 未传的档位保持原值
                continue
            cur[t] = str(v).strip()[:200]   # 空串 = 沿用默认 model，允许
        conf["tiers"] = cur
    # 兜底端点（第二端点）：空串 = 不修改，与 api_key 同约定
    if body.fallback_base_url is not None:
        conf["fallback_base_url"] = body.fallback_base_url.strip()
    if body.fallback_model is not None:
        conf["fallback_model"] = body.fallback_model.strip()
    if body.fallback_api_key:              # 空串视为不修改
        conf["fallback_api_key"] = body.fallback_api_key.strip()
    llm_advisor.save_llm_conf(conf)
    return llm_get_config()


@app.get("/api/llm/models")
def llm_list_models(refresh: bool = False):
    """拉上游 /v1/models 供前端做模型下拉。只读、带 120s 缓存；失败返回 ok:false + 可读原因。"""
    return model_client.list_models(refresh=refresh)


@app.get("/api/model/status")
def model_status():
    """当前生效的模型端点/模型名/档位 + 最后一次成功与失败（脱敏）。

    有了它就不用翻日志判断「现在到底走的哪个模型」「上次为什么失败」
    「兜底端点有没有接管过」—— 调模型的事全在 model_client 里，这里只做展示。
    """
    return model_client.status()


# ---------------- 财经日历（econ_calendar.py：规则事件 + 手动事件 + 盘前提醒） ----------------

import econ_calendar
import earnings_sync
import event_risk


class CalendarEventIn(BaseModel):
    event_date: str = Field(description="日期 YYYY-MM-DD")
    title: str = Field(min_length=1, max_length=200, description="事件名，如：美联储议息 FOMC")
    time_hint: str = Field(default="", max_length=16, description="北京时间提示，如 02:00")
    # note 上限 255 → 2000（2026-12-27 改）：DB 列同步 ALTER 成 text。
    # 255 的真实后果：一条法案要写「签署状态 + 150 天窗口 + 池内利好利空方向」，
    # 实测已写到 208 字符，只剩 16% 余量。
    note: str = Field(default="", max_length=2000)
    # event_key / market / level（2026-12-27 加）：event_key 关联影响面表
    # sa_event_impacts；market/level 修掉「手动事件一律 cn/mid」的硬编码
    # （一条美国法案原来被归成中国市场、中等级，永远不会提前 3 天预告）。
    event_key: str = Field(default="", max_length=64,
                           description="事件键，关联影响面，如 S.6088")
    market: str = Field(default="", max_length=8, description="cn / us，留空按 cn")
    level: str = Field(default="", max_length=8, description="high / mid / low，留空按 mid")


@app.get("/api/calendar")
def calendar_upcoming(months: int = 3):
    """未来 N 个月的财经日历（规则事件自动生成 + 手动事件 + CPI 同步，按日期排序）。"""
    months = max(1, min(months, 6))
    with get_conn() as conn:
        events = econ_calendar.upcoming_events(conn, months=months)
    return {"events": events, "sync": econ_calendar.sync_meta(),
            "earn_sync": earnings_sync.sync_meta()}


# ---------------- 事件避险预案（event_risk.py：披露前 if/else + 披露后分支匹配） ----------------
#
# 与「日历提醒」是两件事：日历只说「哪天披露」，这里冻结「披露前市场预期 /
# 估值隐含利润 / 同行对比 / 信息缺口」，并给出披露后按实际值落哪个分支、
# 该快跑还是减仓。**只读建议，不碰任何交易/资金逻辑。**
#
# `build_plan` 首次要打 101 `/financials/bundle`（冷启动实测 229 秒），
# 所以一律后台跑 + 状态轮询，不能同步占死请求线程。

_er_jobs: dict[str, dict] = {}
_er_lock = threading.Lock()


def _er_key(code: str, period: str) -> str:
    return "%s|%s" % (code, str(period)[:10])


def _er_job_view(key: str) -> dict:
    j = _er_jobs.get(key) or {}
    return {"running": bool(j.get("running")),
            "progress": j.get("progress") or "",
            "error": j.get("error") or "",
            "started_at": j.get("started_at") or "",
            "finished_at": j.get("finished_at") or ""}


def _er_snapshot(key: str) -> tuple[dict | None, str]:
    """后台已产出的 plan 优先，其次读落盘；两者都没有返回 (None, "")。"""
    j = _er_jobs.get(key) or {}
    plan = j.get("plan")
    if plan:
        return plan, j.get("text") or event_risk.render(plan)
    code, period = key.split("|", 1)
    plan = event_risk.load_plan(code, period)
    return (plan, event_risk.render(plan)) if plan else (None, "")


def _er_start(code: str, period: str, disclose_date: str) -> dict:
    key = _er_key(code, period)
    with _er_lock:
        if (_er_jobs.get(key) or {}).get("running"):
            return _er_job_view(key)
        _er_jobs[key] = {
            "running": True, "progress": "取数中（首次冷启动可能 1~4 分钟）",
            "error": "", "plan": None, "text": "",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "",
        }

    def _run() -> None:
        job = _er_jobs.get(key)
        if job is None:
            return
        try:
            plan = event_risk.build_plan(code, period, disclose_date, save=True)
            job["plan"] = plan
            job["text"] = event_risk.render(plan)
        except Exception as exc:                    # noqa: BLE001
            job["error"] = "%s: %s" % (type(exc).__name__, exc)
            print("[event_risk] %s %s 预案生成失败: %s"
                  % (code, period, job["error"]), flush=True)
        finally:
            job["running"] = False
            job["progress"] = ""
            job["finished_at"] = datetime.now().isoformat(timespec="seconds")

    threading.Thread(target=_run, name="er_plan", daemon=True).start()
    return _er_job_view(key)


def _er_lookup_event(code: str) -> dict:
    """本地财报同步缓存里找该股已披露/将披露的报告期与预约日（只读 JSON，不联网）。

    优先取**今天及以后最近的**一次预约披露；都过了就取最近一次已披露的。
    """
    try:
        today = _dt_mod.date.today().isoformat()
        since = (_dt_mod.date.today() - timedelta(days=200)).isoformat()
        cand = [e for e in earnings_sync.load_events(from_iso=since)
                if e.get("code") == "earn:own:%s" % code and e.get("period")]
        if not cand:
            return {}
        upcoming = [e for e in cand if str(e.get("date") or "") >= today]
        pick = min(upcoming, key=lambda e: str(e.get("date") or "")) if upcoming \
            else max(cand, key=lambda e: str(e.get("date") or ""))
        return {"period": str(pick["period"])[:10],
                "disclose_date": str(pick.get("date") or "")[:10]}
    except Exception as exc:                        # noqa: BLE001
        print("[event_risk] 读取财报排期失败（忽略）: %s" % exc, flush=True)
    return {}


def _er_default_period() -> str:
    """最近一个已结束的季末报告期（今天 2026-10-29 → 2026-09-30）。

    非持仓票（如天孚通信）不在 `earnings_sync` 缓存里，没有预约披露日可查；
    给个季末默认值总比让页面直接 400 好，取不到报表时预案会如实标缺口。
    """
    t = _dt_mod.date.today()
    best = None
    for m, d in ((12, 31), (9, 30), (6, 30), (3, 31)):
        y = t.year if (m, d) <= (t.month, t.day) else t.year - 1
        try:
            cand = _dt_mod.date(y, m, d)
        except ValueError:
            continue
        if cand <= t and (best is None or cand > best):
            best = cand
    return best.isoformat() if best else ""


@app.get("/api/event-risk/plans")
def event_risk_plans():
    """已落盘的预案清单（不含完整分支，页面列表用）。"""
    try:
        return {"ok": True, "items": event_risk.list_plans()}
    except Exception as exc:                        # noqa: BLE001
        return {"ok": False, "items": [],
                "error": "%s: %s" % (type(exc).__name__, exc)}


@app.get("/api/event-risk/plan")
def event_risk_plan(code: str, period: str = "", disclose_date: str = "",
                    refresh: bool = False):
    """某只票某报告期的条件式预案。

    - 有落盘/已产出的 plan → 立即返回文本（`refresh=1` 时同时后台重算）；
    - 没有 → 启动后台任务并返回 `job.running=true`，前端轮询 `/plan/status`。
    """
    code = (code or "").strip()
    if not re.fullmatch(r"\d{5,6}", code):
        raise HTTPException(400, "code 必须是 5~6 位数字证券代码")
    lookup = {}
    period_from = "explicit"
    if not period:
        lookup = _er_lookup_event(code)
        period = lookup.get("period") or ""
        period_from = "event" if period else ""
    period = (period or "").strip()[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period):
        period = _er_default_period()
        period_from = "default"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period):
        raise HTTPException(400, "period 必须是季末报告期（如 2026-09-30）")
    disclose_date = (disclose_date or lookup.get("disclose_date") or "").strip()[:10]
    key = _er_key(code, period)
    if refresh or not (_er_jobs.get(key) or {}).get("plan"):
        if refresh or not event_risk.load_plan(code, period):
            _er_start(code, period, disclose_date)
    plan, text = _er_snapshot(key)
    return {"ok": True, "code": code, "period": period, "period_from": period_from,
            "disclose_date": disclose_date, "plan": plan, "text": text,
            "from_cache": bool(plan), "job": _er_job_view(key)}


@app.get("/api/event-risk/plan/status")
def event_risk_plan_status(code: str, period: str = ""):
    key = _er_key(code, period)
    plan, text = _er_snapshot(key)
    return {"ok": True, "plan": plan, "text": text, "job": _er_job_view(key)}


# ---- 财报披露前/后避险预案：守护线程（2026-10-29）----
# 只读建议、绝不下单：本线程只调 event_risk.build_plan() / render() 与
# notifier，不碰任何成交路径（event_risk 也不 import paper_trading）。
_ER_NOTIFY_FILE = DATA_DIR / "event_risk_notified.json"
_ER_NOTIFY_LOCK = threading.Lock()
_ER_NOTIFY_KEEP = 500        # 只留最近 N 个已推送键，避免文件无限长
_ER_PUSH_LIMIT = 1800        # 推送正文上限（预案全文一般 400~900 字符）
_ER_MAX_BUILDING = 2         # 同时最多几个后台 build_plan（首次冷启动实测 229s）
_ER_LEVEL_TAG = {"critical": "【关键】", "high": "【高】"}


def _er_notified_load() -> list[str]:
    """已推送键（跨重启去重）。读不到就当空集合 —— 最多重复推一次，不能崩。"""
    try:
        with open(_ER_NOTIFY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as exc:                    # noqa: BLE001
        print("[event-risk] 已推送集合读取失败: %s" % exc, flush=True)
        return []
    return [str(x) for x in (data or []) if isinstance(x, str)]


def _er_notified_save(keys: list[str]) -> None:
    """原子写（先 .tmp 再 os.replace），半截 JSON 不会留在盘上。"""
    try:
        os.makedirs(str(DATA_DIR), exist_ok=True)
        tmp = str(_ER_NOTIFY_FILE) + ".tmp"
        with _ER_NOTIFY_LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(keys[-_ER_NOTIFY_KEEP:], f, ensure_ascii=False)
            os.replace(tmp, str(_ER_NOTIFY_FILE))
    except Exception as exc:                    # noqa: BLE001
        print("[event-risk] 已推送集合落盘失败: %s" % exc, flush=True)


def _er_building() -> int:
    """正在后台生成预案的数量（`_er_jobs` 会被其它线程插键，必须持锁读）。"""
    with _er_lock:
        return sum(1 for j in _er_jobs.values() if j.get("running"))


def _er_built_at(plan: dict) -> datetime | None:
    """plan.generated_at 是**带时区**的 ISO（+08:00），比较前归一到本地朴素时间。"""
    raw = str((plan or {}).get("generated_at") or "")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


def _er_plan_text(plan: dict, text: str = "") -> str:
    """render() 已含全部结论（分支 / 落地建议 / 数据缺口），直接推它。"""
    body = text or event_risk.render(plan or {})
    if len(body) > _ER_PUSH_LIMIT:
        body = body[:_ER_PUSH_LIMIT] + "\n…（已截断，全文见页面「事件避险预案」）"
    return body


def _event_risk_loop() -> None:
    """披露前冻结预期给 if / else if / else；披露后拿实际值匹配分支并推建议。

    与 `_t_advisory_loop` 刻意不同的是**没有交易时段闸门**：财报可能在周末
    或盘后披露，错过 pre / post 窗口的提醒就失去了避险意义；本线程只读不
    成交，非交易时段跑也没有副作用。

    去重键（落盘，跨重启有效）：
      - 已有实际值：`post|代码|报告期|分支`（分支变化会再推一次）
      - 只有披露前预案：`pre|代码|报告期`
    披露后还读不到实际值（正式报表未出）时**不推**，等下一轮补。
    """
    time.sleep(90)   # 冷启动让 init_db / 日历先就绪（同 _econ_sync_loop）
    while True:
        try:
            conf = _conf_section("event_risk")
            if not conf.get("enabled", True):
                time.sleep(300)
                continue
            iv = max(5, int(conf.get("interval_minutes") or 30))
            pre_days = max(1, min(int(conf.get("pre_days") or 7), 60))
            post_days = max(1, min(int(conf.get("post_days") or 10), 60))
            refresh_h = max(1, min(int(conf.get("refresh_hours") or 12), 168))

            held = {str(h.get("code")): (h.get("name") or "")
                    for h in (_derive_holdings() or [])
                    if int(h.get("net_shares") or 0) > 0}
            if not held:                        # 没有持仓就没什么可避险的
                time.sleep(iv * 60)
                continue

            today = datetime.now().date()
            since = (today - timedelta(days=max(pre_days, post_days) + 15)).isoformat()
            rows = []
            for ev in earnings_sync.load_events(from_iso=since):
                code = str(ev.get("code") or "")
                if not code.startswith("earn:own:"):
                    continue
                cd = code.split(":", 2)[2]
                if cd not in held:
                    continue
                period = str(ev.get("period") or "")[:10]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", period):
                    continue                # 美股/无报告期的事件不构成 A 股财报预案
                dd_s = str(ev.get("date") or "")[:10]
                try:
                    dd = datetime.strptime(dd_s, "%Y-%m-%d").date()
                except ValueError:
                    continue
                ahead = (dd - today).days
                if ahead > pre_days or ahead < -post_days:
                    continue
                rows.append((dd_s, cd, period, ahead))
            rows.sort()

            notified = _er_notified_load()
            done = set(notified)
            changed = False
            for dd_s, cd, period, ahead in rows:
                plan = event_risk.load_plan(cd, period)
                phase = "post" if ahead < 0 else "pre"
                built = _er_built_at(plan) if plan else None
                stale = bool(built) and \
                    (datetime.now() - built).total_seconds() >= refresh_h * 3600
                # 披露前冻结的预案只看得到「部署前预期」，永远不会自己长出
                # advice。披露日当天与之后必须重建一次才可能拿到实际值。
                # 用 `built.date() < today` 限流，避免报表一直不出时每 30 分钟
                # 重建一次（冷启动 229s，会把后台槽位占满）。
                need_fresh = (not (plan or {}).get("advice")
                              and ahead <= 0
                              and (built is None or built.date() < today))
                if plan is None or stale or need_fresh:
                    if _er_building() < _ER_MAX_BUILDING:
                        _er_start(cd, period, dd_s)
                    continue     # 本轮不推半成品，等下一轮用新 plan
                key = ""
                if plan.get("advice"):
                    key = "post|%s|%s|%s" % (cd, period,
                                             plan["advice"].get("branch") or "")
                elif phase == "pre":
                    key = "pre|%s|%s" % (cd, period)
                if not key or key in done:
                    continue
                name = plan.get("name") or held.get(cd) or cd
                if plan.get("advice"):
                    adv = plan["advice"]
                    title = "%s🚨 财报结果 %s %s（%s）" % (
                        _ER_LEVEL_TAG.get(adv.get("level") or "", ""),
                        cd, name, period)
                    event = "event_risk_post"
                else:
                    title = "📊 披露前预案 %s %s（%s，%s）" % (cd, name, period, dd_s)
                    event = "event_risk_pre"
                _notifier_notify_safe(title, _er_plan_text(plan), event=event)
                done.add(key)
                notified.append(key)
                changed = True
            if changed:
                _er_notified_save(notified)
            time.sleep(iv * 60)
        except Exception as exc:                # noqa: BLE001
            print("[event-risk] loop error: %s" % exc, flush=True)
            time.sleep(120)


@app.get("/api/macro/rates")
def macro_rates_view(days: int = 60):
    """中美国债收益率（页面画曲线 + 显示日变动）。

    一定带 stat_date 返回：美债按**美国交易日**更新，A 股早上打开时往往是
    前天的值，当成「今日」读会得出错误的结论。
    """
    with get_conn() as conn:
        return macro_rates.snapshot(conn, compare=1) if days >= 0 else \
            macro_rates.snapshot(conn, compare=abs(days))


@app.get("/api/macro/digest")
def macro_digest():
    """给报告用的 markdown 摘要（LLM 引用时带数据日）。"""
    with get_conn() as conn:
        return {"markdown": macro_rates.digest(conn)}


@app.post("/api/macro/rates/sync")
def macro_rates_sync(days: int = 400):
    """手动同步收益率（每天一次足够；页面「刷新」用）。"""
    try:
        with get_conn() as conn:
            return {"ok": True, **macro_rates.sync(conn, days=days)}
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {str(exc)[:200]}")


# ---- 全球利率（FRED，2026-10-17 新增）----
# 为什么单开一组端点而不是并进 /api/macro/rates：数据源不同（FRED vs akshare），
# 更新节奏不同（日频 US + 月频日德英韩 vs 日频中美），且失败要能分开报 ——
# 并进一条的话，FRED 挂了会把 akshare 那部分也标成失败。

@app.get("/api/macro/global")
def macro_global_view():
    """各国 10Y 国债收益率（含中国 10Y；日/德/英/韩为月频，带数据日与滞后）。

    无表/无数据时回可读 ok:False（不是 500）—— 页面加载时表很可能还没建。
    """
    with get_conn() as conn:
        return macro_rates.global_snapshot(conn)


@app.post("/api/macro/global/sync")
def macro_global_sync(days: int = 400):
    """手动同步 FRED 6 序列（每天一次足够；页面「同步」用）。"""
    try:
        with get_conn() as conn:
            return macro_rates.sync_global(conn, days=days)
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {str(exc)[:200]}")


# ---- 核心宽基 ETF 资金流（2026-10-17 新增）----

@app.get("/api/etf/flows")
def etf_flows_view(days: int = 90):
    """15 只宽基 ETF 的份额/净值 + 估算净申赎（差额在读取时按相邻记录日算）。

    无表/无数据回可读 ok:False —— 首次使用点「同步」或等守护线程采集。
    """
    with get_conn() as conn:
        return etf_flows.snapshot(conn, days=days)


@app.post("/api/etf/flows/sync")
def etf_flows_sync(days: int = 30):
    """手动同步：回补沪市份额（按日拉取）+ 深市最新快照 + 缺失净值。

    首次全量回补约 30 个交易日 × 1 请求 + 15 次净值请求（几十秒）；
    稳态每个交易日只需 1~2 次请求（增量）。
    """
    try:
        with get_conn() as conn:
            return etf_flows.sync(conn, days=days)
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {str(exc)[:200]}")


def _ipo_strategy_deps() -> dict:
    """打新策略需要的实时数据：持仓（算各市场市值）+ 自选股（筛底仓候选）。

    ⚠️ 持仓口径必须与持仓页一致，所以**直接复用 `_derive_holdings()`**
    （按 sa_trades 全流水回放），而不是自己查 `sa_holdings`：

    - `sa_holdings` 只有 6 列（code/name/shares/cost/buy_date/added_at），
      没有 `avg_cost` —— 早先这里写 `SELECT ... avg_cost` 直接 500。
    - 更重要的是**净值口径**：`sa_holdings.shares` 是「当前股数」，
      而 `_derive_holdings()` 的 `net_shares` 扣掉已卖出并算真实摊薄成本。
      打新市值要的是「实际持有的非限售股数 × 现价」，用错口径会让
      「我有多少沪市市值」算错，进而给出错误的挪仓建议。
    """
    positions = _derive_holdings()
    holdings = []
    for p in positions:
        if p.get("net_shares", 0) <= 0:      # 已清仓不计入市值
            continue
        holdings.append({"code": p["code"], "name": p.get("name") or "",
                         "shares": float(p["net_shares"]),
                         "avg_cost": float(p.get("avg_cost") or 0),
                         "realized_pnl": p.get("realized_pnl", 0)})
    # 行情用本模块既有的 fetch_quotes（app.py:752，腾讯 A股 + 新浪港股）
    quotes = fetch_quotes([h["code"] for h in holdings]) if holdings else {}
    for h in holdings:
        q = quotes.get(h["code"]) or {}
        h["quote"] = {"price": q.get("price"), "change_pct": q.get("change_pct"),
                      "name": q.get("name") or h.get("name")}
    watchlist = list_watchlist()          # 自带行情，且已有 dividend_yield 字段
    return {"holdings": holdings, "watchlist": watchlist,
            "holdings_note": "口径与持仓页一致（sa_trades 全流水回放）",
            "samples": ipo_calendar._load().get("items") or []}


def _holdings_for_ipo() -> list[dict]:
    """给打新额度算市值用的持仓（只取 code/shares/quote.price）。

    额度基数来自 `ipo_quota.avg_market_cap`，它只用 `code` 和 `shares`
    （现价市值只用于对比，不参与额度计算）。这里照样带 quote，
    是为了让降级路径下 `ipo_strategy.current_market_cap` 仍可用。
    """
    try:
        return _ipo_strategy_deps()["holdings"]
    except Exception as exc:
        print(f"[ipo] 取持仓失败（额度会算成 0 并标注降级）: {exc}", flush=True)
        return []


def _bool_arg(v: str) -> bool:
    """把 query 里的 'false'/'0'/'no' 正确转成 False。

    FastAPI 的 bool 参数会把非空字符串都当 True，所以前端传
    `use_llm=false` 时若直接用 bool 会得到 True —— 表现为「明明点了关闭
    LLM，后台还是调了一次 LLM」。这里显式解析。
    """
    return str(v).strip().lower() in ("1", "true", "yes", "on")


@app.get("/api/ipo/strategy")
def ipo_strategy_view(days: int = 30, target_ratio: float = 1.0,
                      use_llm: str = "false"):
    """打新策略：未来 N 天待申购新股的逐只决策 + 挪仓计划。

    三层分工，界面上也分开显示：
      · 数字（配号数/中签率/期望收益/涨幅基准）—— 全部来自实测统计，无硬编码
      · 挪仓计划 —— 规则算
      · 值不值得为它挪 / 风险点 —— LLM 判断（use_llm=false 可关）

    只读，不改任何持仓 —— 真正下单仍由你手动决定。
    """
    deps = _ipo_strategy_deps()
    use_llm_bool = _bool_arg(use_llm)
    with get_conn() as conn:
        plans = ipo_strategy.strategy_for_upcoming(
            holdings=deps["holdings"], watchlist=deps["watchlist"],
            days=days, samples=deps["samples"], target_ratio=target_ratio,
            conn=conn, use_llm=use_llm_bool)
        ctx = ipo_market.cached_context(conn, deps["samples"])
        lrm = lot_rate.load_model(conn)
    cap = ipo_strategy.current_market_cap(deps["holdings"])
    return {"plans": plans, "days": days, "target_ratio": target_ratio,
            "market_context": {
                "median_gain": ((ctx.get("gain_stats") or {}).get("primary") or {}).get("median"),
                "adjusted_gain": ctx.get("adjusted_gain"),
                "adjusted_note": ctx.get("adjusted_note"),
                "broke_rate": ((ctx.get("gain_stats") or {}).get("primary") or {}).get("broke_rate"),
                "sample_n": ((ctx.get("gain_stats") or {}).get("primary") or {}).get("n"),
                "sentiment": ctx.get("sentiment"),
                "low_confidence": ctx.get("low_confidence"),
                "source": "近期已上市新股实测统计 × 当期赚钱效应，无硬编码收益率",
            },
            "market_cap": {k: cap[k] for k in ("sh", "sz", "bj")},
            "positions": cap["positions"],
            "excluded": cap["excluded"],
            "lot_rate_model": lrm,
            "rules": {"lot_value": ipo_strategy.LOT_VALUE,
                      "min_market_cap": ipo_strategy.MIN_MARKET_CAP,
                      "note": "市值按 T-2 日定格；只认本市场市值；"
                              "深市持仓不能用于打沪市新股"}}


@app.get("/api/ipo/gain-model")
def ipo_gain_model(board: str = ""):
    """新股首日涨幅模型：用**已上市新股**的真实数据校准，含破发率与情绪折算。"""
    samples = ipo_calendar._load().get("items") or []
    with get_conn() as conn:
        return {"model": ipo_market.market_context(conn, samples, board=board),
                "digest": ipo_market.digest_for_llm(conn, samples, board=board),
                "total_samples": len(samples)}


@app.post("/api/ipo/base-pool")
def ipo_base_pool(min_dividend_yield: float = 0.035, max_drawdown: float = 0.25):
    """沪市底仓候选（高股息 + 低波动 + 上市满 1 年）。"""
    wl = list_watchlist()
    return {"candidates": ipo_strategy.base_pool_candidates(
                wl, min_dividend_yield=min_dividend_yield,
                max_drawdown=max_drawdown),
            "filters": {"min_dividend_yield": min_dividend_yield,
                        "max_drawdown": max_drawdown,
                        "note": "只选沪市（60/601/603/605/688），"
                                "深市与北交所不计入打新市值"}}


@app.get("/api/ipo/quota")
def ipo_quota_view(days: int = 45):
    """打新额度现状 + 该提前多久补仓（2026-10-01 加）。

    额度按交易所口径：**T-2 日前 20 个交易日日均市值 ÷ 5000**。
    所以「提前几天提醒」不是拍脑袋的常数，而是按
    「补到目标市值后，配号数涨到目标需要几个交易日」倒推出来的。
    """
    import ipo_quota
    import ipo_quota_alert
    holdings = _holdings_for_ipo()
    avg = ipo_quota.avg_market_cap(holdings)
    alerts = ipo_quota_alert.build_alerts(holdings=holdings, days=days,
                                         notify=False)
    return {
        "avg_market_cap": avg,
        "quota_by_market": {m: ipo_quota.quota_from_cap(avg, m)
                            for m in ("sh", "sz", "bj")},
        "alerts": alerts,
        "should_notify_now": [a for a in alerts if a["should_notify"]],
        "markdown": ipo_quota_alert.format_wx(
            [a for a in alerts if a["should_notify"]]),
        "rule": ("额度 = T-2 日前 20 个交易日日均市值 ÷ 5000，"
                 "向下取整。只算非限售 A 股普通股市值"),
    }


@app.post("/api/ipo/quota/notify")
def ipo_quota_notify(days: int = 45):
    """立刻推一次打新额度提醒（手工触发用，不等守护线程）。"""
    import ipo_quota_alert
    alerts = ipo_quota_alert.build_alerts(
        holdings=_holdings_for_ipo(), days=days, notify=True)
    if not alerts:
        return {"ok": True, "sent": 0,
                "note": "当前没有到提醒时机的票（提前量未到，或该档位已提醒过）"}
    _notifier_notify_safe(f"🎫 打新额度提醒（{len(alerts)} 只）",
                          ipo_quota_alert.format_wx(alerts),
                          event="ipo_quota")
    return {"ok": True, "sent": len(alerts),
            "codes": [a["code"] for a in alerts]}


@app.get("/api/ipo/lot-rate")
def ipo_lot_rate_view():
    """中签率估算模型状态：样本量、总配号数中位/P25/P75、置信度。

    为什么需要它：待申购新股的中签率**发行公告才公布**，akshare 的字段
    对未上市票是空的 —— 拿不到就只能给「无法评估」。这里用历史已上市新股
    反推「全市场总配号数」来估算，并如实标出置信度。
    """
    return lot_rate.status(get_conn())


@app.get("/api/ipo/status")
def ipo_status():
    return ipo_calendar.status()


@app.get("/api/ipo/upcoming")
def ipo_upcoming(days: int = 30, market: str = ""):
    return {"items": ipo_calendar.upcoming(days=days, market=market)}


@app.get("/api/ipo/digest")
def ipo_digest(days: int = 30):
    return {"markdown": ipo_calendar.digest(days)}


@app.post("/api/ipo/sync")
def ipo_sync():
    try:
        return {"ok": True, **ipo_calendar.sync()}
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {str(exc)[:200]}")


@app.get("/api/holiday/status")
def holiday_status():
    """节假日/交易日历状态：覆盖年份、来源 URL、抽取方式(LLM/兜底)、与交易所对账。

    页面用它显示「今天是否交易日 / 当前节日 / 下一个交易日」，也让
    「日历到底从哪来的」随时可核验（source_url + fetched_at + used）。
    """
    return holiday_calendar.status()


@app.get("/api/holiday/year/{year}")
def holiday_year(year: int):
    """某一年完整日历（假期区间 + 调休上班日 + 校验告警 + 对账结果）。"""
    cal = holiday_calendar.calendar(year)
    if not cal:
        raise HTTPException(404, f"{year} 年日历尚未构建（通知通常每年 11 月上旬发布）")
    return cal


@app.post("/api/holiday/check-alert")
def holiday_check_alert():
    """手动触发休市/调休提醒检查（推送仍走事件矩阵开关）。"""
    with get_conn() as conn:
        try:
            return {"alerts": holiday_calendar.check_holiday_alert(
                notify_fn=_notifier_notify_safe)}
        except Exception as exc:
            raise HTTPException(502, f"{type(exc).__name__}: {str(exc)[:200]}")


@app.post("/api/macro/check-alert")
def macro_check_alert(threshold: float = 0.05):
    """手动触发美债异动检查。"""
    with get_conn() as conn:
        return {"alerts": macro_rates.check_alert(
            conn, notify_fn=_notifier_notify_safe, threshold=threshold)}


@app.post("/api/holiday/refresh")
def holiday_refresh(payload: dict | None = None):
    """强制重建指定年份（默认今年+明年）。会真的抓公告 + 调 LLM，约 30 秒。"""
    years = (payload or {}).get("years")
    if years is not None and not isinstance(years, list):
        raise HTTPException(400, "years 应为数组，如 [2027]")
    try:
        return {"ok": True, "result": holiday_calendar.refresh(years)}
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {str(exc)[:200]}")


@app.post("/api/calendar/events")
def calendar_add_event(e: CalendarEventIn):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", e.event_date.strip()):
        raise HTTPException(400, "日期格式应为 YYYY-MM-DD")
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                "INSERT INTO sa_calendar_events "
                "(event_date, time_hint, title, note, event_key, market, level) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (e.event_date, e.time_hint.strip(), e.title.strip(), e.note.strip(),
                 e.event_key.strip(), e.market.strip() or "cn", e.level.strip() or "mid"))
        except Exception as exc:
            # 老库还没有 event_key/market/level 三列 —— 退回旧写入路径，别把接口搞挂。
            if "event_key" not in str(exc):
                raise
            cur.execute(
                "INSERT INTO sa_calendar_events (event_date, time_hint, title, note) "
                "VALUES (%s,%s,%s,%s) RETURNING id",
                (e.event_date, e.time_hint.strip(), e.title.strip(), e.note.strip()))
        return {"ok": True, "id": cur.fetchone()[0]}


class EventImpactIn(BaseModel):
    """事件影响面：一条事件 × 一个标的 × 一个方向 + 依据 + 期限。"""
    event_key: str = Field(min_length=1, max_length=64,
                           description="事件键，关联 sa_calendar_events.event_key，如 S.6088")
    code: str = Field(min_length=1, max_length=16, description="标的代码")
    direction: str = Field(default="neutral", max_length=8,
                           description="pos 利好 / neg 利空 / neutral 中性")
    horizon: str = Field(default="short", max_length=8,
                         description="short 短期 / mid 中期 / both 双向")
    reason: str = Field(default="", max_length=2000,
                        description="判定依据（对应条款 / 传导链 / 实盘校验）")
    event_date: str = Field(default="", description="事件日期 YYYY-MM-DD，可空")
    name: str = Field(default="", max_length=64)


@app.get("/api/event-impacts")
def event_impacts_list(code: str = "", event_key: str = ""):
    """查影响面：给 code 查「这只票受哪些事件影响」，给 event_key 查「这个事件影响哪些票」。"""
    if not code and not event_key:
        raise HTTPException(400, "需要 code 或 event_key 之一")
    import psycopg2.extras
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        if code:
            cur.execute("SELECT * FROM sa_event_impacts WHERE code=%s ORDER BY event_key", (code,))
        else:
            cur.execute("SELECT * FROM sa_event_impacts WHERE event_key=%s ORDER BY code", (event_key,))
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for k in ("event_date", "updated_at"):
            r[k] = econ_calendar._iso(r.get(k))
    return {"ok": True, "count": len(rows), "items": rows}


@app.post("/api/event-impacts")
def event_impact_set(body: EventImpactIn):
    """写一条影响面（幂等 upsert：同 event_key + code 覆盖，不产生重复行）。"""
    if body.direction not in ("pos", "neg", "neutral"):
        raise HTTPException(400, "direction 只能是 pos / neg / neutral")
    if body.horizon not in ("short", "mid", "both"):
        raise HTTPException(400, "horizon 只能是 short / mid / both")
    d = body.event_date.strip()
    if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        raise HTTPException(400, "event_date 格式应为 YYYY-MM-DD")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_event_impacts "
            "(event_key, event_date, code, name, direction, horizon, reason, source) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,'manual') "
            "ON CONFLICT (event_key, code) DO UPDATE SET name=EXCLUDED.name, "
            "direction=EXCLUDED.direction, horizon=EXCLUDED.horizon, "
            "reason=EXCLUDED.reason, event_date=EXCLUDED.event_date, updated_at=now() "
            "RETURNING id",
            (body.event_key.strip(), d or None, body.code.strip(), body.name.strip(),
             body.direction, body.horizon, body.reason.strip()))
        return {"ok": True, "id": cur.fetchone()[0]}


@app.delete("/api/calendar/events/{event_id}")
def calendar_del_event(event_id: int):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sa_calendar_events WHERE id = %s RETURNING id", (event_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, f"事件 #{event_id} 不存在")
    return {"ok": True, "removed": event_id}


@app.post("/api/calendar/check")
def calendar_check():
    """手动跑一次日历盘前提醒（同键只推一次，重复调用不会轰炸）。"""
    with get_conn() as conn:
        return {"alerts": econ_calendar.check_calendar_once(conn, notify_fn=notifier.notify)}


def _earn_positions() -> list[dict]:
    """财报排期的跟踪对象 = 真实持仓 ∪ 模拟持仓（去重，只含在手的）。

    真实持仓口径复用 `_derive_holdings()`（与持仓页一致）；模拟盘持仓走
    `paper_trading._derive_paper_positions`（它已过滤掉 shares<=0 的）。
    任一来源失败不阻断另一个 —— 值不值班到「没有持仓」而不跟踪。
    """
    out: dict[str, str] = {}
    try:
        for p in _derive_holdings():
            if int(p.get("net_shares") or 0) > 0:
                out[p["code"]] = p.get("name") or p["code"]
    except Exception as exc:
        print(f"[earnings] 真实持仓读取失败（继续用模拟持仓）: "
              f"{type(exc).__name__}: {str(exc)[:160]}", flush=True)
    try:
        with get_conn() as conn, conn.cursor() as cur:
            for code, pos in paper_trading._derive_paper_positions(cur).items():
                out.setdefault(code, (pos or {}).get("name") or code)
    except Exception as exc:
        print(f"[earnings] 模拟持仓读取失败: "
              f"{type(exc).__name__}: {str(exc)[:160]}", flush=True)
    return [{"code": c, "name": n} for c, n in sorted(out.items())]


def _earn_roster() -> dict:
    """A股名册（code→name）：只用于校验 LLM 给龙头的「代码-名字」一致性。

    名册不完整（实测缺 000333 美的集团）→ 「不在名册」不算无效；
    校验失败也只丢那一条龙头，不影响同步本身。
    """
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT code, name FROM sa_stock_roster")
            out: dict[str, str] = {}
            for r in cur.fetchall():
                code = r["code"] if isinstance(r, dict) else r[0]
                name = r["name"] if isinstance(r, dict) else r[1]
                if code:
                    out[str(code)] = str(name or "")
            return out
    except Exception as exc:
        print(f"[earnings] 名册读取失败（跳过名字校验）: "
              f"{type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return {}


@app.post("/api/calendar/sync")
def calendar_sync_all():
    """手动触发日历数据同步（CPI 排期 + 财报排期），后台跑，完成后页面「刷新」可见。

    - CPI：逐日扫百度经济日历，窗口 calendar.sync_days（默认 60 天），约半分钟。
    - 财报：A股预约披露（东财）+ 美股财报日历（Nasdaq），窗口 calendar.earn_days
      （默认 60 天）；板块龙头映射仅在首次/持仓变化时调 LLM（可能几分钟）。
    两边各自互斥；已有任务在跑时返回 busy，不排队。
    """
    conf = _conf_section("calendar") or {}
    days = max(7, min(int(conf.get("sync_days", 60) or 60), 180))
    cpi = econ_calendar.sync_async(days=days)
    if conf.get("earn_enabled", True):
        edays = max(7, min(int(conf.get("earn_days", 60) or 60), 180))
        try:
            earn = earnings_sync.sync_async(positions=_earn_positions(), days=edays,
                                            roster=_earn_roster())
        except Exception as exc:
            earn = {"started": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    else:
        earn = {"started": False, "error": "财报同步已关闭（calendar.earn_enabled=false）"}
    return {"cpi": cpi, "earnings": earn}


# ---------------- 现金/存款机会成本基准（cash_baseline.py，2026-11-08） ----------------

@app.get("/api/cash-baseline")
def cash_baseline_get():
    """页面核对「模型看到了什么」：缓存快照 + config 摘要 + 注入文本示例。

    sample 用假 conn（不读 sa_macro_rates，10Y 行省略）—— 页面只看存款/货基/
    LPR 的数据新鲜度；10Y 在决策上下文里另有 macro 块覆盖。"""
    import cash_baseline as cb
    st = cb.status()
    try:
        st["sample"] = cb.build_injection(None, code="000000", name="（示例）",
                                          recent_ret20=None)
    except Exception as exc:                              # noqa: BLE001
        st["sample_error"] = str(exc)[:200]
    return st


@app.post("/api/cash-baseline/sync")
def cash_baseline_sync():
    """手动触发同步（拿不到锁立即 busy，不排队）。单次 = 一条 101 HTTP，同步执行。"""
    import cash_baseline as cb
    return cb.sync(force=True)


def _calendar_loop():
    """财经日历守护线程：交易日 start_time–end_time 窗口（默认 8:00–12:00，可网页改）
    内每 5 分钟查一次（同键只推一次，实际每天只会推一条今明事件/重要预告），盘前及时推微信。"""
    while True:
        try:
            now = datetime.now()
            sh, sm = _sched_time("calendar", "start_time")
            eh, em = _sched_time("calendar", "end_time")
            if holiday_calendar.is_trading(now.date()) and (now.hour, now.minute) >= (sh, sm) \
                    and (now.hour, now.minute) < (eh, em) \
                    and _conf_enabled("calendar", True):
                with get_conn() as conn:
                    econ_calendar.check_calendar_once(conn, notify_fn=notifier.notify)
            time.sleep(300)
        except Exception as exc:
            print(f"[calendar] loop error: {exc}", flush=True)
            time.sleep(600)


def _econ_sync_loop():
    """日历数据同步守护线程（CPI + 财报排期）：每 sync_interval_hours（默认 24h，可网页改）
    滚动同步一轮。

    为什么独立线程：CPI 全窗口扫描约 60 次请求、半分钟左右；财报一轮约 45 次
    Nasdaq 请求 +（仅首次/持仓变动）一次 LLM 映射，可能几分钟。塞进
    _calendar_loop 会让盘前提醒晚发；手动触发走 /api/calendar/sync 的临时线程，
    与这里互斥不排队。

    启动后先等 90 秒：import app 本身要几十秒且一串守护线程在就绪，这不是
    紧急任务，别和它们抢。之后每 10 分钟看一眼是否到期（到期才真正联网）。
    """
    time.sleep(90)
    while True:
        try:
            conf = _conf_section("calendar") or {}
            interval = max(1, int(conf.get("sync_interval_hours", 24) or 24))
            if conf.get("sync_enabled", True):
                if econ_calendar.sync_due(interval):
                    days = max(7, min(int(conf.get("sync_days", 60) or 60), 180))
                    res = econ_calendar.sync_cpi_events(days=days)
                    print(f"[calendar] CPI 同步: {res}", flush=True)
            if conf.get("earn_enabled", True):
                if earnings_sync.sync_due(interval):
                    edays = max(7, min(int(conf.get("earn_days", 60) or 60), 180))
                    res = earnings_sync.sync_earnings(positions=_earn_positions(),
                                                      days=edays, roster=_earn_roster())
                    print(f"[calendar] 财报排期同步: {res}", flush=True)
            time.sleep(600)
        except Exception as exc:
            print(f"[calendar] 同步循环出错: {exc}", flush=True)
            time.sleep(1800)


def _conf_enabled(section: str, default: bool) -> bool:
    """config.yaml 某段的 enabled 开关读取（calendar/withdrawal 等轻量段共用）。"""
    try:
        import yaml
        data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
        return bool((data.get(section) or {}).get("enabled", default))
    except Exception:
        return default


# ---------------- 自选股事件告警（限售解禁 / 增发上市，见 alerts.py） ----------------

import alerts as alerts_mod


def _conf_section(section: str) -> dict:
    try:
        import yaml
        data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
        return data.get(section) or {}
    except Exception:
        return {}


# ---------------- 实盘风控硬规则（2026-12-13） ----------------
# 规则本体在 risk_rules.py（纯计算，不 import app），配置在 config.yaml 顶层 `risk:` 段。
# 这两条规则把 2026 全年实盘流水的复盘结论固化成闸门：R1/R2/R3/R6 拦建议，R4/R5 只提示。


def _risk_conf() -> dict:
    """风控硬规则配置（顶层 risk: 段）。读不到就用模块默认值。"""
    return _conf_section("risk") or {}


def _risk_ctx(need_fx: bool = False) -> dict:
    """风控闸门需要的组合上下文：港币汇率 / 当月。

    ⚠️ 这里**故意不提供占比分母**：集中度的分母统一是「持仓市值合计」
    （risk_rules.BASIS_TEXT），由各调用方拿**自己手里那批持仓的实时市值**
    现算 —— 持仓页徽标、体检端点、做T闸门三处必须是同一个数。
    曾经这里读 sa_daily_pnl 的 total_cny（账户总资产，含现金，而且是**日终
    快照**），那张表在 101 上现在是空的；一旦回填，三处的占比就会分叉成
    两个数（页面显示一个、闸门按另一个判）。所以这里只留 fx 与月份。
    """
    out: dict = {"fx_hkd": None, "month": datetime.now().strftime("%Y-%m")}
    if need_fx:
        try:
            r = _hkd_cny_rate()
            if r:
                out["fx_hkd"] = float(r)
        except Exception:                  # noqa: BLE001
            pass
    return out


def _risk_total_cny(rows: list[dict] | None = None) -> float:
    """集中度占比的**唯一分母**：持仓市值合计（实时市值折人民币，不含现金）。

    与 risk_rules.BASIS_TEXT 同一口径。app 的两处（/api/holdings 的逐票徽标、
    /api/risk/audit 的组合体检）都调它；做T闸门在 t_trading 内部按同一口径
    自己算（它手里只有 quotes × shares）。
    """
    total = 0.0
    for r in rows or []:
        if int(r.get("net_shares") or 0) <= 0:
            continue
        total += float(r.get("market_value_cny") or 0)
    return round(total, 2)


# ---------------- 调度设置（config.yaml schedule 段 + 各模块抓取周期，网页可改） ----------------

def _parse_hhmm(raw: str) -> tuple[int, int] | None:
    """'HH:MM' → (h, m)；格式非法返回 None。"""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(raw or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _sched_time(group: str, key: str) -> tuple[int, int]:
    """读 schedule.<group>.<key> 的 HH:MM。缺段/缺键/坏值一律回落默认值。"""
    raw = (_conf_section("schedule").get(group) or {}).get(key)
    parsed = _parse_hhmm(raw)
    if parsed:
        return parsed
    fallback = _parse_hhmm(DEFAULT_SCHEDULE.get(group, {}).get(key, "00:00"))
    return fallback or (0, 0)


def _load_schedule_conf() -> dict:
    """schedule 段 + 各模块抓取周期的合并视图（GET /api/schedule 用）。"""
    section = _conf_section("schedule")
    merged = {}
    for group, defaults in DEFAULT_SCHEDULE.items():
        merged[group] = {**defaults, **(section.get(group) or {})}
    intervals = {}
    for name in DEFAULT_INTERVALS:
        conf = _conf_section(name)
        defaults = DEFAULT_INTERVALS[name]
        ikey = _interval_key(name)
        intervals[name] = {
            # news 没有真身 enabled（0 分钟即关闭），用周期反推一个给 UI 显示
            "enabled": (int(conf.get(ikey, defaults["interval_minutes"]) or 0) > 0
                        if name in INTERVAL_NO_ENABLED
                        else bool(conf.get("enabled", defaults["enabled"]))),
            "has_enabled": name not in INTERVAL_NO_ENABLED,
            "key": ikey,
            "interval_minutes": int(conf.get(ikey, defaults["interval_minutes"]) or 0),
        }
    return {"schedule": merged, "intervals": intervals}


def _render_schedule_block(schedule: dict) -> str:
    """把 schedule 段渲染成 config.yaml 文本块（供 conf_util 整段替换）。"""
    def q(v) -> str:
        return "'" + str(v).replace("'", "''") + "'"
    out = ["# 定时任务时间（网页「⚙️ 调度设置」可改，1 分钟内生效，无需重启；本机时间，周一~周五）",
           "# premarket/postmarket_report：盘前简报 premarket-brief.md / 盘后复盘 daily-summary.md",
           "schedule:"]
    for group, defaults in DEFAULT_SCHEDULE.items():
        cur = {**defaults, **(schedule.get(group) or {})}
        out.append(f"  {group}:")
        for key, dv in defaults.items():
            val = cur.get(key, dv)
            if isinstance(val, bool):
                out.append(f"    {key}: {str(val).lower()}")
            else:
                out.append(f"    {key}: {q(val)}")
    return "\n".join(out)


def _render_crypto_block(crypto: dict) -> str:
    c = {**crypto_watch.DEFAULT_CRYPTO_CONF, **(crypto or {})}
    return "\n".join([
        "# 币圈 24h 趋势参考（gate.io 股票永续；欧易 OKX 本机直连不通，此为平替源）",
        "# interval_minutes: 抓价周期，0=关闭；alert_threshold_pct: |24h涨跌| 阈值，推微信",
        "# link_*: 「币↔股」关联统计（日涨跌相关/beta/比价偏离）",
        "# link_alert_dev_pct: 比价偏离超此值(%)推微信，0=关闭；其余 link_* 见 README",
        "crypto:",
        f"  enabled: {str(bool(c['enabled'])).lower()}",
        f"  interval_minutes: {int(c['interval_minutes'])}",
        f"  alert_threshold_pct: {c['alert_threshold_pct']}",
        f"  alert_cooldown_hours: {int(c['alert_cooldown_hours'])}",
        f"  link_enabled: {str(bool(c['link_enabled'])).lower()}",
        f"  link_refresh_hours: {int(c['link_refresh_hours'])}",
        f"  link_lookback_days: {int(c['link_lookback_days'])}",
        f"  link_min_overlap: {int(c['link_min_overlap'])}",
        f"  link_alert_dev_pct: {c['link_alert_dev_pct']}",
        f"  link_alert_cooldown_hours: {int(c['link_alert_cooldown_hours'])}",
    ])


class ScheduleIn(BaseModel):
    schedule: dict | None = None
    intervals: dict | None = None
    crypto: dict | None = None
    mp: dict | None = None
    x: dict | None = None


# crypto 段里需要按整数校验的键：(键名, 下界, 上界)。上界 1440 = 24 小时上限。
CRYPTO_INT_FIELDS = (
    ("interval_minutes", 0, 1440),
    ("alert_cooldown_hours", 1, 720),
    ("link_refresh_hours", 0, 720),
    ("link_lookback_days", 10, 500),
    ("link_min_overlap", 3, 200),
    ("link_alert_cooldown_hours", 1, 720),
)
# mp / x 段：只有这几个键，其余一律 400（防止前端拼错字段名静默写坏 config）
MP_KEYS = tuple(wechat_mp.DEFAULT_MP_CONF)
X_KEYS = tuple(x_monitor.DEFAULT_X_CONF)
MP_INT_FIELDS = (("interval_minutes", 0, 1440), ("max_items", 1, 100),
                 ("keep_days", 1, 3650), ("timeout", 3, 300))
X_INT_FIELDS = (("interval_minutes", 0, 1440), ("max_tweets", 1, 200),
                ("keep_days", 1, 3650), ("wait_timeout", 1, 300),
                ("max_text", 100, 20000))


@app.get("/api/schedule")
def schedule_get():
    """调度页初始数据：schedule 段（各任务几点做）+ 各模块抓取周期 + 币圈/公众号/X 监控。"""
    data = _load_schedule_conf()
    data["crypto"] = crypto_watch.load_crypto_conf()
    data["mp"] = wechat_mp.load_mp_conf()
    data["x"] = x_monitor.load_x_conf()
    return data


@app.put("/api/schedule")
def schedule_update(body: ScheduleIn):
    """保存调度设置：整段替换 schedule / crypto 段，抓取周期逐键手术式改写
    （各模块段里还有别的键，不能整段替换）。写操作走 conf_util.WRITE_LOCK，
    与 news 段的整文件重写互斥，不会丢段。"""
    ops: list[tuple[str, str, object]] = []
    schedule = body.schedule
    if schedule is not None:
        # 校验：时间字段必须 HH:MM，enabled 必须布尔
        merged = _load_schedule_conf()["schedule"]
        for group, values in schedule.items():
            if group not in DEFAULT_SCHEDULE or not isinstance(values, dict):
                raise HTTPException(400, f"未知的调度分组：{group}")
            for key, val in values.items():
                if key not in DEFAULT_SCHEDULE[group]:
                    raise HTTPException(400, f"{group} 不支持字段 {key}")
                if key == "enabled":
                    merged[group][key] = bool(val)
                elif not _parse_hhmm(val):
                    raise HTTPException(400, f"{group}.{key} 时间格式应为 HH:MM，收到 {val!r}")
                else:
                    merged[group][key] = str(val).strip()
        schedule = merged
    for name, values in (body.intervals or {}).items():
        if name not in DEFAULT_INTERVALS or not isinstance(values, dict):
            raise HTTPException(400, f"未知的抓取模块：{name}")
        ikey = _interval_key(name)
        for key, val in values.items():
            if key == "enabled":
                # news 的真身没有 enabled：勾上就保证周期 ≥1，取消就置 0
                if name in INTERVAL_NO_ENABLED:
                    cur = int((_conf_section(name).get(ikey) or 0))
                    ops.append((name, ikey, max(cur, 1) if val else 0))
                else:
                    ops.append((name, "enabled", bool(val)))
            elif key == "interval_minutes":
                try:
                    minutes = int(val)
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{name}.interval_minutes 必须是整数")
                if not 0 <= minutes <= 1440:
                    raise HTTPException(400, f"{name}.interval_minutes 需在 0~1440 之间")
                ops.append((name, ikey, minutes))
            else:
                raise HTTPException(400, f"{name} 不支持字段 {key}")
    crypto = body.crypto
    if crypto is not None:
        for key in crypto:
            if key not in crypto_watch.DEFAULT_CRYPTO_CONF:
                raise HTTPException(400, f"crypto 不支持字段 {key}")
        crypto = {**crypto_watch.DEFAULT_CRYPTO_CONF,
                  **{k: v for k, v in crypto.items() if v is not None}}
        # 逐个规范化整数键：不校验的话，一个 "abc" 会原样写进 config.yaml，
        # 之后每一轮守护线程 int() 转换都炸，且该模块静默停摆
        for key, lo, hi in CRYPTO_INT_FIELDS:
            if key not in crypto:
                continue
            try:
                val = int(crypto[key])
            except (TypeError, ValueError):
                raise HTTPException(400, f"crypto.{key} 必须是整数")
            if not lo <= val <= hi:
                raise HTTPException(400, f"crypto.{key} 需在 {lo}~{hi} 之间")
            crypto[key] = val
        for key in ("enabled", "link_enabled"):
            if key in crypto:
                crypto[key] = bool(crypto[key])
        for key in ("alert_threshold_pct", "link_alert_dev_pct"):
            if key in crypto:
                crypto[key] = float(crypto[key])

    def _norm_extra(body_obj, defaults, int_fields, section):
        """mp / x 两段结构一样：白名单校验 + 整数规范化。返回 None 表示没传。"""
        if body_obj is None:
            return None
        for key in body_obj:
            if key not in defaults:
                raise HTTPException(400, f"{section} 不支持字段 {key}")
        # 兜底必须取**现有配置**，不能取模块默认值。
        # 事故（2026-10-10 09:45）：调度页只回传它界面上有的字段
        # （mp 只有 enabled/interval_minutes/notify_new），而这里是
        # `{**DEFAULT_MP_CONF, **请求}` —— 请求里没有的键一律回默认值，
        # 于是「保存调度设置」一次就把用户填的 mp.auth 抹成空串。
        # 后果不是配置难看，是同步直接死：nginx 的 /rss 反代要求
        # `Authorization: Bearer <token>`，token 一没，13 个订阅源全 401，
        # 公众号同步静默停摆 35 小时（WeRSS 侧文章照常在产出）。
        # 同 AGENTS.md 记的「网页保存 LLM 设置把 llm.model 清空」，同一类洞。
        # 只认 defaults 里有的键：段里出现未知键时不该被渲染出去。
        current = _conf_section(section)
        base = {**defaults, **{k: v for k, v in current.items() if k in defaults}}
        out = {**base, **{k: v for k, v in body_obj.items() if v is not None}}
        for key, lo, hi in int_fields:
            if key in body_obj:
                try:
                    val = int(out[key])
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{section}.{key} 必须是整数")
                if not lo <= val <= hi:
                    raise HTTPException(400, f"{section}.{key} 需在 {lo}~{hi} 之间")
                out[key] = val
        for key in ("enabled", "notify_new", "include_retweets"):
            if key in body_obj:
                out[key] = bool(out[key])
        return out

    mp = _norm_extra(body.mp, wechat_mp.DEFAULT_MP_CONF, MP_INT_FIELDS, "mp")
    xconf = _norm_extra(body.x, x_monitor.DEFAULT_X_CONF, X_INT_FIELDS, "x")
    with conf_util.WRITE_LOCK:
        if schedule is not None:
            conf_util.replace_or_append_section(
                CONFIG_FILE, "schedule", _render_schedule_block(schedule))
        if crypto is not None:
            conf_util.replace_or_append_section(
                CONFIG_FILE, "crypto", _render_crypto_block(crypto))
        # mp / x：**逐键手术式写，绝不整段替换**。调度页只回传界面上的 5 个键，
        # 整段替换会把段里其余的键全部抹掉 —— mp.auth 一没，nginx 反代的
        # `Bearer` 门槛就把 13 个订阅源全打成 401「RSS requires token」，
        # 公众号同步静默停摆（2026-10-10、2026-11-08 两次事故同一把刀：
        # 10-10 修了合并层 `_norm_extra`，但渲染层 `_render_mp_block` 只输出
        # 5 个键，等于白修）。嵌套 dict（relevance_llm/export）不归调度页管，
        # 跳过不写。
        if mp is not None:
            for k, v in mp.items():
                if isinstance(v, dict):
                    continue
                conf_util.set_section_key(CONFIG_FILE, "mp", k, v)
        if xconf is not None:
            for k, v in xconf.items():
                if isinstance(v, dict):
                    continue
                conf_util.set_section_key(CONFIG_FILE, "x", k, v)
        for section_key, key, value in ops:
            conf_util.set_section_key(CONFIG_FILE, section_key, key, value)
    return schedule_get()


def _alerts_conf() -> dict:
    """告警配置。reduce_lookback_days 兜底用 alerts_mod 的模块默认，
    免得 app 里再抄一份真源（抄了就会漂——config_schema 的 d: 也要跟着改）。"""
    conf = _conf_section("alerts")
    conf.setdefault("reduce_enabled", True)
    conf.setdefault("reduce_lookback_days", alerts_mod.DEFAULT_REDUCE_LOOKBACK)
    return conf


@app.get("/api/alerts/upcoming")
def alerts_upcoming(days: int = 0):
    """自选股事件（页面每次现拉，不受已推送状态影响）。

    含**未来**的解禁/增发（days 窗口）和**刚过去**的减持（reduce_lookback_days
    回看）——两类时间方向相反，见 alerts.py 模块头。

    `days=0` = 用 alerts.DEFAULT_DAYS（半年）。⚠️ 上限从 90 放宽到 366 的原因：
    原来写死 `days: int = 14` + `min(days, 90)`，于是**前端写半年、后端静默
    砍成 90 天** —— 页面文案说「未来半年」，数据其实只有 3 个月，典型的
    「看起来改了其实没改」。默认值改为跟随模块常量，以后改一处即可。
    """
    days = int(days or alerts_mod.DEFAULT_DAYS)
    days = max(1, min(days, 366))
    conf = _alerts_conf()
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT code FROM sa_watchlist")
        codes = [r[0] for r in cur.fetchall()]
    events = alerts_mod.all_events(
        codes, days=days,
        reduce_lookback_days=int(conf.get("reduce_lookback_days",
                                          alerts_mod.DEFAULT_REDUCE_LOOKBACK)),
        include_reduce=bool(conf.get("reduce_enabled", True)))
    # 港股解禁并入同一块（2026-11-24 用户要求「告警下面 A 股港股都包含」）。
    # 自动合并为主：镜像陈旧才拉一次 101（3 秒超时）；人工补录只兜底扫描漏掉的。
    hk_ok, hk_sync_err = _sync_hk_alert_mirror()
    hk_events, hk_read_err = _load_hk_alert_events(days)
    events += hk_events
    # 带上图标/中文标签，页面直接渲染，别让前端再写一份 type->文案的映射
    for e in events:
        icon, label = alerts_mod.KIND_META.get(e["type"], ("•", e["type"]))
        e["icon"], e["label"] = icon, label
    # 两类事件合并后重新按日期倒序（减持在过去 vs 解禁在未来，混排才有「最新的先看」语义）
    events.sort(key=lambda e: (e.get("event_date") or "", -(e.get("cap_yi") or 0)),
                reverse=True)
    return {"days": days,
            "reduce_lookback_days": int(conf.get("reduce_lookback_days",
                                                  alerts_mod.DEFAULT_REDUCE_LOOKBACK)),
            "events": events,
            "hk_count": len(hk_events),
            "hk_source": ("auto" if hk_ok else "stale"),
            "hk_error": hk_sync_err or hk_read_err}


# ---------------- 港股供给冲击（IPO 锁定期 / 融资禁售承诺）----------------
# 为什么单独开一组端点而不是塞进 /api/alerts/upcoming：
#   1. **数据来源完全不同** —— 那边是东财 A 股报表（零成本、毫秒级），
#      这边要走 HKEXnews + MinerU 解析 + LLM 抽取（分钟级、还要配额）。
#      混在一起会让「页面加载慢」被误判成「东财挂了」。
#   2. **两条线的语义不同**，不能共用一份事件列表（见 hk_supply_scan 模块头）。
#   3. 前端要能**分别**显示，并各自显示「未取到」的原因。
#
# ⚠️ 本机**必须**代理到 101 的 hk-supply 服务，不能直接跑解析：
#    2026-10-12 实测本机到 hkexnews **连续 8 次全失败**（WinError 10054
#    连接被重置 + TLS 握手超时，api.ipify.org 同样不通 —— 本机被 wmsxwd 的
#    TUN 劫持全流量）；101 侧 prefix 200、PDF 1049004 字节完整。
#    所以本机只负责「查 sa_watchlist 得到持仓港股」+「转发」，解析在 101。
#
# 分层（2026-10-12 用户纠正后定）：**101 服务对任意港股代码通用，不内置
# 任何持仓清单**；「你持有哪些」是会变的业务状态，由本机查库得到后传过去。
# 曾经把当时 8 只持仓写进 .env 的 HK_CODES 当默认值，那等于把会变的业务
# 状态固化进部署配置 —— 加一只票就要改配置重新部署，且从配置上看不出
# 服务支持哪些股票。

HK_SUPPLY_URL = os.environ.get("HK_SUPPLY_URL", "http://101.43.25.101:8090")

# ---------------- 港股解禁并入首页告警（2026-11-24 用户要求）----------------
# 首页「解禁/增发/减持告警」原来只有 A 股（东财报表），港股那条线扫到了
# ipo_lockup 条款却只在下方「港股解禁期」区块显示 —— 用户明确要求「港股扫到了
# 也要录入，告警下面 A 股港股都包含」。
#
# ⚠️ 为什么用本地镜像而不是在告警里直接请求 101：hk_supply_last() 的超时是
#    30 秒，塞进首页会让「加载告警」被网络拖住（101 不通时尤其明显）。
#    镜像由 /api/hk-supply/last 成功返回时顺手刷新，告警只读本地文件，零网络。
HK_ALERT_MIRROR = DATA_DIR / "hk_supply_alert_mirror.json"
HK_MANUAL_EVENTS = DATA_DIR / "hk_supply_manual_events.json"


def _hk_trim_num(n: float, digits: int = 2) -> str:
    """去掉无意义的小数尾零（不用 alerts._trim，那是私有实现）。"""
    s = f"{n:.{digits}f}".rstrip("0").rstrip(".")
    return s or "0"


def hk_lockup_to_events(items: list, days: int = 183) -> list[dict]:
    """把港股扫描出的 ipo_lockup 条款转成首页告警事件格式。

    ⚠️ 只取 ipo_lockup（股东锁定期满 = 这批股票真的可以卖了）；
       issuer_pledge（发行人承诺不发新股）**不是股份解禁**，用户 2026-10-12
       明确要求两条线绝不能混。所以这里刻意忽略 issuer_pledge。
    ⚠️ 金额是「按现价估算」的港币，直接写进 cap_txt 并标币种；
       不塞进 cap_yi —— 那是 A 股人民币口径，混进去前端会显示「亿元」误导。
    ⚠️ 只收窗口内**未来**事件；缺 unlock_date 的一律跳过（不编日期）。
    """
    today = date.today()
    try:
        end = today + timedelta(days=max(1, min(int(days or 183), 366)))
    except (TypeError, ValueError):
        end = today + timedelta(days=183)
    out = []
    for it in items or []:
        code = str(it.get("code") or "").strip()
        if not code:
            continue
        name = it.get("name") or code
        for cl in it.get("ipo_lockup") or []:
            raw_date = str(cl.get("unlock_date") or "")[:10]
            try:
                dt = date.fromisoformat(raw_date)
            except ValueError:
                continue
            if not (today <= dt <= end):
                continue
            shares = cl.get("amount_shares") or cl.get("shares")
            pct = cl.get("amount_pct") or cl.get("pct")
            amt = cl.get("amount")               # 港币元，按现价估算
            bits = []
            if shares and isinstance(shares, (int, float)) and shares > 0:
                bits.append(alerts_mod.fmt_shares(shares))
            if pct and isinstance(pct, (int, float)) and pct > 0:
                bits.append(f"{_hk_trim_num(float(pct))}%")
            cap_txt = ""
            if amt and isinstance(amt, (int, float)) and amt > 0:
                cap_txt = f"约{_hk_trim_num(amt / 1e8)}亿港元（按现价估算）"
            party = str(cl.get("party") or "").strip()
            detail = "港股股东锁定期届满"
            if party:
                detail += f"·{party}"
            detail += "·来源：港交所公告解析"
            out.append({
                "event_date": raw_date, "code": code, "name": name,
                "type": "lift", "market": "hk", "source": "hk_scan",
                "shares_txt": " / ".join(bits), "cap_txt": cap_txt,
                "detail": detail,
                "quote": str(cl.get("quote") or "")[:300],
                "announcement": str(cl.get("_title") or "")[:200],
            })
    out.sort(key=lambda e: (e["event_date"], e["code"]))
    return out


def _load_hk_alert_events(days: int = 183) -> tuple[list[dict], str | None]:
    """读本地镜像 + 人工核实补录的事件（都不发网络请求）。

    返回 (events, error)。错误只在**两个文件都读不到**时给出；单个文件坏
    不影响另一边，避免一条脏数据让整块告警消失。
    """
    events, errors = [], []
    for path, tag in ((HK_MANUAL_EVENTS, "manual"), (HK_ALERT_MIRROR, "mirror")):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            raw = d.get("events", []) if tag == "manual" else d.get("items", [])
            events += (hk_lockup_to_events(raw, days) if tag == "mirror"
                       else [e for e in raw if isinstance(e, dict)])
        except FileNotFoundError:
            pass
        except Exception as exc:                      # noqa: BLE001
            errors.append(f"{path.name}:{str(exc)[:60]}")
    # 人工事件也遵守 days 窗口（解禁日过了就不再占首页位置）
    today_iso = date.today().isoformat()
    end_iso = (date.today() + timedelta(days=max(1, min(int(days or 183), 366)))).isoformat()
    events = [e for e in events
              if e.get("market") == "hk" and e.get("event_date", "")[:10] >= today_iso
              and e.get("event_date", "")[:10] <= end_iso]
    # 同一票同一天同类型去重：人工补录优先（它通常是扫描漏掉、人工核实的）
    seen, dedup = set(), []
    for e in sorted(events, key=lambda x: (x.get("source") != "manual",
                                           x.get("event_date", ""), x.get("code", ""))):
        k = (e.get("type"), e.get("code"), e.get("event_date"))
        if k in seen:
            continue
        seen.add(k)
        dedup.append(e)
    dedup.sort(key=lambda e: (e.get("event_date", ""), e.get("code", "")), reverse=True)
    return dedup, ("；".join(errors) or None)


def _refresh_hk_alert_mirror(items: list) -> None:
    """/api/hk-supply/last 拿到新结果时刷新镜像（失败不影响主流程）。"""
    try:
        HK_ALERT_MIRROR.write_text(
            json.dumps({"saved_at": datetime.now().isoformat(timespec="seconds"),
                        "items": items or []}, ensure_ascii=False, indent=1),
            encoding="utf-8")
    except Exception as exc:                          # noqa: BLE001
        print(f"[hk-alert] mirror write failed: {exc}", flush=True)


HK_ALERT_MIRROR_TTL = 6 * 3600                      # 镜像 6 小时内算新鲜


def _sync_hk_alert_mirror(force: bool = False) -> tuple[bool, str | None]:
    """镜像缺失/陈旧时主动拉一次 101，让「自动合并」成为主路径。

    用户 2026-11-24 要求「优先自动合并」——不能等用户点开港股区块才刷新。
    但首页告警也不能被 101 的网络问题拖死：3 秒超时，失败就沿用旧镜像，
    并把原因透出到 API 响应，前端可显式提示「港股数据未更新」。
    """
    if not force:
        try:
            if time.time() - HK_ALERT_MIRROR.stat().st_mtime < HK_ALERT_MIRROR_TTL:
                return True, None
        except OSError:
            pass
    try:
        r = requests.get(HK_SUPPLY_URL + "/last", timeout=3)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        d = r.json()
        items = d.get("items") or []
        # found=False / 空结果**不覆盖**旧镜像：解析服务暂时没结果 != 没有解禁
        if d.get("found") and items:
            _refresh_hk_alert_mirror(items)
        return True, None
    except Exception as exc:                          # noqa: BLE001
        return False, str(exc)[:100]


def _hk_watchlist_codes() -> list[str]:
    """自选股里的港股代码（按代码排序，去重）。

    这是「谁持有」的唯一真相来源。**刻意不放配置里** —— 配置是部署期的
    静态事实，持仓是每天都在变的业务状态。
    """
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT DISTINCT code FROM sa_watchlist ORDER BY code")
            rows = cur.fetchall()
        return [r[0] for r in rows if _market_of(r[0]) == "hk"]
    except Exception:
        return []


@app.get("/api/hk-supply/status")
def hk_supply_status():
    """港股这条线的状态。**不发解析请求**，只探 101 的 /health。"""
    conf = _conf_section("hk_supply") or {}
    codes = _hk_watchlist_codes()
    svc, svc_err = None, None
    try:
        r = requests.get(HK_SUPPLY_URL + "/health", timeout=15)
        svc = r.json() if r.status_code == 200 else {"ok": False}
        if r.status_code != 200:
            svc_err = "服务返回 HTTP %s" % r.status_code
    except Exception as exc:                            # noqa: BLE001
        svc_err = "连不上 %s：%s" % (HK_SUPPLY_URL, str(exc)[:120])
    return {
        # 本机不再需要 MinerU token —— 它配在 101 服务那边了
        "service_url": HK_SUPPLY_URL,
        "service_ok": bool(svc and svc.get("ok")),
        "service_health": svc,
        "service_error": svc_err,
        "enabled": bool(conf.get("enabled", True)),
        # ⚠️ 默认 0 = 每只票**全部**候选都解析（不再截断到 3 份）。
        #   2026-10-15 实测：修好 HKEXnews 的日期参数（fromDate，见
        #   hk_supply.search_announcements）后 8 只自选港股真实候选 46 份，
        #   截断到 3 份等于「每只票一半以上相关公告没看过就下结论」。
        "max_docs": int(conf.get("max_docs") or 0),
        "retention_days": hk_supply.HS.HKEX_RETENTION_DAYS,
        "hk_codes": codes,                 # 来自 sa_watchlist，不是配置
        "hk_count": len(codes),
        "reason": (svc_err or "") if not (svc and svc.get("ok"))
                  else ((svc or {}).get("reason") or ""),
    }


def _hk_attach_market(items: list) -> list:
    """给港股解禁条款补上**当前价**和**估算解禁金额**。

    ⚠️ 为什么在本机做而不在 101：101 那个服务没有行情源（它只跑
       MinerU + LLM），而金额 = 股数 × 现价，现价只有本机有
       （`fetch_quotes` 批量一次）。
    ⚠️ 金额是**估算**：用的是今天的收盘/最新价，不是解禁当天的价格。
       所以前端必须标「按现价估算」。宁可标清楚，也不要给一个
       看起来精确的金额（AGENTS.md：假精确比没有更糟）。
    ⚠️ 没有股数就**不给金额**，绝不返回 0 —— 0 元会被读成「解禁了但
       金额为 0」，与「金额未知」完全是两回事。
    """
    if not items:
        return items
    try:
        quotes = fetch_quotes([it.get("code") for it in items if it.get("code")])
    except Exception:                                  # noqa: BLE001
        quotes = {}
    by_code = {c: (q or {}) for c, q in (quotes or {}).items()}
    for it in items:
        px = (by_code.get(it.get("code")) or {}).get("price")
        for key in ("ipo_lockup", "issuer_pledge"):
            for cl in it.get(key) or []:
                sh = cl.get("amount_shares")
                cl["price"] = px
                cl["amount"] = (round(float(px) * sh, 2)
                                if (sh and px and isinstance(px, (int, float)))
                                else None)
    return items


@app.get("/api/hk-supply/last")
def hk_supply_last():
    """上次解析结果（落盘）。**页面加载就调它** —— 免得每次都得重新点一遍。

    ⚠️ 为什么必须有（2026-10-15）：解析 8 只票实测 38 分钟，而结果原先只
    存在 101 的**进程内存**里，刷新页面就没了 → 用户看到的是「点按钮 →
    等半天 → 刷新 → 一切归零」，于是连报「还是没有呀」。
    """
    try:
        r = requests.get(HK_SUPPLY_URL + "/last", timeout=30)
        d = r.json()
    except Exception as exc:                            # noqa: BLE001
        return {"found": False, "items": [],
                "error": "读上次结果失败：%s" % str(exc)[:160]}
    d["items"] = _hk_attach_market(d.get("items") or [])
    d["service_url"] = HK_SUPPLY_URL
    # 顺手刷新首页告警的本地镜像（带现价/金额的 items），这样告警不用再走网络
    if d.get("found") and d["items"]:
        _refresh_hk_alert_mirror(d["items"])
    return d


@app.get("/api/hk-supply/scan")
def hk_supply_scan(codes: str = "", max_docs: int = 0):
    """港股禁售/锁定条款。**只读，绝不下单**。**异步**：立刻返回 job_id。

    `codes` 留空 = 查自选股里的全部港股（来自 sa_watchlist）。
    传 `codes=00700` 就能查**任意**港股，与持仓无关。

    ⚠️ 为什么要异步（2026-10-13 用户要求进度条）：解析要 3~6 分钟，
       同步请求期间前端只有转圈，用户连报三次「一直没结果不知道什么情况」。
       现在立即返回 job_id，页面轮询 `/api/hk-supply/job/{id}` 拿**真实进度**
       （已处理公告份数 / 总份数 / 当前在解析哪一份）。
    """
    conf = _conf_section("hk_supply") or {}
    if not conf.get("enabled", True):
        return {"job_id": None, "error": "港股供给冲击已关闭"
                                        "（config.yaml hk_supply.enabled）"}
    st = hk_supply_status()
    if not st["service_ok"]:
        return {"job_id": None, "error": st["reason"] or "101 服务不可用",
                "service_url": HK_SUPPLY_URL}
    want = [c.strip() for c in (codes or "").split(",") if c.strip()] or st["hk_codes"]
    if not want:
        return {"job_id": None, "error": "自选股里没有港股（A 股解禁见上面那块）",
                "service_url": HK_SUPPLY_URL}
    docs = int(max_docs or conf.get("max_docs") or 0)
    url = "%s/scan?codes=%s&max_docs=%d" % (HK_SUPPLY_URL, ",".join(want), docs)
    try:
        r = requests.post(url, timeout=60)          # 只等「启动」，不等解析
        d = r.json()
    except Exception as exc:                            # noqa: BLE001
        return {"job_id": None, "error": "调用 101 解析服务失败：%s" % str(exc)[:200],
                "service_url": HK_SUPPLY_URL}
    if r.status_code != 200:
        return {"job_id": None, "error": "101 服务 HTTP %s：%s"
                % (r.status_code, r.text[:200]), "service_url": HK_SUPPLY_URL}
    d["service_url"] = HK_SUPPLY_URL
    d.setdefault("queried_codes", want)
    return d


@app.get("/api/hk-supply/job/{jid}")
def hk_supply_job(jid: str):
    """轮询进度。done/total 是**已处理的公告份数**，不是股票数。"""
    try:
        r = requests.get("%s/job/%s" % (HK_SUPPLY_URL, jid), timeout=30)
        d = r.json()
    except Exception as exc:                            # noqa: BLE001
        return {"state": "error", "error": "轮询失败：%s" % str(exc)[:160],
                "done": 0, "total": 0}
    d["service_url"] = HK_SUPPLY_URL
    return d


@app.post("/api/alerts/check")
def alerts_check():
    """手动触发一次告警扫描（新事件推微信/邮件；同事件只推一次）。"""
    conf = _alerts_conf()
    with get_conn() as conn:
        fresh = alerts_mod.check_alerts_once(
            conn, notify_fn=notifier.notify, days=int(conf.get("days", 14)),
            reduce_lookback_days=int(conf.get("reduce_lookback_days",
                                              alerts_mod.DEFAULT_REDUCE_LOOKBACK)),
            include_reduce=bool(conf.get("reduce_enabled", True)))
    return {"ok": True, "alerted": fresh}


def _alerts_loop():
    """事件告警守护线程：工作日 check_time（默认 8:30，可网页改）后查一轮（每日一次；
    事件去重记在 data/alerts_state.json，重启不会重复轰炸，首轮发现的历史事件也会推）。

    减持类事件靠「每日扫一遍」兜住周末/长假：法定预披露是提前 15 个交易日，
    漏过一轮不会错过整个计划；回看天数只需覆盖到上次扫描即可（默认 5 天 ≥ 长假）。
    """
    last_day = None
    while True:
        try:
            now = datetime.now()
            conf = _alerts_conf()
            ah, am = _sched_time("alerts", "check_time")
            if (conf.get("enabled", True) and holiday_calendar.is_trading(now.date())
                    and (now.hour, now.minute) >= (ah, am) and now.hour < 21
                    and last_day != now.date()):
                with get_conn() as conn:
                    fresh = alerts_mod.check_alerts_once(
                        conn, notify_fn=notifier.notify,
                        days=int(conf.get("days", 14)),
                        reduce_lookback_days=int(
                            conf.get("reduce_lookback_days",
                                     alerts_mod.DEFAULT_REDUCE_LOOKBACK)),
                        include_reduce=bool(conf.get("reduce_enabled", True)))
                last_day = now.date()
                if fresh:
                    print(f"[alerts] pushed {len(fresh)} new events", flush=True)
            time.sleep(600)
        except Exception as exc:
            print(f"[alerts] loop error: {exc}", flush=True)
            time.sleep(600)


# ---------------- 全市场供给冲击 + 海外市场（解禁/增发/减持 + 美日韩资金抽离） ----------------
# 与上面的 alerts.py 是**两个维度**，不是替代关系：
#   alerts.py        = 自选股（逐代码查，只覆盖你盯的票）
#   supply_events.py = 全市场（解禁/增发/减持按日聚合 + 历史分位数判「潮」）
#   global_markets.py= 美日韩 + 港股相对强弱（港资可买美日韩 → 资金抽离视角）
import supply_events
import hk_supply_scan as hk_supply
import global_markets
import channels_watch
import analysis_learn


def _analysis_learn_conf() -> dict:
    """分析技法学习配置（config.yaml 的 analysis_learn 段）。

    `mode` 是**同一字段的两端**，不是两套代码（见 analysis_learn 模块 docstring）：
      - `ai`（默认）AI 自进化：抽取后 score>=activate_score 直接 active，
        低于阈值的落 pending（可以人工捞回来）
      - `manual`  人工审核：一律 pending，人改 status 才生效
    随时改这个值即可切换，**已生效的技法不受影响**（审核粒度是单条）。
    """
    c = _conf_section("analysis_learn") or {}
    c.setdefault("enabled", True)
    c.setdefault("mode", "ai")
    c.setdefault("activate_score", 7.0)
    c.setdefault("limit", 12)
    c.setdefault("max_chars", 2600)
    c.setdefault("min_chars", analysis_learn.MIN_CHARS)
    c.setdefault("auto_loop", True)
    c.setdefault("loop_interval_minutes", 720)
    return c


def _anal_tech_block(cur, c: dict | None = None, as_of=None,
                     bump_hits: bool = True) -> str:
    """注入用技法文本；配置关闭或查询失败都返回空串（调用方直接跳过该区块）。

    这里**吞掉所有异常**：技法注入是「锦上添花」，绝不能因为它让报告/决策失败。
    `bump_hits=False` 给预览端点用 —— 看一眼不该让「被注入次数」计数虚增。
    """
    c = c if c is not None else _analysis_learn_conf()
    if not c.get("enabled", True):
        return ""
    try:
        return analysis_learn.build_injection_block(
            cur, limit=int(c.get("limit", 12)),
            as_of=as_of, max_chars=int(c.get("max_chars", 2600)),
            bump_hits=bump_hits)
    except Exception as exc:
        print(f"[anal_tech] 注入失败（跳过，不影响主流程）: {exc}", flush=True)
        return ""


def _anal_tech_block_with_conn() -> str:
    """自开连接的注入入口（给 deps 这种「无游标可用」的调用方用）。

    hits 计数是**观测用途**，不值得为它多开一次提交 —— 但要 commit，
    否则游标随连接关闭回滚，hits 永远是 0（这正是「打印了但没生效」那类坑）。
    """
    try:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            block = _anal_tech_block(cur)
        conn.commit()          # hits 计数要落库
        return block
    except Exception as exc:
        print(f"[anal_tech] 注入失败（跳过，不影响主流程）: {exc}", flush=True)
        return ""


def _channels_conf() -> dict:
    """视频号监控配置（config.yaml 的 channels 段，单一源走 `_conf_section`）。

    `api_base` 默认 127.0.0.1:2026 —— wx_channel 只监听本机，且**必须**跑在
    装了 PC 微信并已登录的机器上（还要管理员权限注入 WeChatAppEx.exe）。
    """
    conf = _conf_section("channels")
    conf.setdefault("enabled", False)          # 默认关：依赖本机 PC 微信
    conf.setdefault("api_base", channels_watch.DEFAULT_API)
    conf.setdefault("comments", True)
    conf.setdefault("comment_pages", 1)
    conf.setdefault("max_new_per_sub", 5)
    conf.setdefault("interval_minutes", 30)
    return conf


def _channels_subs() -> list:
    """订阅列表：优先读 config.yaml，其次读 data/channels_subs.json。"""
    c = _channels_conf()
    subs = c.get("subscriptions")
    if isinstance(subs, list) and subs:
        return [s for s in subs if isinstance(s, dict) and s.get("username")]
    return channels_watch.load_subs()


def _run_channels_once() -> dict:
    """采集一轮视频号内容。**任何异常都不许中断调用方**（守护线程会 log 后继续）。"""
    c = _channels_conf()
    if not c.get("enabled", False):
        return {"skipped": True, "reason": "channels.enabled=false"}
    api = c.get("api_base") or channels_watch.DEFAULT_API
    asr_conf = {
        "enabled": bool(c.get("asr", {}).get("enabled", False)),
        "provider": c.get("asr", {}).get("provider", "siliconflow"),
        # api_key 走环境变量优先：config.yaml 是明文密钥文件（已 gitignore），
        # 但能从环境注入更安全，也不怕误提交
        "api_key": os.environ.get("SILICONFLOW_API_KEY", "")
                   or c.get("asr", {}).get("api_key", ""),
        "model": c.get("asr", {}).get("model", ""),
        "base_url": c.get("asr", {}).get("base_url",
                                          "https://api.siliconflow.cn/v1"),
        "timeout": int(c.get("asr", {}).get("timeout", 300)),
        "api_token": c.get("api_token", ""),
    }
    subs = _channels_subs()
    if not subs:
        return {"skipped": True, "reason": "没有订阅博主（channels.subscriptions 或 "
                                           "data/channels_subs.json）"}
    client = channels_watch.WxChannelClient(base_url=api,
                                            token=asr_conf["api_token"])
    asr = channels_watch.get_asr(asr_conf)
    data_dir = os.path.join(BASE_DIR, "data")
    state = channels_watch.load_state(data_dir)
    result = channels_watch.poll_once(
        client, subs, asr=asr, state=state, data_dir=data_dir,
        with_comments=bool(c.get("comments", True)),
        comment_pages=int(c.get("comment_pages", 1)),
        max_new_per_sub=int(c.get("max_new_per_sub", 5)),
        downloader=None)          # ASR 前置下载需要视频文件，先不接
    if result.get("items"):
        channels_watch.append_items(result, data_dir)
        channels_watch.save_state(state, data_dir)
        # 2026-10-07 补：原来只 append_items 落 jsonl，**从没调 save_to_sa_news**
        # → sa_news 里 source='wx_channels' 恒为 0 行，前端「内容监控」看不到
        # 视频号内容，关联股票也写不进去。save_to_sa_news 已支持 commit=False，
        # 这里自己控制提交（get_conn 不带事务托管）。
        try:
            with get_conn() as conn:
                inserted = channels_watch.save_to_sa_news(conn, result["items"],
                                                          with_relations=True,
                                                          commit=False)
                conn.commit()
            result["sa_news_inserted"] = inserted
            if inserted:
                print(f"[channels] sa_news 新增 {inserted} 行", flush=True)
        except Exception as exc:
            # 写库失败不许丢已采到的内容（jsonl 已落盘、state 已存 → 下轮不重复）
            result["sa_news_error"] = str(exc)
            print(f"[channels] sa_news 写入失败（内容已落 jsonl）: {exc}", flush=True)
    result["asr_provider"] = asr.name
    return result


@app.get("/api/channels/subscriptions")
def channels_subscriptions():
    """列出/登记视频号订阅（订阅也可以直接写 config.yaml 或 json 文件）。"""
    subs = _channels_subs()
    return {"ok": True, "count": len(subs), "subscriptions": subs,
            "hint": "username 用 v2_ 开头的加密 ID，"
                    "可用 wx_channel 的 /api/channels/contact/search?keyword= 查"}


@app.post("/api/channels/subscriptions")
def channels_add_subscription(req: dict):
    """新增订阅博主。body: {"username": "v2_xxx", "name": "博主名", "codes": ["600xxx"]}"""
    user = str(req.get("username") or "").strip()
    if not user:
        return {"ok": False, "error": "缺少 username"}
    subs = channels_watch.load_subs()
    if any(s.get("username") == user for s in subs):
        return {"ok": True, "added": False, "reason": "已存在",
                "subscriptions": subs}
    subs.append({"username": user, "name": req.get("name") or user,
                 "enabled": True, "codes": req.get("codes") or []})
    channels_watch.save_subs(subs)
    return {"ok": True, "added": True, "subscriptions": subs}


@app.get("/api/channels/check")
def channels_check(days: int = 0):
    """立刻跑一轮视频号采集（不落库，只返回结果与文本）。"""
    try:
        r = _run_channels_once()
        if r.get("skipped"):
            return r
        return {"ok": True, **r, "text": channels_watch.render(r)}
    except channels_watch.WxChannelError as exc:
        return {"ok": False, "error": str(exc),
                "hint": "wx_channel 必须在装有 PC 微信的机器上以管理员权限运行，"
                        "且微信需打开视频号页面"}
    except Exception as exc:
        traceback.print_exc()
        return {"ok": False, "error": str(exc)}


def _channels_loop():
    """视频号监控守护线程：按 `interval_minutes` 轮询订阅博主。

    与 `_alerts_loop` 同一时刻启动（工作日 8:30 后首轮），之后按间隔跑。
    只推**有新内容**的轮次；接口不可用时降低频率并打印原因，不刷屏。
    """
    last_day = None
    last_poll = 0.0
    while True:
        try:
            now = datetime.now()
            c = _channels_conf()
            if c.get("enabled", False):
                interval = max(5, int(c.get("interval_minutes", 30))) * 60
                ah, am = _sched_time("alerts", "check_time")
                in_window = ((now.hour, now.minute) >= (ah, am)) and now.hour < 21
                if in_window and (time.time() - last_poll) >= interval:
                    last_poll = time.time()
                    r = _run_channels_once()
                    if r.get("skipped"):
                        print(f"[channels] 跳过: {r.get('reason')}", flush=True)
                    else:
                        n = len(r.get("items") or [])
                        if n:
                            last_day = now.date()
                            _notifier_notify_safe(
                                f"📺 视频号更新（{n} 条）",
                                channels_watch.render(r), event="wx_channels")
                            print(f"[channels] {n} 条新内容已推送", flush=True)
                        elif r.get("errors"):
                            print(f"[channels] 本轮无新增但有异常: "
                                  f"{r['errors'][:2]}", flush=True)
            time.sleep(300)
        except Exception as exc:
            print(f"[channels] loop error: {exc}", flush=True)
            time.sleep(300)


# ---------------- 分析技法学习（analysis_learn） ----------------

def _run_analysis_learn_once(limit_articles: int = 3, force: bool = False,
                             dry_run: bool = False) -> dict:
    """从 sa_mp_articles 挑文章 → LLM 萃取技法 → 落库。返回统计。

    为什么要 `force` / `dry_run`：
    - `force=True` 允许重抽已抽过的文章（抽取会重试、也会因换 prompt 需要重来）
    - `dry_run=True` **只打印会抽哪几篇，不调 LLM、不写库**。LTM 调用花钱，
      先看一眼筛选结果比先烧钱合理（AGENTS.md 第 0 条「先确认再动」）。

    长任务纪律（AGENTS.md）：每篇抽完立刻 commit，不攒到最后 —— 一篇失败
    不该让前几篇的 LLM 费用白花。
    """
    c = _analysis_learn_conf()
    if not c.get("enabled", True):
        return {"skipped": True, "reason": "analysis_learn.enabled=false"}
    min_chars = int(c.get("min_chars", analysis_learn.MIN_CHARS))
    mode = c.get("mode", "ai")
    if mode not in ("ai", "manual"):
        return {"skipped": True, "reason": f"未知 mode={mode}（只支持 ai|manual）"}

    # ---- 选候选文章：已抽过的排除（除非 force） ----
    with get_conn() as conn, conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        if not force:
            # 已经抽过技法的文章 id（**抽过的**，不是没抽过的）。
            # 写反的话：技法表为空时该集合 = 全部文章 id，
            # 于是「跳过已抽过的」会把每一篇都跳过 —— 实测 660 篇候选全被拦掉，
            # picked 恒为 0，而筛选本身其实有 42 篇合格（见 diag_funnel.py）。
            cur.execute(
                "SELECT DISTINCT source_article_id AS id "
                "FROM sa_analysis_techniques")
        else:
            cur.execute("SELECT NULL::bigint AS id WHERE false")
        done_ids = {r["id"] for r in cur.fetchall()}
        cur.execute(
            "SELECT id, title, url, mp_name, published_at, content_text "
            "FROM sa_mp_articles WHERE coalesce(content_text,'') <> '' "
            "ORDER BY published_at DESC NULLS LAST LIMIT 800")
        cands = cur.fetchall()

    picked = []
    for a in cands:
        if not force and a["id"] in done_ids:
            continue
        text = analysis_learn._flatten(a["content_text"])
        if len(text) < min_chars:
            continue
        if not analysis_learn.looks_like_analysis(a["title"] or "", text):
            continue
        picked.append(a)
        if len(picked) >= max(1, int(limit_articles)):
            break

    result = {"mode": mode, "candidates": len(cands),
              "picked": [{"id": a["id"], "title": (a["title"] or "")[:60],
                          "chars": len(a["content_text"] or "")} for a in picked],
              "extracted": 0, "active": 0, "pending": 0, "errors": []}
    if not picked:
        result["reason"] = "没有符合筛选条件的新文章"
        return result
    if dry_run:
        result["dry_run"] = True
        return result

    conf = llm_advisor.load_llm_conf()
    activate = float(c.get("activate_score", 7.0))
    for a in picked:
        text = analysis_learn._flatten(a["content_text"])
        body = text[:analysis_learn.MAX_CHARS]
        user = analysis_learn.EXTRACT_USER.format(
            title=a["title"] or "(无标题)", mp_name=a["mp_name"] or "",
            published_at=str(a["published_at"] or ""), body=body)
        try:
            raw = llm_advisor.ask(analysis_learn.EXTRACT_SYSTEM, user, conf=conf,
                                task="fast",
                                  thinking=True)
        except Exception as exc:
            result["errors"].append(f"id={a['id']} LLM 失败: {exc}")
            continue
        techs = analysis_learn.parse_techniques(raw)
        if not techs:
            result["errors"].append(
                f"id={a['id']} 抽取到 0 条（可能全是无依据的，已按纪律丢弃）")
            continue
        # 每篇一个事务：立刻 commit，崩了也不丢前面的
        try:
            with get_conn() as conn, conn.cursor() as cur:
                n = analysis_learn.upsert_techniques(
                    cur, int(a["id"]), a["url"] or "", a["title"] or "",
                    techs, mode=mode, auto_activate_score=activate)
                conn.commit()
            result["extracted"] += n
            n_act = sum(1 for t in techs
                        if mode == "ai" and t["score"] >= activate)
            result["active"] += n_act
            result["pending"] += n - n_act
            print(f"[anal_tech] id={a['id']} 抽 {n} 条"
                  f"（active {n_act} / pending {n - n_act}）", flush=True)
        except Exception as exc:
            result["errors"].append(f"id={a['id']} 写库失败: {exc}")
    return result


@app.get("/api/analysis/techniques")
def analysis_techniques(status: str = "", limit: int = 200):
    """列出学到的技法（人工审核界面用的数据源）。

    `status` 空 = 全部。每条都带 `evidence`（原文依据）与来源文章标题 ——
    审核时必须能一眼看出「这条是文章说的，还是模型编的」。
    """
    sql = ("SELECT id, source_article_id, source_title, source_url, name, "
           "       category, rule, indicators, evidence, status, score, "
           "       mode, hits, learned_at, reviewed_at, review_note, "
           "       COALESCE(NULLIF(applicable,''),'[]') AS applicable "
           "FROM sa_analysis_techniques")
    args: tuple = ()
    if status:
        sql += " WHERE status = %s"
        args = (status,)
    sql += " ORDER BY score DESC, learned_at DESC LIMIT %s"
    args = args + (max(1, min(500, int(limit))),)
    with get_conn() as conn, conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, args)
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT status, count(*) AS n FROM sa_analysis_techniques "
                    "GROUP BY status")
        stats = {r["status"]: r["n"] for r in cur.fetchall()}
    return {"ok": True, "count": len(rows), "stats": stats, "techniques": rows}


@app.post("/api/analysis/techniques/review")
def analysis_technique_review(payload: dict = None):
    """人工审核：改单条 status（active/pending/rejected）+ 备注。

    这就是「人工审核」与「AI 自进化」的**唯一分界点**：
    两种模式的抽取产物都落同一张表，审核动作也只有一个 —— 改 status。
    所以 AI 学歪时人一条请求就能止损，不需要改代码、不需要重启。
    """
    payload = payload or {}
    tid = payload.get("id")
    status = (payload.get("status") or "").strip()
    note = str(payload.get("note") or "")[:500]
    if not tid:
        return {"ok": False, "error": "缺少 id"}
    if status not in ("active", "pending", "rejected"):
        return {"ok": False, "error": "status 只支持 active/pending/rejected"}
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE sa_analysis_techniques "
            "SET status = %s, review_note = %s, reviewed_at = now(), "
            "    mode = CASE WHEN %s = '' THEN mode ELSE 'manual' END "
            "WHERE id = %s RETURNING id, name, status",
            (status, note, payload.get("mode") or "", tid))
        row = cur.fetchone()
        conn.commit()
    if not row:
        return {"ok": False, "error": f"id={tid} 不存在"}
    return {"ok": True, "id": row[0], "name": row[1], "status": row[2]}


@app.post("/api/analysis/learn")
def analysis_learn_run(payload: dict = None):
    """手动触发一轮萃取。默认 `dry_run=true` —— 只看会抽哪几篇，不花钱。

    真要花钱必须显式传 `{"dry_run": false, "articles": N}`。
    这个默认值是刻意的：LLM 调用花钱，而「先看看筛选对不对」不需要花。
    """
    payload = payload or {}
    dry = payload.get("dry_run", True)
    try:
        return _run_analysis_learn_once(
            limit_articles=int(payload.get("articles") or 3),
            force=bool(payload.get("force")),
            dry_run=bool(dry))
    except Exception as exc:
        traceback.print_exc()
        return {"ok": False, "error": str(exc)}


@app.get("/api/analysis/config")
def analysis_conf_get():
    """返回当前模式（供前端显示开关状态）。改配置走 /api/config 系列。"""
    c = _analysis_learn_conf()
    return {"ok": True, "enabled": c.get("enabled", True), "mode": c.get("mode", "ai"),
            "activate_score": c.get("activate_score", 7.0),
            "limit": c.get("limit", 12), "max_chars": c.get("max_chars", 2600)}


@app.post("/api/analysis/config")
def analysis_conf_set(payload: dict = None):
    """切换模式（ai 自进化 / manual 人工审核）。

    只改这个字段，**不动已生效的技法** —— 审核粒度是单条，
    切到 manual 不该把已经 active 的全部打回 pending（那是破坏性动作）。
    """
    payload = payload or {}
    mode = (payload.get("mode") or "").strip()
    if mode not in ("ai", "manual"):
        return {"ok": False, "error": "mode 只支持 ai|manual"}
    enabled = payload.get("enabled")
    path = CONFIG_FILE
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        sec = data.get("analysis_learn") or {}
        sec["mode"] = mode
        if enabled is not None:
            sec["enabled"] = bool(enabled)
        data["analysis_learn"] = sec
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
            encoding="utf-8")
    except Exception as exc:
        return {"ok": False, "error": f"写配置失败: {exc}"}
    return {"ok": True, "mode": mode,
            "enabled": (enabled if enabled is not None else _analysis_learn_conf().get("enabled", True))}


@app.get("/api/analysis/injection")
def analysis_injection_preview():
    """预览当前会注入到 prompt 的技法原文（调试/核对用）。"""
    c = _analysis_learn_conf()
    with get_conn() as conn, conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        block = _anal_tech_block(cur, c, bump_hits=False)
        cur.execute("SELECT count(*) AS n FROM sa_analysis_techniques "
                    "WHERE status='active'")
        active = cur.fetchone()["n"]
    return {"ok": True, "active_count": active, "chars": len(block),
            "block": block}


@app.get("/api/analysis/judge/config")
def analysis_judge_config():
    """当前技法裁判用的是**哪一套判据**（可观测，别猜）。

    判据 prompt 是可插拔的：改 `config.yaml` 的 `analysis_learn.judge_prompt_file`、
    设环境变量 `SA_JUDGE_PROMPT_FILE`，或往
    `stock-advisor/skills/technique_judge/{JUDGE,SKILL}.md` 丢一个文件即可，
    **不用改代码**。这个端点就是为了让「换没换成功」一眼可见。
    """
    import technique_judge as TJ
    c = _analysis_learn_conf() or {}
    prompt, source = TJ.load_judge_prompt(
        explicit_path=str(c.get("judge_prompt_file") or ""))
    return {"ok": True, "prompt_source": source,
            "prompt_chars": len(prompt),
            "is_builtin": prompt == TJ.DEFAULT_JUDGE_PROMPT,
            "skill_candidates": [str(TJ.BASE_DIR / r) for r in TJ.SKILL_CANDIDATES],
            "verdicts": list(TJ.VERDICTS),
            "verdict_label": TJ.VERDICT_LABEL}


@app.get("/api/analysis/judge/duplicates")
def analysis_judge_duplicates(limit: int = 200):
    """**不烧 LLM** 的跨篇重复检测（difflib 比 rule 归一化后的字面相似度）。

    补 `UNIQUE (source_article_id, name)` 防不住的洞：同一篇里的重名挡住了，
    **跨篇文章抽出的同一套技法**挡不住。
    """
    import technique_judge as TJ
    with get_conn() as conn, conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        rows = TJ.fetch_for_judge(cur, limit=limit)
        dups = TJ.find_duplicates(cur)
    return {"ok": True, "scanned": len(rows), "count": len(dups),
            "duplicates": dups}


@app.post("/api/analysis/judge")
def analysis_judge_run(payload: dict = None):
    """跑一轮技法质量审计（判断「抽出来的技法到底有没有用」）。

    `dry_run` 默认 **true** —— 判据要花钱调 LLM，与 `/api/analysis/learn`
    同一个默认值纪律。要真写进 `review_note` 必须显式 `dry_run=false`。

    **本端点绝不改 `status`**：判定只落 `review_note`（前缀 `judge:`），
    生效与否仍然由人在「分析技法」页点。这条人工兜底纪律不破。
    """
    import technique_judge as TJ
    payload = payload or {}
    dry_run = bool(payload.get("dry_run", True))
    statuses = payload.get("statuses") or ["active", "pending"]
    batch = int(payload.get("batch", TJ.DEFAULT_BATCH))
    max_items = int(payload.get("max_items", TJ.DEFAULT_MAX_ITEMS))
    c = _analysis_learn_conf() or {}
    if not c.get("enabled", True):
        return {"ok": True, "skipped": True, "reason": "analysis_learn.enabled=false"}

    # ⚠️ 判据路径与 LLM 配置是两个键。混在一起会让 ask() 抛
    #    KeyError: 'api_key'（2026-10-08 踩过，只在真调 LLM 时才暴露）。
    deps = {"get_conn": get_conn,
            "conf": llm_advisor.load_llm_conf(),
            "judge_prompt_file": c.get("judge_prompt_file")}
    res = TJ.run_judge(deps, statuses=tuple(statuses), batch=batch,
                       max_items=max_items, dry_run=dry_run)
    res["suggest_reject"] = TJ.suggest_rejections(res.get("items") or [])
    return res


def _analysis_learn_loop():
    """守护线程：定期从新文章里萃取技法。

    频率由 `loop_interval_minutes` 控制（默认 12h）。**不推送通知** ——
    技法学习的产出是「悄悄变好的分析质量」，不是事件；推通知只会变成噪音。
    审核/生效的结果在网页「分析技法」页看。
    """
    while True:
        try:
            time.sleep(120)          # 等启动期（init_db + 其它守护线程）过去
            c = _analysis_learn_conf()
            if not c.get("enabled", True) or not c.get("auto_loop", True):
                time.sleep(600)
                continue
            interval = max(60, int(c.get("loop_interval_minutes", 720))) * 60
            while True:
                try:
                    r = _run_analysis_learn_once(limit_articles=3)
                    if r.get("picked"):
                        print(f"[anal_tech] 守护轮次: 抽 {r.get('extracted', 0)} 条 "
                              f"(active {r.get('active', 0)})", flush=True)
                except Exception as exc:
                    print(f"[anal_tech] loop run error: {exc}", flush=True)
                time.sleep(interval)
        except Exception as exc:
            print(f"[anal_tech] loop error: {exc}", flush=True)
            time.sleep(600)


@app.get("/api/supply-events/calendar")
def supply_events_calendar(days: int = 30):
    """全市场供给冲击日历：未来 N 天的解禁/增发 + 近 N 天减持回顾 + 潮度评级。

    潮度用**历史分位数**判定，不是绝对值：
    - 单日评级 vs 历史每日解禁市值分布
    - 窗口合计评级 vs 历史同长度滚动窗口分布
    （拿 30 天合计去比单日 p90 会永远判「强潮」= 永远报警，已修）
    """
    try:
        snap = supply_events.collect(days=max(1, min(days, 120)))
        supply_events.append_snapshot(snap)
        return {"ok": True, "snapshot": snap, "text": supply_events.render(snap)}
    except Exception as exc:
        traceback.print_exc()
        return {"ok": False, "error": str(exc)}


@app.get("/api/global-markets/snapshot")
def global_markets_snapshot(days: int = 30):
    """美日韩 + 港股 + A股 相对强弱，含「港资抽离」信号。

    日经/KOSPI 走 101 `/global-index`（东财 100.N225 / 100.KS11，带 f124
    报价时间），101 失败才降级本机；新浪 int_nikkei 已失真约 25%，停用。
    两地休市不同步时不做跨市场信号；日韩无历史日K，只算当日涨跌。
    A股/港股有 5 日/20 日。
    """
    try:
        r = global_markets.check_once(days=max(5, min(days, 60)))
        global_markets.append_snapshot(r)
        return {"ok": True, "snapshot": r,
                "text": global_markets.render(r["spot"], r["hist"])}
    except Exception as exc:
        traceback.print_exc()
        return {"ok": False, "error": str(exc)}


def _global_early_brief() -> list[str]:
    """盘前 8:00–9:30 的日韩领先参考；窗口外返回空（不污染盘后/手动简报）。

    日韩 9:00 当地 = 北京 8:00，A 股 9:30 开盘时已连续交易 1.5 小时。
    取数失败只写一行说明，不编造点位；休市/非当日会在文本里标出。
    """
    now = datetime.now()
    if not (8 <= now.hour < 9 or (now.hour == 9 and now.minute <= 30)):
        return []
    try:
        r = global_markets.check_once(days=30)
        global_markets.append_snapshot(r)
        return global_markets.render_early_session(r["spot"])
    except Exception as exc:
        return [f"【日韩早盘领先参考】取数失败：{str(exc)[:120]}"]


# ---------------- 做T引擎健康状态 + 看门狗（2026-12-15 用户事故修复） ----------------
# 背景：2026-12-15 上午做T引擎整整两个交易时段**一条判定都没跑**，用户没收到任何智谱提醒。
# 根因：凌晨那批「筹码/风险规则」补丁只更新了 app.py、没同步 t_trading.py：容器里 app.py 调
# t_trading.advisory(..., risk=..., risk_ctx=...) 而 t_trading.advisory 没这两个参数 →
# 每轮 TypeError → 循环只往 stdout 打一行，**微信一个字都没有**。静默失效 = 用户直接亏钱。
#
# 对策（三层）：
# 1. 每轮异常立刻推微信（同一错误 30 分钟内只推一次）；
# 2. 看门狗：交易时段内 20 分钟没有成功轮次 → 推「做T引擎未运行」；
# 3. 启动自检：跨模块调用签名对不上 → 启动即推 loud 告警。
_T_ADV_STATE: dict = {
    "last_ok": 0.0,        # 最近一次**成功**判定的时间戳（time.time()）
    "started_at": time.time(),
    "last_err": "",
    "err_count": 0,
    "err_at": 0.0,
    "rounds": 0,
    "alerted_at": 0.0,     # 上次告警时间（去重）
    "alert_sig": "",
    "watch_alerted_at": 0.0,
    # 本次交易时段的起点（看门狗计时基准，见 _t_adv_watchdog 的注释）
    "session_at": 0.0,
}


def _t_adv_alarm(title: str, body: str, sig: str, *, cooldown: int = 1800) -> None:
    """做T引擎异常/停摆告警。**同一条错误 30 分钟内只推一次**（否则刷屏=没报警）。"""
    now = time.time()
    if (sig and _T_ADV_STATE.get("alert_sig") == sig
            and now - float(_T_ADV_STATE.get("alerted_at") or 0) < cooldown):
        return
    _T_ADV_STATE["alert_sig"] = sig or title
    _T_ADV_STATE["alerted_at"] = now
    print(f"[t-adv] 告警: {title} {body}", flush=True)
    _notifier_notify_safe(title, body, event="t_advisory")


def _t_adv_watchdog() -> None:
    """做T引擎看门狗：交易时段内引擎不跑就喊人。**只报警、绝不做任何交易动作。**"""
    while True:
        try:
            now = datetime.now()
            hm = now.hour * 60 + now.minute
            in_session = ((9 * 60 + 30 <= hm <= 11 * 60 + 35)
                          or (13 * 60 <= hm <= 15 * 60 + 20))
            if in_session:
                try:
                    _td = holiday_calendar.is_trading_day(now.date())
                    in_session = paper_trading.calendar_gate(_td, allow_when_unknown=True)
                except Exception:
                    in_session = False
            last_ok = float(_T_ADV_STATE.get("last_ok") or 0)
            stale = bool(last_ok) and (time.time() - last_ok) > 20 * 60
            # ⚠️ 「从未跑过一轮」必须**从本交易时段开始算**，不能从进程启动算。
            # 2026-12-28 实测踩坑：容器 05:19（盘前）重启，进程启动时间比
            # 开盘早 4 小时 ⇒ 09:30 开盘瞬间 `now - started` 已远超 10 分钟，
            # 而开盘前本来就不该有成功轮次（last_ok 必然是 0）⇒ **必报假警**：
            # 「做T引擎未运行 —— 进程启动后从未成功跑过一轮」。
            # 引擎其实好好的，09:35 起每轮都出 32 条判定 —— 这是**假警报**，
            # 而假警报的真正代价是让人习惯性忽略它，真停摆时反而没人看。
            # 口径：**进入交易时段**才起表；出时段清零（下次开盘重新计时）。
            _sess = float(_T_ADV_STATE.get("session_at") or 0)
            if in_session:
                if not _sess:
                    _T_ADV_STATE["session_at"] = time.time()
            elif _sess:
                _T_ADV_STATE["session_at"] = 0.0
            _sess = float(_T_ADV_STATE.get("session_at") or 0)
            never = bool(not last_ok and _sess and (time.time() - _sess) > 10 * 60)
            if in_session and (stale or never):
                _t_adv_alarm(
                    "做T引擎未运行",
                    "实盘做T建议线程在交易时段内%s。"
                    % ("超过 20 分钟没有成功判定" if stale
                       else "进程启动后从未成功跑过一轮")
                    + "这意味着你可能正在错过做T窗口（2026-12-15 上午就因此没提醒智谱）。"
                      "请查 101 上 stock-advisor 容器日志的 [t-adv] 段。",
                    "watchdog:%s" % ("stale" if stale else "never"),
                    cooldown=1800)
            time.sleep(60)
        except Exception as exc:      # noqa: BLE001
            print(f"[t-adv] watchdog error: {exc}", flush=True)
            time.sleep(60)


def _selfcheck_engine_contracts() -> list[str]:
    """启动自检：跨模块调用的签名必须对得上。

    2026-12-15 事故：容器里 app.py 是新版、t_trading.py 是旧版，
    t_trading.advisory(..., risk=...) 直接 TypeError，做T引擎死了一上午；
    另一个是 paper_trading.check_stop_loss(..., anchor_code=...)。
    这类「半补丁」部署在**启动时**就能查出来 —— 不必等到盘中漏了信号才知道。
    """
    import ast
    import inspect
    problems: list[str] = []
    targets = {
        "check_stop_loss": (paper_trading.check_stop_loss, "paper_trading"),
        "advisory": (t_trading.advisory, "t_trading"),
    }
    try:
        with open(__file__, encoding="utf-8") as f:
            tree = ast.parse(f.read())
    except Exception as exc:
        return ["app.py 源码读取失败，无法自检: %s" % exc]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name)):
            continue
        if fn.value.id not in ("paper_trading", "t_trading"):
            continue
        if fn.attr not in targets:
            continue
        real, mod = targets[fn.attr]
        try:
            params = inspect.signature(real).parameters
        except Exception as exc:
            problems.append("%s.%s 签名读取失败: %s" % (mod, fn.attr, exc))
            continue
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        for kw in node.keywords:
            if kw.arg is None or kw.arg in params or has_varkw:
                continue
            problems.append("%s.%s 不接受参数 %s（app.py 第 %d 行调用）"
                            % (mod, fn.attr, kw.arg, node.lineno))
    return problems


# ---------------- 上线自检 + 部署门禁（2026-12-15） ----------------
# 自检模块在 selfcheck.py（纯计算，**不 import app** —— app 一 import 就连库建表，
# 耗时 80 秒起；部署门禁的 fallback 还要在容器外单独跑它）。app 这边只做三件事：
#   1) 建表（sa_selfcheck_runs，见 init_db）+ 注入依赖；
#   2) 开两个端点：GET /api/selfcheck（看最近一次）、POST /api/selfcheck/run（立刻跑一次）；
#   3) 起一个守护线程，周期跑自检并落库，**有 blocker 就推微信**（只推不重启）。
#
# 为什么两样都要：**自检是「上线后发现问题」，门禁是「上线前就不让上」**。
# 2026-12-15 那次做T引擎死了一上午，只有事后自检是来不及的 —— 必须有门禁在
# 部署那一刻就把「app.py 调了、t_trading.py 没调」的半补丁挡下来并自动回滚。
def _selfcheck_deps() -> dict:
    """自检模块的依赖注入。

    ⚠️ 这里只注入「自检需要的东西」，**不 import app**（selfcheck.py 必须能
    在容器外独立跑：deploy_gate.py 的 fallback 就是 docker exec 跑它）。
    """
    conf: dict = {}
    try:
        import yaml
        conf = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    except Exception:                  # noqa: BLE001
        conf = {}
    deps = {
        "get_conn": get_conn,
        "conf": conf,
        # 容器内自己探自己：8686 是容器里的端口（宿主的 18686 才是对外那个）
        "base_url": "http://127.0.0.1:8686",
        "role": _INSTANCE_ROLE,
        "is_trading_day": lambda d: bool(holiday_calendar.is_trading_day(d)),
        "daemon_names_started": getattr(sys, "sa_started_daemons", None) or set(),
    }
    # 微信会话状态：直接把 notifier 的模块级字典给自检（自检**只读状态**，
    # 绝不为自检发一条真消息去打扰用户）。
    try:
        import notifier as _notifier_mod
        deps["notifier_module"] = _notifier_mod
    except Exception:                  # noqa: BLE001
        pass
    return deps


@app.get("/api/selfcheck")
def selfcheck_status():
    """最近一次自检结果（从 sa_selfcheck_runs 读）。没有就返回空结构。

    **不假装有数据** —— 没跑过就是 status=none，别让页面显示一片绿。
    """
    try:
        return selfcheck.latest(_selfcheck_deps())
    except Exception as exc:           # noqa: BLE001
        return {"status": "error", "error": "%s: %s" % (type(exc).__name__, exc),
                "results": [], "blockers": [], "actions": [], "ok": 0,
                "warn": 0, "fail": 0, "na": 0, "at": "", "trigger": ""}


@app.post("/api/selfcheck/run")
def selfcheck_run(body: dict | None = None):
    """立刻跑一次全量自检并落库，返回完整结果。

    部署门禁（deploy_gate.py，跑在 101 宿主机上）上线后打的就是这个端点：
    **有 blocker → 自动回滚**；只有 actions（要用户操作，比如微信会话断了）
    → 打印醒目警告 + 退出码 0（不能因为「让用户在微信里发条消息」就把一次
    好部署回滚掉）。
    """
    deps = _selfcheck_deps()
    res = selfcheck.run_all(deps)
    selfcheck.persist(deps, res, trigger="api")
    return res


def _selfcheck_loop():
    """自检守护线程：周期跑全量自检 → 落库 → **有 blocker 推微信**。

    间隔读 config 顶层 selfcheck 段的 interval_minutes（默认 30 分钟）。
    推送去重靠「blocker 集合的签名」：集合没变就不重复喊 —— 否则同一个
    故障每 30 分钟喊一次，等于没报警。
    """
    last_sig = ""
    # 启动预热：DB 表刚建好、行情还没热、第一个做T周期还没跑完，
    # 这时候立刻自检容易把「还没开始」误判成「坏了」（假 blocker）。
    time.sleep(180)
    while True:
        try:
            try:
                iv = int((_conf_section("selfcheck") or {}).get("interval_minutes") or 30)
            except Exception:          # noqa: BLE001
                iv = 30
            iv = max(5, min(1440, iv))
        except Exception:              # noqa: BLE001
            iv = 30
        try:
            deps = _selfcheck_deps()
            res = selfcheck.run_all(deps)
            selfcheck.persist(deps, res, trigger="loop")
            blockers = list(res.get("blockers") or [])
            sig = "|".join(sorted(blockers))
            if blockers and sig != last_sig:
                lines = []
                for r in res.get("results") or []:
                    if r.get("name") in blockers:
                        lines.append("· %s：%s" % (r.get("name"), r.get("detail")))
                        if r.get("fix"):
                            lines.append("  → " + str(r.get("fix")))
                _notifier_notify_safe(
                    "上线自检发现 blocker",
                    "以下检查项不通过：\n" + "\n".join(lines)
                    + "\n\n详情：GET /api/selfcheck（或容器日志 [selfcheck]）。",
                    event="t_advisory")
                last_sig = sig
            elif not blockers:
                last_sig = ""
        except Exception as exc:       # noqa: BLE001
            print(f"[selfcheck] 自检循环异常: {exc}", flush=True)
        time.sleep(iv * 60)


def _t_advisory_loop():
    """实盘做T建议守护线程：**只读、只通知、绝不下单**。

    为什么要有这个线程（2026-10-11）：`/api/t/advisory` 原来只在页面打开时算
    一次。而做T抓的是**瞬时价差** —— 10:30 刚够门槛的那 10 分钟，如果你没在看
    页面，这个机会就没了。实测 00136 这类港股 2 分钟内就能走完一个门槛。

    两条纪律：
    1. **不成交**。本线程只调 `t_trading.advisory`（纯读），实盘操作永远由
       本人手动执行。这不是「还没接券商」，是刻意的 —— 建议与执行分离。
    2. **只在信号集合变化时推**。连续跑时每轮都会重算一遍，若每轮都推同样的
       内容 = 噪音，噪音等于没报警。所以记上一次的「可执行代码集合」，集合
       没变就不推 —— 这是连续跑唯一的防刷屏屏障（2026-11-11 起不再靠 sleep
       限流，上一轮跑完立刻接下一轮）。
    """
    last_sig: set = set()
    while True:
        try:
            conf = _conf_section("paper") or {}
            tc = conf.get("t_trading") or {}
            # 开关/间隔走**通用的** `intervals` 表（DEFAULT_INTERVALS / SCH_INTERVALS
            # 那一套），所以「⚙️ 调度」页里是自动出现的复选框，不用专用 UI。
            # ⚠️ 调度页读写的都是**顶层** `t_adv:` 段（_load_schedule_conf 对每个
            # DEFAULT_INTERVALS 键取 `_conf_section(键名)`，schedule_update 写
            # `set_section_key(CONFIG_FILE, 键名, ...)`）。原来这里读的是
            # `paper.intervals.t_adv` —— 那个键没有任何写入口，于是「在调度页勾选
            # 实盘做T建议」永远不会启动本线程（2026-10-22 修）。
            #
            # ⚠️ 也**不再要求 `paper.t_trading.enabled`**：那个开关管的是
            # **模拟盘**做 T 成交（`_paper_run_cycle` → `t_trading.scan_once`），
            # 与实盘建议无关。实盘建议本线程只读、绝不下单（见 docstring），
            # 用它当闸门会让「为了开实盘建议而顺带开启模拟盘做T成交」——
            # 那是另一件事，不该被这条链路连带改变。
            # 趋势减仓 / 硬止损建议仍由 `paper.t_trading.trend_reduce.enabled` 管。
            iv_conf = _conf_section("t_adv")
            # 缺省即开（2026-10-27 用户要求默认开启）。本线程只读、绝不下单；
            # 用户在调度页取消勾选会显式写入 enabled: false，那时才停。
            if not iv_conf.get("enabled", True):
                time.sleep(300)
                continue
            now = datetime.now()
            _td = holiday_calendar.is_trading_day(now.date())
            # 交易日闸门用 `is_trading_day()` 而不是 `is_trading()`：
            # 日历不可用时折叠成「周一~周五」会把**节假日**当成交易日，
            # 于是拿休市日的陈旧价判方向（见 AGENTS.md 2026-10-04 那条）。
            if not paper_trading.calendar_gate(_td, allow_when_unknown=False):
                time.sleep(300)
                continue
            hm = now.hour * 60 + now.minute
            # A股 09:30-11:30 / 13:00-15:00；港股多半小时，统��放到 15:20
            if not ((9 * 60 + 30 <= hm <= 11 * 60 + 35)
                    or (13 * 60 <= hm <= 15 * 60 + 20)):
                time.sleep(300)
                continue
            iv = max(5, int(iv_conf.get("interval_minutes") or 15))
            deps = _paper_deps(conf)
            # `first_date` 必须一起传：趋势减仓要从**建仓日**开始回放，
            # 缺了它会把建仓前的下跌也算成「我该减仓」。
            positions = {h["code"]: {"name": h.get("name", ""),
                                     "shares": int(h.get("net_shares") or 0),
                                     "cost": h.get("avg_cost"),
                                     "first_date": h.get("first_date")}
                         for h in (_derive_holdings() or [])
                         if int(h.get("net_shares") or 0) > 0}
            if not positions:
                last_sig = set()
                # 早退分支**必须退避**：主路径已经连续跑，这里若也 0 sleep 就是
                # busy loop —— 空仓时也会持续空转 CPU、反复读配置与持仓表。
                # `interval_minutes` 因此保留，语义从「轮次间隔」变成「早退重试间隔」。
                time.sleep(iv * 60)
                continue
            res = t_trading.advisory(deps, tc, positions,
                                          risk=_risk_conf(),
                                          risk_ctx=_risk_ctx(need_fx=True))
            if res.get("error"):
                print(f"[t-adv] 判定失败: {res['error']}", flush=True)
                # 同空仓分支：判定失败要退避，不能立刻重试 —— 失败多半是 101 行情
                # 或配置问题，连续重试只会把上游打得更惨。
                time.sleep(iv * 60)
                continue
            # 成功判定一轮 —— 看门狗靠这个时间戳判断引擎还活着
            _T_ADV_STATE["last_ok"] = time.time()
            _T_ADV_STATE["rounds"] = int(_T_ADV_STATE.get("rounds") or 0) + 1
            # 全量判断落库（含 hold/不做的）——「为什么其他股票不适合做T」
            # 也要可回看（2026-10-18 用户要求）。失败在 persist 内部吞掉，
            # 不影响推送主流程。
            _nlog = t_trading.persist_advisory(deps, res, "bg", tc)
            if _nlog:
                print(f"[t-adv] 判断落库 {_nlog} 条", flush=True)
            # 大跌降本：推送去重**不靠进程内存** —— 重启就清零，会一股脑
            # 重推 27 条（2026-11-06 实测）。改用已落库的判断记录：
            # 里面有 (code, level) 就视为已提示过，跳过。失败静默回退；
            # 宁可漏推，也不要重启后把同一批再推一遍。
            #
            # ⚠️ 下面那个时间窗**只用来排除「本轮自己刚写的行」**，不是去重范围：
            # 30 秒前落库的一律算历史（含几天前的），照样参与去重。原来写的是
            # `2 minutes` —— 那是「15 分钟一轮」时拍的值；2026-11-11 改成连续跑后，
            # 轮次间隔可能只有几十秒，2 分钟的窗口会把**上一轮刚写的行**也排除掉，
            # 于是 `seen_today` 漏掉它、大跌降本每轮重推一遍。
            drop_lines = []
            seen_today = set()
            load_ok = True
            try:
                with get_conn() as conn, conn.cursor() as cur:
                    cur.execute("""SELECT code, detail->'big_drop'->'tiers_crossed'
                                     FROM sa_t_advisory_log
                                     WHERE created_at < now() - interval '30 seconds'
                                       AND detail @> '{"big_drop": {"triggered": true}}'::jsonb""")
                    for _code, _tr in (cur.fetchall() or []):
                        for _lv in (_tr or []):
                            seen_today.add((_code, float(_lv)))
            except Exception as exc:  # noqa: BLE001
                print(f"[t-adv] 大跌降本去重读取失败（今天不再推大跌降本）: {exc}", flush=True)
                load_ok = False
            if load_ok:
                for i in (res.get("items") or []):
                    bd = i.get("big_drop") or {}
                    if not bd.get("triggered") or bd.get("skip_reason"):
                        continue
                    crossed = [(i["code"], lv) for lv in bd.get("tiers_crossed") or []]
                    fresh = [c for c in crossed if c not in seen_today]
                    if not fresh:
                        continue
                    _dd = float(bd.get("drawdown_pct") or 0)
                    if bd.get("add_shares"):
                        drop_lines.append(
                            f"💧 大跌降本 {i['code']} {i.get('name','')}：浮亏 {_dd:.2f}%，"
                            f"建议加仓 {bd.get('add_shares')} 股，加完成本 {bd.get('new_avg_cost')}"
                            f"（只给建议，手动下单）")
            if drop_lines:
                _notifier_notify_safe(
                    "💧 实盘大跌降本建议", "\n".join(drop_lines[:8]),
                    event="t_advisory")
                print(f"[t-adv] 大跌降本提示推送 {len(drop_lines)} 条", flush=True)
            # 趋势动作（hard_stop / trend_reduce）也是**要你手动下单**的建议，
            # 所以一起推。判据必须带 `shares_suggest > 0` —— 趋势状态可以在
            # 「深亏提示（trend_wait）」或「机动仓不足一手」时给不出股数，
            # 那种行推出去只会造成「看到提醒却不知道卖多少」。
            acts = []
            for i in (res.get("items") or []):
                if i.get("action") not in t_trading.ACT_ACTIONS:
                    continue
                try:
                    _n = int(i.get("shares_suggest") or 0)
                except (TypeError, ValueError):
                    _n = 0
                if _n > 0:
                    acts.append(i)
            # 信号集合要带上**动作**：同一只票从「高抛」变成「趋势减仓」也得推
            # 一次 —— 两者操作完全不同（一个要接回，一个不接回），只看代码
            # 会把它当成「没变化」静默掉。
            sig = {(i["code"], i.get("action")) for i in acts}
            # 🔴 2026-12-30：查今天是否已经给过「接回」建议 —— 用来识别
            # **跨轮次的方向矛盾**（早上让接回、上午又让卖 = 高买低卖）。
            # 实测 02513：09:35 接回 @404、10:44 提前抛卖 @380.2，两条方向
            # 相反的建议同时存在，用户照做就是亏钱。
            _buy_today = set()
            if sig:
                try:
                    with get_conn() as conn, conn.cursor() as cur:
                        cur.execute("""SELECT DISTINCT code FROM sa_t_advisory_log
                                       WHERE trade_date = current_date
                                         AND action = 't_buy'""")
                        _buy_today = {r[0] for r in (cur.fetchall() or [])}
                except Exception as exc:  # noqa: BLE001
                    print(f"[t-adv] 查当日接回记录失败（忽略矛盾提示）: {exc}",
                          flush=True)
            if sig and sig != last_sig:
                lines = []
                for i in acts[:8]:
                    tk = i.get("ticket") or {}
                    act = i.get("action")
                    _contra = ""
                    if (act in ("t_early_sell", "t_sell", "trend_reduce",
                                "spike_reduce")
                            and i["code"] in _buy_today):
                        _contra = ("｜⚠ 今天已经给过「接回」建议，这条与它方向相反"
                                   "（先接回又让你卖 = 高买低卖）")
                    if act in t_trading.EARLY_ACTIONS:
                        # 提前抛/反T（2026-12-17）：卖出腿 + 接回腿 + 到期，
                        # 一次说全 —— 只给建议，下单由本人手动做。
                        _e = tk.get("early") or {}
                        _bb = tk.get("buy_back") or {}
                        if act == "t_early_sell":
                            lines.append(
                                "⏳ 提前抛 %s %s %s 卖 %s 股"
                                "｜跌到 %s 接回（须确认止跌）"
                                "｜净赚约 %s 元｜%s 前没跌到位就到期认账"
                                % (i["code"], i.get("name", ""),
                                   (tk.get("sell") or {}).get("price"),
                                   (tk.get("sell") or {}).get("shares"),
                                   _bb.get("price"), tk.get("net"),
                                   _e.get("deadline")) + _contra)
                        elif act == "t_early_buy":
                            lines.append(
                                "🧲 接回 %s %s %s 买 %s 股"
                                "｜已到接回位且确认止跌，这笔做T结清"
                                % (i["code"], i.get("name", ""),
                                   _bb.get("price"), tk.get("shares")))
                        elif act == "t_early_expire":
                            lines.append(
                                "⌛ 提前抛到期 %s %s｜没跌到位："
                                "追回或认作减仓（二选一）"
                                % (i["code"], i.get("name", "")))
                        else:
                            lines.append(
                                "🛫 提前抛卖飞 %s %s｜现价已高于卖出价 %s："
                                "追回 %s 股，或认作减仓"
                                % (i["code"], i.get("name", ""), tk.get("price"),
                                   i.get("shares_suggest")))
                        continue
                    if act in t_trading.TREND_ACTIONS:
                        sl = tk.get("sell") or {}
                        pnl_txt = ""
                        try:
                            pnl_txt = "｜浮盈亏 %+.2f%%" % float(i.get("pnl_pct"))
                        except (TypeError, ValueError):
                            pnl_txt = ""
                        mark = "🛑 止损" if act == "hard_stop" else "📉 趋势减仓"
                        lines.append(
                            f"{mark} {i['code']} {i.get('name','')} "
                            f"{sl.get('price')} 卖 {sl.get('shares')} 股"
                            f"{pnl_txt}｜只卖不买回，仓位永久降低" + _contra)
                        continue
                    b = tk.get("buy_back") or {}
                    if act == "t_fly":
                        # 卖飞提醒（2026-12-11）：卖完它反而涨了 —— 提醒追回参考价，
                        # 但**不下单建议**，买不买他自己定。
                        lines.append(
                            "🛫 卖飞 %s %s 现价 %s 已高于你的卖出价 %s（%s 股）"
                            "｜追回价 %s｜追不追你自己定"
                            % (i["code"], i.get("name", ""), i.get("price"),
                               i.get("anchor_price"), i.get("shares_suggest"),
                               i.get("anchor_price")))
                        continue
                    if act == "t_sell":
                        lines.append(
                            f"⬆ 高抛 {i['code']} {i.get('name','')} "
                            f"{tk.get('sell',{}).get('price')} 卖 "
                            f"{tk.get('sell',{}).get('shares')} 股"
                            f"｜跌到 {b.get('price')} 买回"
                            f"｜净赚约 {tk.get('net')} 元（{i.get('bias_label')}）"
                            + _contra)
                    else:
                        # 🔴 2026-12-30：补全「凭什么接回」的三要素 ——
                        # 锚价（你上次高抛价）、接回位（门槛算出来的位置）、
                        # 止跌依据。原来只有一个「（下行）」标签，用户看到
                        # 「下行还让接回」只会以为系统自相矛盾。
                        _sw = (i.get("stabilize_why") or "").strip()
                        lines.append(
                            f"⬇ 接回 {i['code']} {i.get('name','')} "
                            f"{b.get('price')} 买 {tk.get('shares')} 股"
                            f"（{i.get('bias_label')}）"
                            f"｜锚价 {i.get('anchor_price')} "
                            f"接回位 {i.get('trigger_price')}"
                            f"｜{_sw or '止跌已确认'}")
                _trend = [i for i in acts
                          if i.get("action") in t_trading.TREND_ACTIONS]
                _fly = [i for i in acts if i.get("action") == "t_fly"]
                _early = [i for i in acts
                          if i.get("action") in t_trading.EARLY_ACTIONS]
                _title = ("⏳ 实盘提前抛建议" if _early and len(_early) == len(acts)
                          else ("🔁 实盘做T/趋势建议" if _trend
                                else ("🛫 实盘卖飞提醒"
                                      if _fly and len(_fly) == len(acts)
                                      else "🔁 实盘做T建议")))
                _n_codes = len({i["code"] for i in acts})
                _notifier_notify_safe(
                    _title, f"{_n_codes} 只达到门槛：\n" + "\n".join(lines),
                    event="t_advisory")
            last_sig = sig
            # 连续跑（2026-11-11 用户要求「上一次跑完就接着跑，中间没有空闲时间」）：
            # 主路径**不再 sleep**，本轮结束立即进入下一轮。防刷屏靠上面的
            # `last_sig` 集合比对 + 大跌降本的落库去重，不靠 sleep 限流。
            # 代价：101 行情服务（31 只 × /quote /kline /intraday）与
            # `sa_t_advisory_log` 的增速随「轮次/天」线性放大。
        except Exception as exc:      # noqa: BLE001
            print(f"[t-adv] loop error: {exc}", flush=True)
            _T_ADV_STATE["err_count"] = int(_T_ADV_STATE.get("err_count") or 0) + 1
            _T_ADV_STATE["err_at"] = time.time()
            _T_ADV_STATE["last_err"] = str(exc)[:300]
            # 异常必须喊人：只往 stdout 打一行的话，做T引擎可以悄悄
            # 死一整天（2026-12-15 实测：上午两段交易时段全崩、用户零提醒）。
            _t_adv_alarm("做T引擎报错",
                         "实盘做T建议线程异常：%s: %s\n本轮不会给做T建议，"
                         "引擎可能已停摆。详情看 101 上 stock-advisor 容器日志 [t-adv]。"
                         % (type(exc).__name__, str(exc)[:200]),
                         "err:%s:%s" % (type(exc).__name__, str(exc)[:80]))
            time.sleep(120)


def _strategy_daily_loop():
    """聚宽策略每日结论守护线程：**只出结论、绝不下单**。

    与「复现策略收益」是两件事：这里只回答「按这套策略，最后一个交易日实际
    怎么调仓、折到你的账户是多少」。三条纪律：

    1. **不成交**。`strategy_daily` 全模块没有任何下单代码路径；LLM 仍是
       交易员，本线程的产出只进页面与通知。
    2. **只在有建议时推**。每天一条「今日无调仓」是噪音，噪音等于没报警。
    3. **交易日闸门用 `calendar_gate(..., allow_when_unknown=False)`**：日历
       不可用时按「非交易日」处理 —— 休市日跑出来的是陈旧价上的结论。
    """
    while True:
        try:
            # 走 load_daily_conf() 而不是裸 _conf_section：后者在 config.yaml 少写
            # 几个键时给出半截 dict（阈值全是 None），而 load_daily_conf 会与
            # DEFAULT_DAILY_CONF 合并 —— 默认值只有这一份真源。
            conf = strategy_daily.load_daily_conf()
            if not conf.get("enabled"):
                time.sleep(600)
                continue
            now = datetime.now()
            _td = holiday_calendar.is_trading_day(now.date())
            if not paper_trading.calendar_gate(_td, allow_when_unknown=False):
                time.sleep(600)
                continue
            deps = {"get_conn": get_conn}
            # 因子快照一轮只算一次（strategy_daily.run_all 内调用 factor_fn）；
            # 用已验证算子给每条建议标「样本内 IC 同向/相悖」，不改 status、不下单。
            # snapshot_all = A 股 + 港股各算一轮，合并后按代码分流。
            deps["factor_fn"] = lambda: factor_zoo.snapshot_all(deps)
            deps["factor_attach"] = lambda snap, sugg, pos=None: \
                factor_zoo.attach_to_suggestions(snap, sugg, pos)
            # 「到点了吗 + 今天跑过没有」都在 should_run 里（按 started_at 去重，
            # 不能按 trade_date —— 行情可能停在几天前）。
            due = strategy_daily.should_run(deps, conf)
            if not due.get("due"):
                time.sleep(300)
                continue
            res = strategy_daily.run_all(deps, conf)
            if res.get("skipped"):
                print(f"[strategy_daily] 跳过：{res.get('reason')}", flush=True)
                time.sleep(1800)
                continue
            if not res.get("ok"):
                print(f"[strategy_daily] 未跑成：{res.get('reason')}", flush=True)
                time.sleep(1800)
                continue
            print(f"[strategy_daily] {res['run_id']} 策略={res['n_total']} "
                  f"出结论={res['n_ok']} 有建议={res['n_actionable']} "
                  f"耗时={res['elapsed_s']}s", flush=True)
            acts = [r for r in (res.get("rows") or []) if r.get("suggestions")]
            if acts:
                lines, n_show, rejected = [], 0, set()
                fstat = {}
                for r in acts:
                    if n_show >= 16:
                        break
                    _t = str(r.get("title") or r.get("article_id") or "")[:18]
                    for s in (r.get("suggestions") or []):
                        if n_show >= 16:
                            break
                        _side = "买" if s.get("side") == "buy" else "卖"
                        try:
                            _w = "%+.2f%%" % (float(s.get("w_change") or 0) * 100)
                        except (TypeError, ValueError):
                            _w = ""
                        _sh = s.get("suggest_shares")
                        if _sh:
                            _amt = "%s 股" % _sh
                        elif s.get("suggest_value") is not None:
                            _amt = "约 %.0f 元（无整手，只给金额）" % float(
                                s["suggest_value"])
                        else:
                            _amt = "股数不确定"
                        _f = s.get("factor") or {}
                        _mark = {"aligned": " ·因子同向",
                                 "against": " ·因子相悖"}.get(_f.get("status"), "")
                        lines.append(f"· 「{_t}」{_side} {s.get('code')} "
                                     f"{s.get('name') or ''} {_amt}（{_w}）{_mark}")
                        fstat[_f.get("status")] = fstat.get(_f.get("status"), 0) + 1
                        n_show += 1
                    g = r.get("gate") or {}
                    if g.get("verdict") == "reject":
                        rejected.add(str(r.get("title") or "")[:18])
                extra = ""
                if len(acts) > 8 or n_show >= 16:
                    extra = "\n（还有更多，见页面「策略库 / 每日结论」）"
                gate_txt = ""
                if rejected:
                    gate_txt = ("\n⚠ 数据质量闸门未通过（%s）：结论仅供参考，"
                                "不代表可直接照做" % "、".join(sorted(rejected)[:3]))
                factor_txt = ""
                if fstat.get("aligned") or fstat.get("against") or fstat.get("missing"):
                    factor_txt = ("\n因子（验证算子，样本内 IC）：同向 %d / 相悖 %d / 缺数据 %d"
                                  % (fstat.get("aligned", 0), fstat.get("against", 0),
                                     fstat.get("missing", 0)))
                _notifier_notify_safe(
                    "📤 策略每日结论 %s" % (res.get("trade_date") or ""),
                    "%d 条策略给出调仓建议：\n%s%s%s%s"
                    % (len(acts), "\n".join(lines), extra, factor_txt, gate_txt),
                    event="strategy_daily")
            iv = max(10, int(conf.get("interval_minutes") or 1440))
            time.sleep(iv * 60)
        except Exception as exc:      # noqa: BLE001
            print(f"[strategy_daily] loop error: {exc}", flush=True)
            time.sleep(600)


def _supply_market_loop():
    """每日推送：全市场供给冲击日历 + 海外市场资金抽离视角。

    为什么要推送而不是只在页面看：解禁潮和海外资金流向都是**开盘前就该知道**的
    信息 —— 10-28 有 990 亿解禁这种事，等到盘中看页面已经晚了。

    触发：工作日 alerts.check_time 之后跑一次（与自选股告警同一时刻，便于对齐理解）。
    只推**有信号**的日子（潮度达中潮以上，或抽离信号触发），否则不打扰。
    """
    last_day = None
    while True:
        try:
            now = datetime.now()
            if now.hour >= 21:
                time.sleep(1800)
                continue
            conf = _alerts_conf()
            ah, am = _sched_time("alerts", "check_time")
            if (holiday_calendar.is_trading(now.date())
                    and (now.hour, now.minute) >= (ah, am)
                    and last_day != now.date()):
                last_day = now.date()
                days = int(conf.get("days", 14))
                # —— 全市场供给冲击 ——
                try:
                    snap = supply_events.collect(days=30)
                    supply_events.append_snapshot(snap)
                    lift = (snap.get("kinds") or {}).get("lift") or {}
                    lv = lift.get("level", "normal")
                    if lv in ("tide", "surge"):
                        _notifier_notify_safe(
                            f"🔓 全市场解禁潮（{lv}）未来 30 天",
                            supply_events.render(snap), event="supply_calendar")
                    else:
                        print(f"[supply] 解禁潮度 {lv}，未达推送阈值", flush=True)
                except Exception as exc:
                    print(f"[supply] 日历采集失败: {exc}", flush=True)
                # —— 海外市场 ——
                try:
                    gm = global_markets.check_once(days=30)
                    global_markets.append_snapshot(gm)
                    if gm.get("signals"):
                        _notifier_notify_safe(
                            "🌏 海外市场：资金抽离信号",
                            global_markets.render(gm["spot"], gm["hist"]),
                            event="global_markets")
                    else:
                        print("[global] 无资金抽离信号", flush=True)
                except Exception as exc:
                    print(f"[global] 海外市场采集失败: {exc}", flush=True)
            time.sleep(900)
        except Exception as exc:
            print(f"[supply/global] loop error: {exc}", flush=True)
            time.sleep(900)


# ---------------- 模拟交易（LLM 决策 + 结算反思沉淀，见 paper_trading.py） ----------------

import paper_trading
import paper_strategy
import t_trading
import paper_anchor
import market_data
import trade_review
import news_context
import backtest
import joinquant_source
import strategy_crawler
import strategy_extract as SX
import jq_sandbox as JS
import strategy_gate as SG
import strategy_contract
import strategy_daily
import stock_discovery
import stock_roster
import paper_memory
import paper_goal


# 策略对照的运行态（页面「上次扫描」用）。独立于 _paper_state ——
# 交易循环停了它也照跑，所以不能挂在 _paper_state 下面。
_paper_strategy_state: dict = {
    "running": False, "last_run": None, "last_trigger": None,
    "last_count": 0, "last_hits": [], "last_error": None, "elapsed_s": None,
    "next_due": None, "current_interval": None,
}


def _paper_strategy_deps() -> dict:
    """paper_strategy 注入依赖（quote_fn 复用行情，账务复用 paper_trading）。"""
    return {"get_conn": get_conn, "quote_fn": fetch_quotes,
            # trading_days_fn 必须给：time_stop 的持有天数要按**交易日**算，
            # 跟真实持仓（_trading_days_between）同一口径。用自然日会让
            # 「持有10日」在第 7 个自然日就触发，早 40%。
            "trading_days_fn": _trading_days_between,
            "conf": (_conf_section("paper") or {}).get("strategy") or {}}


def _discover_deps() -> dict:
    """stock_discovery 注入依赖。名册刷新走 datacenter，行情复用腾讯。"""
    return {"get_conn": get_conn, "quote_fn": fetch_quotes,
            "conf": _conf_section("discover") or {}}


# 挖新股的运行态（页面「最近一次挖掘结果」用）
_discover_state: dict = {"last_run": None, "last_result": None,
                         "last_error": None, "last_auto_added": []}


def _paper_deps(conf: dict | None = None) -> dict:
    """给 paper_trading 注入依赖（不 import app 的模块靠这个拿数据函数）。"""
    return {
        "get_conn": get_conn,
        "em_kline_fn": _em_kline_fields,
        "tx_symbol_fn": _tx_symbol,
        "quote_fn": fetch_quotes,
        "conf": conf if conf is not None else _conf_section("paper"),
        "news_fn": _curated_news_fn,  # 与实盘评审同一份消息面大脑（news_context）
        "events_fn": _paper_event_lines,
          # 解禁/禁售/锁定讨论 —— 单独一份名额，见 `_paper_event_rows` 的说明
          # （混在新闻块里必然被 LIMIT 挤掉，实测 12 条全在近 4 天）
          "event_news_fn": _paper_event_rows,
          # 社媒信号（公众号/B站/微博/X）—— 2026-09-29 加。之前这些源一直在抓、
          # 一直在推微信，但一条都没进过决策上下文，等于白抓。
          "social_fn": _paper_social,
          "social_keys_fn": _paper_social_keys,
        "market_fn": market_volume_status,
        "trading_days_fn": _trading_days_between,
        # 实盘持仓（sa_trades 流水回放）：paper_anchor.seed_mirror 镜像建仓用。
        # 模块不 import app，靠 deps 注入（与 quote_fn 同款约定）。
        "holdings_fn": _derive_holdings,
        "notify_fn": notifier.notify,
        # 因子暴露：模拟盘每条决策都带「验证算子的横截面位置」（样本内 IC 定向）。
        # snapshot_all 内部按市场各自 30 分钟缓存；一轮只调用一次，失败返回
        # {ok:false}，paper_trading 会安静跳过这一块，不影响决策与成交。
        "factor_fn": lambda: factor_zoo.snapshot_all({"get_conn": get_conn}),
    }


def _paper_news_rows(code: str, limit: int = 10) -> list[dict]:
    """该股近 7 天新闻（带 sentiment），供决策上下文。

    ⚠️ 两条硬约束（2026-10-08，用户定的规矩，教训见AGENTS.md）：
    1) **必须有 publish_time**，且**不许回退到 fetched_at**。fetched_at 是
       「我们什么时候抓到的」，一篇 6 月的旧闻就是这样被当成「近 7 日新闻」
       喂给交易员的（莲花控股阶跃星辰那篇）。
    2) 去重和排序要分开：DISTINCT ON 要求 ORDER BY 以 url 打头，于是
       `LIMIT` 实际取的是**url 序最靠前的 N 条**，不是最新的 N 条 ——
       实测 6 条全被丢掉。DISTINCT 放子查询里，外层再按时间排。

    ⚠️ 第三条（2026-10-13 加）：**解禁/禁售/锁定这类「股份状态」信息用 180 天窗口**。
    用户实例：MINIMAX-W 7 月解禁期到了，但创始团队自愿锁定 12 个月 ——
    这类信息在雪球上是**9 月的讨论帖**（`$MINIMAX-W(00100)$ 7月份暴跌是解禁期
    股份太多…`）。它描述的是**当前仍生效的约束**，不是「今天发生的事」，
    7 天窗口会把它挡掉，于是模型只看到「跌了 13%」看不到「为什么有争议」。
    判据用**标题命中事件词**（与 `news_fetcher._EVENT_KW` 同一套词），
    仍然是硬编码词表而非语义判断 —— 这里要的是**可复现**，不是聪明。

    ⚠️ 第四条（2026-10-28 加）：**必须有未来时间的上界**（now + 1 小时）。
    原来只有下界，于是「发布时间比抓取时间还晚」的坏行会正当地排在最前面，
    把真正新鲜的新闻挤出前 10 名（`ORDER BY publish_time DESC LIMIT 10`）。
    实测根因是写入侧把**朴素北京时间**塞进 `TIMESTAMPTZ`，被 PG 按会话时区
    （UTC）解释 → 系统性 +8 小时（见 news_fetcher 顶部 `_bj_iso` 那段）。
    写入侧已修，但库里还有历史坏行，所以这里再加一道读侧闸门：
    1 小时是给源站轻微前偏留的余量，超过就不是「时间不准」而是「时间错了」。
    """
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT title, media, source, sentiment, publish_time, title_vec FROM ("
                "  SELECT DISTINCT ON (n.url) n.title, n.media, n.source, n.sentiment,"
                "         n.publish_time, n.title_vec"
                "    FROM sa_news n "
                "    LEFT JOIN sa_news_related r ON r.url = n.url "
                "   WHERE (n.code = %s OR r.code = %s) "
                "     AND n.publish_time IS NOT NULL "
                # 未来时间上界：坏时间戳不许占据最新名额（见 docstring 第四条）
                "     AND n.publish_time <= now() + interval '1 hour' "
                # ⚠️ LIKE 的字面 % 必须写成带引号的 '%%解禁%%'：
                #    写成 '%(解禁%%' 会被 psycopg2 当成**命名占位符**，
                #    整条语句报 `argument formats can't be mixed` —— 而
                #    _paper_news_rows 的 except 把它吞成「返回 0 行」，
                #    症状看起来像「这个票没有新闻」（AGENTS.md 记过的老坑）。
                "     AND (n.publish_time > now() - interval '7 days' "
                "           OR (n.publish_time > now() - interval '180 days' "
                "               AND (n.title LIKE '%%解禁%%' OR n.title LIKE '%%禁售%%'"
                "                    OR n.title LIKE '%%锁定%%' OR n.title LIKE '%%锁仓%%'"
                "                    OR n.title LIKE '%%不减持%%' OR n.title LIKE '%%限售%%'))) "
                "   ORDER BY n.url, n.publish_time DESC"
                ") t ORDER BY publish_time DESC LIMIT %s",
                (code, code, limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []


def _rating_news_rows(code: str, name: str, days: int = 14,
                      limit: int = 4) -> list[dict]:
    """该股**公司级**评级/目标价新闻 —— 供买卖评审优先占名额。

    为什么单独查（2026-11-14 实测逮到）：智谱这种热点票一天能来 200+ 条
    关联 AI 行业新闻，按时间倒序的任何 LIMIT 都会把前一天的「汇丰下调
    智谱目标价」挤到 200 名开外 —— 而这恰恰是买卖决策最该看的一条。

    判据：标题命中评级词（评级/目标价/下调/上调）**且**标题含股票名，
    双条件把「投行下调英伟达目标价」这类行业噪音挡掉，只留公司级的。
    再兜一层「机构名 + 看空/看多动词」（汇丰/大摩/小摩/高盛/花旗/中金/
    瑞银/摩根大通/摩根士丹利 + 承压/看空/下调/砍/降/担忧/看多/上调/
    维持）：实测「汇丰:智谱研发成本攀升兼利润率承压」这种描述性看空
    标题不含「评级/目标价」字样，按第一层判据会漏（2026-11-14 逮到）。
    窗口 14 天（比新闻的 7 天宽：评级变动的有效期比新闻长）。
    其余闸门与 `_paper_news_rows` 一致：必须有 publish_time、未来上界、
    DISTINCT ON 放子查询。
    """
    name = (name or "").strip()
    if not name:
        return []
    try:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT title, media, source, sentiment, publish_time, title_vec FROM ("
                "  SELECT DISTINCT ON (n.url) n.title, n.media, n.source,"
                "         n.sentiment, n.publish_time, n.title_vec"
                "    FROM sa_news n "
                "    LEFT JOIN sa_news_related r ON r.url = n.url "
                "   WHERE (n.code = %s OR r.code = %s) "
                "     AND n.publish_time IS NOT NULL "
                "     AND n.publish_time > now() - %s::int * interval '1 day' "
                "     AND n.publish_time <= now() + interval '1 hour' "
                "     AND n.title ILIKE %s "
                "     AND (n.title LIKE '%%评级%%' OR n.title LIKE '%%目标价%%'"
                "          OR n.title LIKE '%%下调%%' OR n.title LIKE '%%上调%%'"
                "          OR n.title ~ '(汇丰|大摩|小摩|高盛|花旗|中金|瑞银|"
                "摩根大通|摩根士丹利|富瑞|麦格理|杰富瑞|野村)'"
                "          AND n.title ~ '(承压|看空|砍|降|担忧|维持|看多|"
                "首次覆盖|给予)')"
                "   ORDER BY n.url, n.publish_time DESC"
                ") t ORDER BY publish_time DESC LIMIT %s",
                (code, code, str(int(days)), f"%{name}%", limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception:
        return []


def _watchlist_tokens(code: str, name: str = "") -> list[str]:
    """该股的**相关性 token** —— 股票名 + 自选股配置的全部搜索词。

    供 news_context.pick_news 做「公司级 vs 全市场要闻」分层：标题不含任何
    token 的新闻（如「北京15日起正式供热」挂在智谱名下）只占 MACRO_QUOTA
    个名额，不再挤占公司级新闻（2026-11-15 用户反馈「很多重复的消息占用
    了预算」——实测智谱 10 个名额被 8 条互不重复但无关的全市场文吃掉）。

    取不到配置（不在自选股/库异常）时返回 [name] 或 []，pick_news 对空
    tokens 退化为不分层的旧行为 —— 缺配置不劣化。
    """
    toks: list[str] = [name] if (name or "").strip() else []
    try:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT name, keywords, keywords_pos, keywords_neg "
                        "FROM sa_watchlist WHERE code = %s", (code,))
            r = cur.fetchone()
            if r:
                for v in (r["name"], r["keywords"], r["keywords_pos"],
                          r["keywords_neg"]):
                    for k in re.split(r"[,，]", str(v or "")):
                        k = k.strip()
                        if k and k not in toks:
                            toks.append(k)
    except Exception:
        pass
    return toks


def _curated_news(code: str, name: str = "", quota: int = 10) -> list[dict]:
    """**统一的消息面取数入口** —— 模拟盘与实盘买卖评审共用（2026-11-14
    用户裁决「大脑应该是一样的，不要再搞特殊」）。

    规则全在 news_context（纯模块），这里只负责 SQL 取数与拼装：
      1. 通用新闻近 7 天 40 条（`_paper_news_rows`，与旧口径一致 + 解禁特例）；
      2. 评级/目标价定向捞 14 天 4 条（`_rating_news_rows`）；
      3. `news_context.pick_news`：评级优先占名额 + 相关性分层
         （公司级优先，全市场要闻至多 MACRO_QUOTA 条）+ 全量去重 → quota 条。

    两边注入的都是这份名单：实盘评审（/api/trade-review 的 ctx["news"]）
    与模拟盘 LLM 交易员（paper deps 的 news_fn）。名字缺失时评级层自动
    空转（`_rating_news_rows` 直接返回 []），名单退化为「通用 40 条去重」
    —— 不会因为取不到名字而比旧口径更差。
    """
    try:
        name = (name or "").strip() or _stock_names([code]).get(code, "")
    except Exception:
        name = ""
    general = _paper_news_rows(code, limit=40)
    rating = _rating_news_rows(code, name) if name else []
    tokens = _watchlist_tokens(code, name)
    return news_context.pick_news(general, rating, quota=quota, tokens=tokens)


def _curated_news_fn(code: str, limit: int = 10) -> list[dict]:
    """paper deps 的 news_fn 适配器：签名对齐 `news_fn(code, limit)`，
    内部走 `_curated_news` —— 模拟盘与实盘评审由此共用同一份消息面名单。"""
    return _curated_news(code, quota=max(1, min(int(limit or 10), 40)))


def _paper_event_rows(code: str, limit: int = 6) -> list[dict]:
    """该股的**解禁/禁售/锁定**讨论帖（独立于新闻块，另给名额）。

    ⚠️ 为什么要单独一个函数：`_paper_news_rows` 是
    `ORDER BY publish_time DESC LIMIT 10`，近几天就能占满，于是**几周前的解禁讨论
    必然被挤掉**（实测 12 条全落在 10-09~10-13，09-13 那条一次都没出现）。
    而这类信息恰恰是「当前仍生效的约束」，不能用新闻的时效口径挤掉。

    窗口 180 天、比新闻宽，但仍要求 `publish_time IS NOT NULL`
    —— 绝不用 `fetched_at` 兜底（AGENTS.md 的血泪教训）。
    """
    try:
        with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT title, media, source, publish_time FROM ("
                "  SELECT DISTINCT ON (n.url) n.title, n.media, n.source,"
                "         n.publish_time"
                "    FROM sa_news n "
                "    LEFT JOIN sa_news_related r ON r.url = n.url "
                "   WHERE (n.code = %s OR r.code = %s) "
                "     AND n.publish_time IS NOT NULL "
                "     AND n.publish_time > now() - interval '180 days' "
                # 未来时间上界（与 _paper_news_rows 同一道闸门，见那里的第四条）
                "     AND n.publish_time <= now() + interval '1 hour' "
                # 字面 % 用 '%%'；写成 '%(…' 会被 psycopg2 当成命名占位符，
                # 整条报 `argument formats can't be mixed`，而调用方的 except
                # 把它吞成「没查到」—— 症状看起来像「这票没有相关讨论」。
                "     AND (n.title LIKE '%%解禁%%' OR n.title LIKE '%%禁售%%'"
                "          OR n.title LIKE '%%锁定%%' OR n.title LIKE '%%锁仓%%'"
                "          OR n.title LIKE '%%不减持%%' OR n.title LIKE '%%限售%%'"
                "          OR n.title LIKE '%%自愿延长%%') "
                "   ORDER BY n.url, n.publish_time DESC"
                ") t ORDER BY publish_time DESC LIMIT %s",
                (code, code, limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception as exc:
        print(f"[paper] 解禁讨论查询失败: {exc}", flush=True)
        return []


def _paper_social_keys(code: str) -> str:
    """该股配置的概念/板块词（sa_watchlist.social_keys），用于社媒概念层。
    留空则只走「直呼」与「全市场热度」两层 —— 不猜、不用默认映射表。"""
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT social_keys FROM sa_watchlist WHERE code=%s", (code,))
            row = cur.fetchone()
        return (row[0] if row else "") or ""
    except Exception:
        return ""


def _paper_social(code: str, name: str) -> dict:
    """社媒三层信号（直呼 / 概念 / 全市场热度），供决策上下文。"""
    import social_signal
    try:
        return social_signal.for_stock(
            {"get_conn": get_conn}, code, name,
            social_keys=_paper_social_keys(code),
            conf=_conf_section("paper").get("social"))
    except Exception as exc:
        print(f"[paper] 社媒信号 {code} 取数失败: {exc}", flush=True)
        return {"direct": [], "concept": [], "hot": [],
                "note": "社媒信号取数失败"}


def _paper_event_lines(code: str, days: int = 14) -> list[str]:
  """该股的解禁/增发/减持事件（格式化行），供模拟交易决策上下文。"""
  try:
      conf = _alerts_conf()
      events = alerts_mod.all_events(
          [code], days=days,
          reduce_lookback_days=int(conf.get("reduce_lookback_days",
                                            alerts_mod.DEFAULT_REDUCE_LOOKBACK)),
          include_reduce=bool(conf.get("reduce_enabled", True)))
  except Exception:
      return []
  lines = []
  for e in events[:8]:
      kind = alerts_mod.KIND_META.get(e.get("type"), ("•", e.get("type")))[1]
      # 显示串走后端的 cap_txt（自适应 亿/万/元），别在这儿自己拼「X亿元」——
      # 那正是「解禁 0.08亿」这种看不懂的数的来源。旧事件没有 cap_txt 才回退。
      cap_txt = e.get("cap_txt")
      if cap_txt is None:
          cap_txt = ("约" + alerts_mod.fmt_cap(e["cap_yi"])) if e.get("cap_yi") else ""
      amt = " ".join(x for x in (e.get("shares_txt") or "", cap_txt or "") if x)
      lines.append(f"{e.get('event_date')} {kind} {amt}（{e.get('detail') or ''}）"
                   .rstrip("（）").replace("  ", " "))
  return lines


_paper_state = {"running": False, "settling": False, "current_slot": None,
                "last_decision": None, "last_settle": None, "last_t": None,
                "last_skip": None}   # F6：最近一次「跳过本轮」的原因（含分类）


@app.get("/api/t/advisory")
def t_advisory(max_codes: int = 0):
    """**实盘做 T 建议**（纯只读，绝不下单）。

    实盘持仓来自 `sa_trades` 流水推导（`_derive_holdings`），**不是**
    `sa_holdings` —— 后者早已废弃，app.py:3220-3227 有明确注释。
    判据与模拟盘完全同源（同一个 `t_trading.decide`），差别只在不成交。

    每条都带 `bias`（方向）与 `invalidate`（什么信号说明方向错了）。
    实际下单由你本人手动执行 —— 所以「什么时候该认错」比结论本身更该显示。
    """
    conf = _conf_section("paper") or {}
    tc = conf.get("t_trading") or {}
    deps = _paper_deps(conf)
    # ⚠️ `_derive_holdings()` 返回的是 **list[dict]**，不是 dict ——
    #    按 dict 写会 `AttributeError: 'list' object has no attribute 'items'`
    #    直接 500（2026-10-11 真请求验证逮到，路由表注册成功≠能返回）。
    # `first_date` 必须一起传：趋势减仓从**建仓日**开始回放，缺了它会把
    # 建仓前的下跌也算成「我该减仓」。
    positions = {h["code"]: {"name": h.get("name", ""),
                             "shares": int(h.get("net_shares") or 0),
                             "cost": h.get("avg_cost"),
                             "first_date": h.get("first_date")}
                 for h in (_derive_holdings() or [])
                 if int(h.get("net_shares") or 0) > 0}
    res = t_trading.advisory(deps, tc, positions, max_codes=max_codes,
                                  risk=_risk_conf(),
                                  risk_ctx=_risk_ctx(need_fx=True))
    # 全量判断落库（含 hold/不做），用户打开页面看到的与库里存的一致。
    # 落库失败在 persist 内部吞掉，绝不影响建议返回。
    t_trading.persist_advisory(deps, res, "api", tc)
    return res


@app.get("/api/t/log")
def t_log(days: int = 3, code: str = "", limit_runs: int = 40):
    """做T判断日志回看：为什么「不做」也要能查（2026-10-18 用户要求）。

    - runs    每轮判定摘要（时间/来源 bg|api/数量/可操作数）
    - codes   每只票窗口内的动作分布 + 最近一次判断与原因（「最近原因」列）
    - latest  最近一轮的完整判断（含执行单与不做原因）
    - history ?code= 时返回该票逐条时间线（复盘用：hold 多少天后才触发等）
    """
    conf = _conf_section("paper") or {}
    deps = _paper_deps(conf)
    return t_trading.read_log(deps, days=days, code=code, limit_runs=limit_runs)


@app.get("/api/t/status")
def t_status(code: str = "", timeline: int = 12):
    """做T引擎状态（轻量只读、**秒回**）。

    为什么单独开一个接口（2026-12-17 实测）：/api/t/log 是**回看历史**
    （重查询），1 天窗口就有 1.26 万行判定记录，整窗拉取把接口拖到 9 分钟
    以上 ⇒ 微信机器人的 MCP 工具 20s 超时必然踩爆 ⇒ 机器人读不到日志就编出
    「引擎压根没产出建议」（库里明明每轮都在判）。这个接口只回答三件事：
      · 引擎在不在跑（后台线程最近一次成功判定、轮数、最近错误）
      · 最近一轮判了什么（每只票的动作/理由/浮盈）
      · 指定票最近一次判定与时间线
    """
    conf = _conf_section("paper") or {}
    t_adv_conf = _conf_section("t_adv") or {}
    st = _T_ADV_STATE
    now = time.time()
    last_ok = float(st.get("last_ok") or 0)
    started = float(st.get("started_at") or 0)
    engine = {
        "running": bool(last_ok) and (now - last_ok) <= 20 * 60,
        "last_ok_at": (datetime.fromtimestamp(last_ok).strftime("%Y-%m-%d %H:%M:%S")
                       if last_ok else ""),
        "last_ok_age_s": int(now - last_ok) if last_ok else None,
        "started_at": (datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M:%S")
                       if started else ""),
        "rounds": int(st.get("rounds") or 0),
        "err_count": int(st.get("err_count") or 0),
        "last_err": (st.get("last_err") or "")[:200],
        # 开关一并回显，省得机器人再去猜「是不是开关没开」
        "t_adv_enabled": bool(t_adv_conf.get("enabled", True)),
        "paper_enabled": bool(conf.get("enabled", False)),
    }
    res = t_trading.read_status(_paper_deps(conf), code=code, timeline=timeline)
    res["engine"] = engine
    return res


# ---------------- 交易评审（只读建议：支持 / 谨慎 / 劝住 / 无法评审） ----------------

@app.get("/api/trade-review")
def trade_review_api(code: str, side: str = "", shares: int = 0,
                     price: float = 0.0, reason: str = ""):
    """对一次**拟执行**的买卖做只读评审 —— 「这一步该不该走」。

    供 nanobot agent 在用户说「我要买/卖 X」时调用，回答分四档：
    support / caution / dissuade / unknown（支持 / 谨慎 / 劝住 / 无法评审）。

    ⚠️ **纯只读**：不下单、不记账、不写任何表、不改交易与风控口径。
    判据全部来自 `trade_review.py` 的纯函数；这里只负责取**真实数据**。

    ⚠️ 三个资金口径（可用现金 / 组合总值 / 该股持仓市值）在 app.py **没有真实
    来源** ⇒ 一律留 None，由评审如实记进 gaps。**绝不编一个数字** ——
    「编个像样的金额」比「说不知道」危险得多。
    """
    code = (code or "").strip()
    if not re.fullmatch(r"[0-9a-zA-Z]{5,8}", code):
        raise HTTPException(400, "代码格式不对（5~8 位数字/字母）")
    side = (side or "").strip().lower()
    if side not in ("buy", "sell"):
        raise HTTPException(400, "side 必须是 buy 或 sell")

    today = datetime.now().strftime("%Y-%m-%d")
    conf = _conf_section("paper") or {}
    tc = conf.get("t_trading") if isinstance(conf.get("t_trading"), dict) else None
    ctx: dict = {"code": code, "side": side,
                 "shares": max(0, int(shares or 0)),
                 "price": float(price or 0.0),
                 "reason": reason or "",
                 "today": today,
                 "paper_conf": conf, "t_conf": tc}

    # 1) 实时行情（失败条目自带 error，照样传下去 —— 评审会如实报缺口）
    try:
        ctx["quote"] = (fetch_quotes([code]) or {}).get(code) or {}
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 取行情失败 %s: %s" % (code, exc))
    # 取价时刻（2026-12-15 需求 id=9）：评审的现价必须与持仓页/行情接口**同源**
    # （都走 fetch_quotes → 101 /quote），并带上「这价有多新」。否则用户看到
    # 评审里的价与持仓页的价不一样时，无从判断谁过期 —— 实测智谱评审取
    # 446.2、同时段实时行情 460.4，评审结论却自洽。
    # quote_date 还要喂给 trend_reduce_state：它靠它判断「能不能补一根今天的
    # 收盘」；不传就退回「工作日就补」的猜测，节假日前会把假收盘补进 K 线。
    _q = ctx.get("quote") if isinstance(ctx.get("quote"), dict) else {}
    _qt = str(_q.get("updated_at") or _q.get("date") or "").strip()
    if _qt:
        ctx["quote_time"] = _qt
        ctx["quote_date"] = _qt[:10]
    ctx["price_asof"] = datetime.now().strftime("%Y-%m-%d %H:%M")

    # 2) 日K —— **无条件 240 根**。只取 60 根会让几周前的旧趋势信号被误判成
    #    「新鲜」（`fresh_days` 按 bar 序号算），且**不会报错**。必须带 high/low
    #    （`chase_check` / `stabilizing` 要用），所以只能用 `fetch_kline_ohlcv`。
    try:
        bars = paper_trading.fetch_kline_ohlcv(
            _em_kline_fields, _tx_symbol(code), 240) or []
        if bars:
            ctx["bars_daily"] = bars
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 取日K失败 %s: %s" % (code, exc))

    # 3) 实盘持仓（`_derive_holdings` 返回 list，含已清仓 —— 必须判 net_shares>0）
    name, held, cost, first_date = "", 0, None, ""
    try:
        for h in (_derive_holdings() or []):
            if h.get("code") != code:
                continue
            name = h.get("name") or ""
            if int(h.get("net_shares") or 0) > 0:
                held = int(h.get("net_shares") or 0)
                cost = h.get("avg_cost")
                first_date = (h.get("first_date") or "")[:10]
            break
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 读持仓失败 %s: %s" % (code, exc))
    if name:
        ctx["name"] = name
    if cost is not None:
        ctx["cost"] = cost
    if first_date:
        ctx["first_date"] = first_date
    if held > 0:
        ctx["held"] = held

    # 4) T+0/T+1 与可卖份额（**实盘**表 sa_trades 口径；混用模拟盘的表会得到
    #    毫不相干的数字）。`t_plus_0` 必须回写 ctx —— 评审内部还要拿它算
    #    趋势减仓与 T+1 阻塞文案。
    try:
        t_plus_0 = bool(paper_trading.is_t_plus_0(code, name))
    except Exception:                              # noqa: BLE001
        t_plus_0 = False
    ctx["t_plus_0"] = t_plus_0
    # 只在卖出时查可卖份额：`trade_review` 的 sellable 只在 sell 分支被读，
    # 买入时白读一次要付一次远程 PG 往返。`ctx["held"]` 上面仍无条件写入。
    if held > 0 and side == "sell":
        try:
            with get_conn() as conn, conn.cursor() as cur:
                ctx["sellable"] = t_trading.real_sellable_shares(
                    cur, code, held, today, t_plus_0=t_plus_0)
        except Exception as exc:                   # noqa: BLE001
            print("[trade-review] 读可卖份额失败 %s: %s" % (code, exc))

    # 5) 港股按汇率折人民币（护栏 0.5~1.5 在 `_hkd_cny_rate` 内）
    if _market_of(code) == "hk":
        try:
            rate = _hkd_cny_rate()
            if rate:
                ctx["fx_rate"] = rate
        except Exception as exc:                   # noqa: BLE001
            print("[trade-review] 取汇率失败: %s" % exc)

    # 6) 市场温度（`read()` 异常时返回 {"error": ...}，必须判 markets 才传）
    try:
        mt = market_temperature.read()
        if isinstance(mt, dict) and mt.get("markets"):
            ctx["market_temp"] = mt
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 读市场温度失败: %s" % exc)

    # 7) 财报预案（`list_plans()` 是**升序** ⇒ 自己取最新一份）
    try:
        plans = [p for p in (event_risk.list_plans() or []) if p.get("code") == code]
        if plans:
            plans.sort(key=lambda p: (p.get("disclose_date") or "",
                                      p.get("generated_at") or ""))
            ctx["event_plan"] = plans[-1]
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 读财报预案失败: %s" % exc)

    # 8) 当日成交（同日反向 = 一天内自我打脸，评审里降权重）
    try:
        with get_conn() as conn, conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT code, side FROM sa_trades WHERE trade_date::date = %s::date",
                        (today,))
            rows = cur.fetchall() or []
        sides: dict = {}
        for r in rows:
            c = (r.get("code") or "").strip()
            s = (r.get("side") or "").strip().lower()
            if c and s:
                sides.setdefault(c, set()).add(s)
        if sides:
            ctx["today_fills"] = {c: {"sides": sorted(v)} for c, v in sides.items()}
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 读当日成交失败: %s" % exc)

    # 9) 分时（`fetch_intraday` 会抛异常；失败就不传，评审会记缺口）
    try:
        intraday = market_data.fetch_intraday(code, "m5", 320)
        if isinstance(intraday, dict):
            ctx["intraday"] = intraday
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 取分时失败 %s: %s" % (code, exc))

    # 10) 消息面：**与模拟盘同一份大脑**（2026-11-14 用户裁决「不要再搞特殊」）。
    #     背景：用户发现「机构下调智谱评级」在库里、但买卖评审里根本没看新闻
    #     —— 评审只看 K 线/趋势/资金，评级目标价这类先导信息进不了结论。
    #     取数统一走 `_curated_news`：评级/目标价新闻优先占名额 + 全量去重，
    #     模拟盘 LLM 交易员看到的也是这份名单（app 注入的 news_fn 同源）。
    #     空列表 = 确实没新闻；异常时不写 ctx 键，trade_review 会记进 gaps
    #     （「忘了取」和「没有」是两种语义）。
    try:
        ctx["news"] = _curated_news(code, name)
    except Exception as exc:                       # noqa: BLE001
        print("[trade-review] 取新闻失败 %s: %s" % (code, exc))

    # ⚠️ available_cash / portfolio_value / pos_value **故意不传** ——
    #    app.py 没有这三个数的真实来源。编一个会让评审算出「仓位超限/现金不足」
    #    这类假结论，比说「我不知道你的可用现金」危险得多。
    return trade_review.review(ctx)


class TRecordIn(BaseModel):
    """用户手动做完一次做 T 后回报一笔 —— 让建议的锚定价跟得上真实操作。"""
    code: str
    side: str = Field(..., pattern="^(buy|sell)$")
    shares: int = Field(..., gt=0)
    price: float = Field(..., gt=0)
    trade_date: str = ""
    note: str = ""


@app.post("/api/t/record")
def t_record(rec: TRecordIn):
    """记录一笔**已由你手动完成**的做 T 操作。

    写 `sa_trades`（与实盘流水同一张表，`ON CONFLICT` 不适用——这里必须新增行），
    note 强制带 `[做T]` 前缀，`t_trading.real_anchor` 靠它识别。

    ⚠️ 这条**不会**替你下单，也**不校验**你是否有对应持仓 ——
    它是台账录入，不是交易接口。录错了用 DELETE /api/trades/{id} 改。
    """
    if not re.fullmatch(r"[0-9a-zA-Z]{5,8}", rec.code or ""):
        raise HTTPException(400, "代码格式不对（5~8 位数字/字母）")
    try:
        d = broker_cash.norm_ts(rec.trade_date or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    note = (t_trading.T_TAG + " " + (rec.note or "手动做T")).strip()[:255]
    # ⚠️ `sa_trades` **没有 name 列**（2026-12-11 实测：这里 SELECT name 直接
    #    500「column name does not exist」，整个「记一次做T」按钮不可用）。
    #    名字去持仓推导里取，取不到就用代码本身。
    name = rec.code
    try:
        for _h in (_derive_holdings() or []):
            if _h.get("code") == rec.code:
                name = (_h.get("name") or "") or rec.code
                break
    except Exception:                   # noqa: BLE001
        pass
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""INSERT INTO sa_trades (code, trade_date, side, shares, price, note)
                       VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (rec.code, d, rec.side, int(rec.shares), float(rec.price), note))
        tid = cur.fetchone()[0]
        conn.commit()
    daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（下次访问懒重算）
    return {"ok": True, "id": tid, "code": rec.code, "name": name,
            "side": rec.side, "shares": rec.shares, "price": rec.price,
            "trade_date": d, "note": note,
            "hint": "已记入 sa_trades 做T台账；下一次建议会以这个价格为锚"}


@app.get("/api/paper/t-status")
def paper_t_status():
    """做 T 现状：每只持仓的底仓/机动仓拆分、锚定价、待买回标记。

    「待买回」= 最后一笔做 T 成交是卖出。**这是最该盯的字段**：它意味着
    有一笔机动仓已经高抛出去、正在等回调接回。没接回就一直拿着现金，
    这在震荡市是正常的，但也意味着这段时间它不跟涨。
    """
    conf = _conf_section("paper") or {}
    tc = conf.get("t_trading") or {}
    return t_trading.status(_paper_deps(), tc)


@app.post("/api/paper/t-scan")
def paper_t_scan(max_codes: int = 0, execute: bool = False):
    """手动跑一轮做 T 扫描。

    默认 `execute=false` —— **只看不做**，返回每只票的判断与理由。
    真要成交必须显式 `execute=true`：这是改交易口径的操作，误触一次就
    真的动仓，而「只看」永远不会造成损失。
    """
    conf = _conf_section("paper") or {}
    tc = dict(conf.get("t_trading") or {})
    if not tc.get("enabled"):
        return {"enabled": False,
                "why": "做T 未开启（config.yaml -> paper.t_trading.enabled）"}
    deps = _paper_deps(conf)
    if not execute:
        tc["enabled"] = False
        # 只看：用 scan_once 的判据但不走成交。scan_once 在 enabled=False
        # 时直接返回空，所以这里单独走 preview。
        return t_trading.preview(deps, tc, max_codes=max_codes)
    return t_trading.scan_once(deps, tc, slot=datetime.now().strftime("%H:%M"),
                               max_codes=max_codes)


@app.get("/api/paper/anchor")
def paper_anchor_status():
    """锚定模式状态 + 绩效（🎯 锚定 tab）。

    只读聚合：状态表（空仓天数/超期告警）+ 绩效（成本线/已实现盈亏/做T次数）
    + 最近 50 笔该票流水。锚定未启用/未填代码时返回 enabled=false 与原因，
    前端据此显示引导，而不是空白。
    """
    conf = _conf_section("paper") or {}
    return paper_anchor.status(_paper_deps(conf),
                               paper_anchor.load_conf(conf.get("anchor") or {}))


@app.post("/api/paper/anchor/seed")
def paper_anchor_seed():
    """手动触发镜像建仓（幂等；已 seed 过直接返回原因，绝不二次加仓）。

    之所以单独给一个端点：seed 需要读实盘持仓与模拟盘账户，页面开启锚定后
    点一下即可完成起步，不用等下一轮决策周期才隐式触发。
    """
    conf = _conf_section("paper") or {}
    ac = paper_anchor.load_conf(conf.get("anchor") or {})
    if not ac.get("enabled") or not ac.get("code"):
        return {"ok": False,
                "reason": "锚定未启用或未填代码（config.yaml -> paper.anchor）"}
    res = paper_anchor.seed_mirror(_paper_deps(conf), ac)
    return res


@app.get("/api/paper/overview")
def paper_overview():
    """账户 + 持仓估值 + 近30日快照 + 胜率统计（tab 打开即调）。"""
    return paper_trading.account_overview(_paper_deps())


@app.get("/api/paper/trades")
def paper_trades(code: str = "", limit: int = 100):
    """交易记录（含 reasoning/report 全文），新→旧。

    `slot` 是**决策轮次标签 = 真实决策时刻**（app.py:6250
    `slot = now.strftime("%H:%M")`）。之前这个接口没取它，前端只能显示到
    日期（MM-DD），于是「决策理由」看不出是什么时候做的、是否已经过期
    （2026-10-08 加）。
    """
    limit = max(1, min(limit, 500))
    # 2026-11-20 懒加载：reasoning 全文不再随列表回传（200 行全文跨公网 4~5s），
    # 只传 160 字预览 + 长度；全文走 GET /api/paper/trade-text（与 rounds 同款）。
    sql = ("SELECT id, code, name, trade_date, slot, side, shares, price, value, "
           "confidence, stop_loss_pct, "
           "left(COALESCE(reasoning, ''), 160) AS reasoning_head, "
           "COALESCE(char_length(reasoning), 0) AS reasoning_len, "
           "status, auto_closed, settle_date, settle_price, "
           "raw_return, alpha_return, benchmark, created_at FROM sa_paper_trades ")
    params: list = []
    if re.fullmatch(r"\d{4,6}", code or ""):
        sql += "WHERE code = %s "
        params.append(code)
    sql += "ORDER BY id DESC LIMIT %s"
    params.append(limit)
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for key in ("trade_date", "settle_date", "created_at"):
            r[key] = r[key].isoformat() if r[key] and hasattr(r[key], "isoformat") else r[key]
        for key in ("price", "value", "raw_return", "alpha_return", "stop_loss_pct"):
            r[key] = float(r[key]) if r[key] is not None else None
    return rows


@app.get("/api/paper/rounds")
def paper_rounds(code: str = "", only_closed: bool = False,
                 only_open: bool = False, limit: int = 300):
    """每笔模拟交易的完整过程：买入 -> 卖出配对，带两边的决策理由。

    与 /api/paper/trades 的区别：后者是**决策流水**（一行一个决策，含大量
    「观望」），这个是**回合**（一笔交易从建仓到平仓/持有中），直接回答
    「这笔为什么买、为什么卖、赚了多少」。FIFO 配对，与账务口径一致。
    """
    return {"items": paper_trading.rounds(
        _paper_deps(), code=code, only_closed=only_closed,
        only_open=only_open)[:max(1, min(limit, 1000))]}


@app.get("/api/paper/trade-text")
def paper_trade_text(ids: str = ""):
    """决策理由 / LLM 分析报告全文（懒加载，2026-11-20）。

    列表接口（/api/paper/rounds、/api/paper/trades）只传 160 字预览 + 长度；
    用户展开某一行时前端才带 sa_paper_trades.id 调这里。实测列表整包回传
    1.7MB jsonb（decision_raw）跨公网要 13~18s，曾把模拟盘 tab 整体拖死。
    """
    items = paper_trading.trade_texts(
        _paper_deps(), [s.strip() for s in (ids or "").split(",")])
    return {"items": items}


@app.get("/api/paper/lessons")
def paper_lessons(code: str = "", limit: int = 50):
    """经验库（新→旧）。code 传空串=只要全局规则，不传=全部。"""
    limit = max(1, min(limit, 200))
    params: list = []
    sql = ("SELECT id, trade_id, code, action, decision_digest, raw_return, "
           "alpha_return, holding_days, lesson, resolved_at, created_at "
           "FROM sa_paper_reflections ")
    if code == "":
        sql += "WHERE code = '' "
    elif re.fullmatch(r"\d{4,6}", code):
        sql += "WHERE code = %s "
        params.append(code)
    sql += "ORDER BY id DESC LIMIT %s"
    params.append(limit)
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
    for r in rows:
        for key in ("resolved_at", "created_at"):
            r[key] = r[key].isoformat() if r[key] and hasattr(r[key], "isoformat") else r[key]
        for key in ("raw_return", "alpha_return"):
            r[key] = float(r[key]) if r[key] is not None else None
    return rows


class PaperResetIn(BaseModel):
    confirm: bool = False
    initial_cash: float = Field(default=100000.0, gt=0, le=100000000)


class PaperDepositIn(BaseModel):
    amount: float = Field(gt=0, le=100000000, description="加本金金额（元）")
    note: str = Field(default="", max_length=255, description="备注（进审计侧车）")


@app.post("/api/paper/run")
def paper_run(force_slot: bool = False):
    """手动触发一轮决策（后台线程执行，立即返回）。

    收市后拒绝：真实市场那时接不到单，手动触发也不该绕过时段闸门
    （force_slot 只影响 slot 命名，不放宽交易时段）。
    """
    if _paper_state["running"]:
        return {"ok": True, "status": "已在决策中，请稍后"}
    conf = _conf_section("paper")
    now = datetime.now()
    st = paper_trading.market_session_state("", now)
    lh, lm = _hhmm(conf.get("latest_trade_time"), 15, 5)
    # 日历闸门（2026-10-04 加）：手动触发也不绕过交易日判定。
    # 日历未知（None）时拒绝 —— 未知=不安全，绝不在日历状态不明时下单。
    _td = holiday_calendar.is_trading_day(now.date())
    if _td is not True:
        _reason = ("非交易日" if _td is False
                   else "交易日历暂不可用（不成交，稍后重试）")
        return {"ok": False, "status": f"{_reason}，不成交。", "trading": st}
    if not (st["open"] and now.hour * 60 + now.minute <= lh * 60 + lm):
        return {"ok": False, "status": f"已收市（{st['reason']}，现在 {now:%H:%M}），"
                                       f"不成交。需要复盘请用「立即结算复盘」。",
                "trading": st}
    slot = now.strftime("%H:%M") + ("-m" if force_slot else "")
    _paper_state["running"] = True
    threading.Thread(target=_paper_run_cycle, args=(conf, slot),
                     kwargs={"kind": "manual", "trigger": "api"}, daemon=True).start()
    return {"ok": True, "status": "决策已启动", "slot": slot}


@app.post("/api/paper/settle")
def paper_settle():
    """手动触发结算+复盘（后台线程执行，立即返回）。"""
    if _paper_state["settling"]:
        return {"ok": True, "status": "已在结算中，请稍后"}
    _paper_state["settling"] = True

    def _run():
        try:
            _paper_state["last_settle"] = paper_trading.settle_and_reflect(_paper_deps())
        except Exception as exc:
            traceback.print_exc()
            _paper_state["last_settle"] = {"error": str(exc)}
        finally:
            _paper_state["settling"] = False

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "status": "结算复盘已启动"}


@app.get("/api/evo/status")
def evo_status():
    """自进化回路体检：经验库覆盖、成败结构、以及**卡住的行**。

    这个端点存在的意义是「让断掉的回路可见」。2026-10-12 实测：
    682 条流水只有 3 条经验、12 条超期未结 —— 这些数字在页面上
    原本完全看不出来，表现只是「模型好像没长进」。
    """
    try:
        import self_evolution as evo
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "error": f"自进化模块不可用: {exc}"}
    conf = {**evo.DEFAULTS, **(_conf_section("paper").get("self_evolution") or {})}
    out: dict = {"ok": True, "enabled": bool(conf.get("enabled")), "conf": conf}
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        # 流水 vs 经验的覆盖比 —— 判断「学不到东西」最直接的指标
        cur.execute("SELECT count(*) AS n FROM sa_paper_trades")
        out["trades"] = cur.fetchone()["n"]
        cur.execute("""SELECT count(*) AS n,
                              count(*) FILTER (WHERE code <> '') AS per_ticker,
                              count(*) FILTER (WHERE code = '')   AS rules,
                              max(created_at) AS latest
                       FROM sa_paper_reflections""")
        d = dict(cur.fetchone())
        out["lessons"] = int(d["n"] or 0)
        out["lessons_per_ticker"] = int(d["per_ticker"] or 0)
        out["lesson_rules"] = int(d["rules"] or 0)
        out["lessons_latest"] = d["latest"]
        # 覆盖率：有结的决策单元里，有多少真的学到了
        stats = evo.outcome_stats(cur)
        out["closed_units"] = stats["total"]
        out["coverage_pct"] = (round(out["lessons_per_ticker"] / stats["total"] * 100, 1)
                               if stats["total"] else None)
        out["performance"] = stats
        out["stranded"] = evo.stranded_rows(cur)
        out["stranded_count"] = len(out["stranded"])
        out["current_focus"] = evo.load_focus(cur)
        try:
            cur.execute("""SELECT rule_text, supports, refutes, status
                           FROM sa_evo_rules ORDER BY id DESC LIMIT 20""")
            out["rules"] = [dict(r) for r in cur.fetchall()]
        except Exception:                          # noqa: BLE001
            conn.rollback()
            out["rules"] = []
    return out


@app.post("/api/evo/backfill")
def evo_backfill(max_rows: int = 20, dry_run: bool = True):
    """给**已平仓但从未产生经验**的决策补经验（含止损单）。

    默认 `dry_run=true`：这条路径要烧 LLM（每条经验一次调用），
    必须显式确认才会真写。与 `/api/analysis/learn` 同一纪律。
    """
    try:
        import self_evolution as evo
        import paper_trading
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "error": f"自进化模块不可用: {exc}"}
    n = max(1, min(int(max_rows or 20), 100))
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(evo._BACKFILL_SQL, (n,))
        cands = []
        for r in cur.fetchall():
            d = dict(r)
            cands.append({"id": d.get("id"), "code": d.get("code"),
                          "settle_date": str(d.get("settle_date") or ""),
                          "exit_kind": evo._classify_exit(d),
                          "alpha": (None if d.get("alpha_return") is None
                                    else round(float(d["alpha_return"]) * 100, 2))})
    if dry_run:
        return {"ok": True, "dry_run": True, "candidates": len(cands),
                "detail": cands,
                "hint": "加 ?dry_run=false 真执行（每条经验烧一次 LLM）"}
    conf = _conf_section("paper")
    deps = _paper_deps(conf)
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        res = evo.backfill(cur, paper_trading._llm_call, max_rows=n,
                           keep_per_ticker=int(conf.get("keep_per_ticker", 30)))
        cur.execute("SELECT count(*) AS n FROM sa_paper_reflections")
        res["lessons_total"] = int(cur.fetchone()["n"])
        conn.commit()
    res["added_count"] = len(res.get("added") or [])
    res["failed_count"] = len(res.get("failed") or [])
    return {"ok": True, "dry_run": False, **res}


@app.post("/api/evo/next-focus")
def evo_next_focus(dry_run: bool = True):
    """Curriculum 角色：根据已平仓的成败结构，选出**下一轮**要重点练的薄弱点。

    RSIAgent 原文对 Curriculum 的三条约束，这里都照做了：
      - 只输出「练什么」，**不评价任何一笔交易对错**
      - **不修改已有规则**（只写 `sa_evo_focus`）
      - 样本不足就明说「样本不足，暂不调整」→ 此时**不写库**

    默认 dry_run：这条要烧一次 LLM。
    """
    try:
        import self_evolution as evo
        import paper_trading
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "error": f"自进化模块不可用: {exc}"}
    conf = {**evo.DEFAULTS, **(_conf_section("paper").get("self_evolution") or {})}
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        stats = evo.outcome_stats(cur)
        stranded = evo.stranded_rows(cur)
        min_n = int(conf.get("min_samples_focus", 3))
        enough = stats["with_alpha"] >= min_n
        prompt_user = (
            f"已平仓决策样本 {stats['total']} 笔（其中 {stats['with_alpha']} 笔有基准 alpha）。\n"
            f"跑赢基准 {stats['wins']} 笔、跑输 {stats['losses']} 笔，"
            f"平均超额收益 {stats['avg_alpha'] if stats['avg_alpha'] is not None else '—'}%。\n"
            f"最差 {stats['worst'] if stats['worst'] is not None else '—'}%，"
            f"最好 {stats['best'] if stats['best'] is not None else '—'}%。\n"
            f"另有 {len(stranded)} 笔已超期却仍未平仓（论点未破被无限续持）。\n")
    if not enough:
        return {"ok": True, "skipped": True,
                "reason": f"有基准 alpha 的样本仅 {stats['with_alpha']} 笔"
                          f"（门槛 {min_n}），样本不足，暂不调整",
                "stats": stats, "stranded": len(stranded)}
    if dry_run:
        return {"ok": True, "dry_run": True, "stats": stats,
                "stranded": len(stranded), "prompt_input": prompt_user,
                "hint": "加 ?dry_run=false 真调用 Curriculum（烧一次 LLM）"}
    try:
        raw = paper_trading._llm_call(evo.CURRICULUM_PROMPT, prompt_user)
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "error": f"Curriculum 调用失败: {exc}"}
    focus = evo.parse_focus(raw)
    if not focus:
        return {"ok": True, "stored": False, "raw": raw[:500],
                "reason": "未能解析出 FOCUS 行，不写库（宁缺毋滥）"}
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            stored = evo.store_focus(cur, focus, stats)
            conn.commit()
        except Exception as exc:                   # noqa: BLE001
            conn.rollback()
            return {"ok": False, "error": f"focus 写入失败: {exc}"}
    return {"ok": True, "stored": bool(stored), "focus": focus,
            "raw": raw[:500], "stats": stats}


@app.get("/api/evo/focus")
def evo_focus(limit: int = 20):
    """Curriculum 历史：每轮选出的「下一轮重点关注什么」。"""
    try:
        import self_evolution as evo
    except Exception as exc:                       # noqa: BLE001
        return {"ok": False, "error": f"自进化模块不可用: {exc}"}
    n = max(1, min(int(limit or 20), 100))
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            cur.execute("SELECT focus_date, focus_text, stats_json "
                        "FROM sa_evo_focus ORDER BY focus_date DESC, id DESC "
                        "LIMIT %s", (n,))
            rows = [dict(r) for r in cur.fetchall()]
        except Exception as exc:                   # noqa: BLE001
            conn.rollback()
            rows = []
            return {"ok": False, "error": str(exc)}
    return {"ok": True, "focus": rows}


# ---------------- 机构信号（institution_signals.py） ----------------

def _inst_conf() -> dict:
    """机构信号配置。默认全部关闭（注入决策 = 改决策口径）。"""
    try:
        import institution_signals as inst
    except Exception as exc:                          # noqa: BLE001
        return {"enabled": False, "error": str(exc)}
    return {**inst.DEFAULTS, **(_conf_section("paper").get("inst_signals") or {})}


@app.get("/api/inst/signals/{code}")
def inst_signals(code: str):
    """某只票的机构信号块（与注入决策的文本**逐字相同**，便于页面核对）。

    用这条接口可以直接回答「模型到底看到了什么」——注入是不可见的，
    而这里的每一行都是决策上下文里真实出现的内容。
    """
    try:
        import institution_signals as inst
    except Exception as exc:                          # noqa: BLE001
        return {"ok": False, "error": f"机构信号模块不可用: {exc}"}
    conf = _inst_conf()
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        text = inst.build_injection(cur, code, conf=conf)
    return {"ok": True, "code": code, "enabled": bool(conf.get("enabled")),
            "conf": conf, "text": text}


@app.get("/api/inst/overview")
def inst_overview(limit: int = 60):
    """机构信号库现状 + 最近的成分调入/调出（这个端点让「库里到底有没有数据」可见）。"""
    try:
        import institution_signals as inst
    except Exception as exc:                          # noqa: BLE001
        return {"ok": False, "error": f"机构信号模块不可用: {exc}"}
    n = max(1, min(int(limit or 60), 500))
    out: dict = {"ok": True, "conf": _inst_conf()}
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            cur.execute("SELECT code, count(*) n, max(report_date) newest, "
                        "max(report_date) FILTER (WHERE report_date >= "
                        "  date_trunc('day', now()) - interval '30 days') recent30 "
                        "FROM sa_analyst_rating GROUP BY code ORDER BY recent30 "
                        "DESC NULLS LAST, n DESC LIMIT %s", (n,))
            out["ratings"] = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT code, count(*) n, max(period) newest, "
                        "count(*) FILTER (WHERE htype='社保') shebao "
                        "FROM sa_holder_inst GROUP BY code ORDER BY newest DESC "
                        "LIMIT %s", (n,))
            out["holders"] = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT index_code, max(snap_date) newest, count(*) n "
                        "FROM sa_index_cons GROUP BY index_code ORDER BY index_code")
            out["indexes"] = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT index_code, code, direction, prev_date, new_date, "
                        "prev_count, new_count FROM sa_index_cons_change "
                        "ORDER BY new_date DESC, index_code LIMIT 200")
            out["changes"] = [dict(r) for r in cur.fetchall()]
        except Exception as exc:                      # noqa: BLE001
            conn.rollback()
            out["error"] = str(exc)
    return out


@app.post("/api/inst/refresh")
def inst_refresh():
    """手动跑一轮采集。**很慢**（研报 ~1.5s/只 + 指数快照 ~10s/个），页面要转圈。"""
    try:
        import institution_signals as inst
    except Exception as exc:                          # noqa: BLE001
        raise HTTPException(502, f"机构信号模块不可用: {exc}")
    conf = _inst_conf()
    return {"ok": True, **inst.run_once({"get_conn": get_conn}, conf)}


# ---------------- 公众号语义检索（mp_retrieval） ----------------

def _mpr_conf() -> dict:
    """paper.mp_retrieval 段 + 模块默认值。"""
    try:
        import mp_retrieval as mpr
        base = dict(mpr.DEFAULTS)
    except Exception:                                 # noqa: BLE001
        base = {"enabled": False, "topk": 6, "days": 14}
    return {**base, **(_conf_section("paper").get("mp_retrieval") or {})}


def _mpr_index_status() -> dict:
    """索引现状。查不到 Milvus 时**不报错**，只说不可用 ——
    开关要能显示「为什么没生效」，而不是给用户一个 500。"""
    try:
        import mp_retrieval as mpr
        return mpr.index_status(_mpr_conf(), deps={"get_conn": get_conn})
    except Exception as exc:                          # noqa: BLE001
        return {"exists": False, "rows": 0, "error": str(exc)[:200]}


@app.get("/api/mp-retrieval/config")
def mp_retrieval_config_get():
    """公众号检索的开关与索引现状（页面用来显示「现在到底有没有内容可检索」）。"""
    return {"ok": True, "conf": _mpr_conf(), "index": _mpr_index_status()}


class MprConfIn(BaseModel):
    enabled: bool | None = None
    topk: int | None = None
    days: int | None = None


@app.post("/api/mp-retrieval/config")
def mp_retrieval_config_post(body: MprConfIn):
    """保存开关。写 paper.mp_retrieval.*（**嵌套**键，不是整段替换）。

    ⚠️ 走 conf_util.set_nested_key 而不是 replace_or_append_section：paper 段里
    还有几十个别的配置，整段重写会把没在界面上出现的键全抹掉
    （AGENTS.md 记的「保存调度设置抹掉 mp.auth」那一类事故）。
    """
    ops = []
    if body.enabled is not None:
        ops.append(("mp_retrieval.enabled", bool(body.enabled)))
    for key, lo, hi in (("topk", 1, 20), ("days", 1, 180)):
        val = getattr(body, key)
        if val is None:
            continue
        val = int(val)
        if not lo <= val <= hi:
            raise HTTPException(400, f"mp_retrieval.{key} 需在 {lo}~{hi} 之间")
        ops.append((f"mp_retrieval.{key}", val))
    if not ops:
        raise HTTPException(400, "没有要保存的字段")
    with conf_util.WRITE_LOCK:
        for dotted, value in ops:
            conf_util.set_nested_key(CONFIG_FILE, "paper", dotted, value)
    print(f"[mpret] 页面改了: {', '.join(f'{k}={v}' for k, v in ops)}", flush=True)
    return {"ok": True, "conf": _mpr_conf(), "written": [k for k, _ in ops]}


@app.get("/api/mp-retrieval/query")
def mp_retrieval_query(q: str = "", code: str = "", name: str = "",
                       topk: int = 0, days: int = 0):
    """手工检索一句。**这是判断「开关有没有用」最直接的办法** —— 直接看会喂什么。

    给了 code+name 就走 `build_context`，返回的 `text` 就是**决策上下文里那一段原文**
    （逐字相同）；只给 q 就返回原始命中列表。
    """
    try:
        import mp_retrieval as mpr
    except Exception as exc:                          # noqa: BLE001
        raise HTTPException(502, f"检索模块不可用: {exc}")
    conf = _mpr_conf()
    if code and name:
        with get_conn() as conn:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            text = mpr.build_context(cur, code, name, conf=conf,
                                      topk=topk or None, days=days or None)
        return {"ok": True, "mode": "context", "code": code, "name": name,
                "conf": conf, "text": text}
    q = (q or "").strip()
    if not q:
        raise HTTPException(400, "请给 q，或者给 code+name")
    rows = mpr.retrieve(q, code=code or None, topk=topk or 8,
                        days=days or int(conf["days"]), conf=conf)
    return {"ok": True, "mode": "search", "q": q, "conf": conf,
            "hits": [{"title": r.get("title"), "mp_name": r.get("mp_name"),
                      "published_at": str(r.get("published_at") or ""),
                      "url": r.get("url"), "score": r.get("score"),
                      "text": (r.get("text") or "")[:600]} for r in rows]}


_mpr_reindex_state = {"running": False, "result": None, "started_at": ""}


@app.post("/api/mp-retrieval/reindex")
def mp_retrieval_reindex(drop: bool = False):
    """后台重建/增量索引。**不能同步跑**：全量 ~9 分钟，会把请求线程占死。"""
    if _mpr_reindex_state["running"]:
        return {"ok": False, "running": True, "message": "已有一次在建索引"}
    try:
        import mp_retrieval as mpr
    except Exception as exc:                          # noqa: BLE001
        raise HTTPException(502, f"检索模块不可用: {exc}")
    deps = {"get_conn": get_conn}
    _mpr_reindex_state.update(running=True, result=None,
                              started_at=datetime.now().strftime("%H:%M:%S"))

    def _run():
        t0 = time.time()
        try:
            res = mpr.index_articles(deps, conf=_mpr_conf(), drop=bool(drop))
            res["elapsed_s"] = round(time.time() - t0, 1)
            _mpr_reindex_state.update(running=False, result=res)
            print(f"[mpret] 页面触发索引完成: {res}", flush=True)
        except Exception as exc:                      # noqa: BLE001
            _mpr_reindex_state.update(running=False,
                                       result={"error": str(exc)[:300]})
            traceback.print_exc()

    threading.Thread(target=_run, name="mp_reindex", daemon=True).start()
    return {"ok": True, "started": True, "drop": bool(drop)}


@app.get("/api/mp-retrieval/reindex")
def mp_retrieval_reindex_status():
    return {"ok": True, **_mpr_reindex_state,
            "index": _mpr_index_status()}


def _inst_loop():
    """机构信号守护线程：按 interval_minutes 跑一轮采集（默认 0=关）。

    每天只该跑一次的东西不必跑更勤，所以默认 interval_minutes=0（关）；
    开着时建议 ≥180 分钟 —— 研报评级一天最多变一次，持仓是季报，
    指数成分虽然 T+1 会变但也不差这一天。
    """
    while True:
        try:
            conf = _inst_conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled") and interval > 0:
                import institution_signals as inst
                inst.run_once({"get_conn": get_conn}, conf)
                time.sleep(max(interval, 30) * 60)
            else:
                time.sleep(600)
        except Exception as exc:                       # noqa: BLE001
            print(f"[inst] loop error: {exc}", flush=True)
            time.sleep(600)


@app.get("/api/paper/cycles")
def paper_cycles(trade_date: str = "", limit: int = 40):
    """盘中判断轮次台账（哪天哪些 slot 跑过、判了多少、成交多少、耗时多少）。

    参数名刻意不叫 date：那会遮蔽 datetime.date，导致下面 isinstance 报
    TypeError（arg 2 must be a type）。明细聚合也必须在 with 块**内**跑 ——
    出块连接已关，再 execute 就是 500。
    """
    n = max(1, min(limit, 200))
    with get_conn() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        if trade_date:
            # 2026-11-20 时间戳升级：查询参数仍是日粒度，按 ::date 截断匹配
            cur.execute("SELECT * FROM sa_paper_cycles WHERE trade_date::date = %s::date "
                        "ORDER BY slot LIMIT %s", (trade_date, n))
        else:
            cur.execute("SELECT * FROM sa_paper_cycles "
                        "ORDER BY trade_date DESC, slot LIMIT %s", (n,))
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            for k, v in list(d.items()):
                if isinstance(v, _DT_TYPES):
                    d[k] = v.isoformat()
            # 该轮实际写出的决策明细，便于网页展开看
            cur.execute("""SELECT side, status, count(*) AS n FROM sa_paper_trades
                           WHERE trade_date = %s AND slot = %s
                           GROUP BY side, status ORDER BY side, status""",
                        (r["trade_date"], r["slot"]))
            d["breakdown"] = [{"side": x["side"], "status": x["status"], "n": x["n"]}
                              for x in cur.fetchall()]
            rows.append(d)
    return {"items": rows}


# ---- 模拟盘策略对照的请求模型 ----
# 必须定义在端点之前：FastAPI 在装饰时就求值注解，定义在后面会直接 NameError 起不来。
class PaperStrategyBindIn(BaseModel):
    code: str = Field(min_length=1, max_length=8)
    strategy_id: int
    note: str = Field(default="", max_length=200)


class PaperStrategyToggleIn(BaseModel):
    enabled: bool


# ---- 策略库采集 ----
class SandboxRunIn(BaseModel):
    post_id: str = Field(default="", max_length=64,
                         description="跑哪篇文章的源码；留空则取克隆数最高的那篇")
    start: str = Field(default="2024-01-01", max_length=10)
    end: str = Field(default="", max_length=10,
                     description="留空 = 数据里最后一天")
    cash: float = Field(default=1_000_000, gt=0)
    limit_codes: int = Field(default=400, ge=1, le=3000,
                             help="最多切多少只。宽基/微盘类策略需要大截面，"
                                  "但切片太大会拖慢上传")
    where: str = Field(default="local", pattern="^(local|container)$",
                       description="local=无隔离快速试错；container=完整隔离，"
                                  "结果才建议落库")
    timeout: int = Field(default=300, ge=10, le=1800)
    save: bool = Field(default=True, description="是否写进 sa_backtest_run")


class SandboxBatchIn(BaseModel):
    limit: int = Field(default=3, ge=1, le=20)
    start: str = Field(default="2024-01-01", max_length=10)
    end: str = Field(default="", max_length=10)
    limit_codes: int = Field(default=400, ge=1, le=3000)
    where: str = Field(default="local", pattern="^(local|container)$")
    save: bool = Field(default=False)
    only_ok_syntax: bool = Field(default=True,
                                help="只跑 syntax_state='ok' 的。作者分段贴的那种"
                                     "（fragment）机械拼接跑不出有意义的结果")


class SandboxPrecheckIn(BaseModel):
    post_id: str = Field(default="", max_length=64)
    start: str = Field(default="2024-01-01", max_length=10)
    end: str = Field(default="", max_length=10)
    limit_codes: int = Field(default=400, ge=1, le=3000)


class JqExtractIn(BaseModel):
    post_id: str = Field(default="", max_length=64)
    limit: int = Field(default=3, ge=1, le=20)
    force: bool = Field(default=False,
                        description="已抽过也重抽（内容没变时不重复入队）")


class JqEnqueueIn(BaseModel):
    pages: int = Field(default=1, ge=1, le=50)
    limit: int = Field(default=20, ge=1, le=100)
    cate: int = Field(default=3, ge=0, le=9)
    type_: str = Field(default="isNew", max_length=20)


class JqFetchIn(BaseModel):
    limit: int = Field(default=20, ge=1, le=200)
    only_with_code: bool = Field(
        default=False,
        description="只抓列表摘要就带代码块的。快但会漏很多 —— "
                    "实测摘要被截断，60 篇里 0 篇在摘要带代码，所以默认 False 才对")
    with_replies: bool = Field(
        default=True,
        description="连评论区一起抓。抽取质量直接靠它（别人贴的改进版、"
                    "失效场景实测、作者补的参数），关掉只省请求不建议")


class StrategyDailyRunIn(BaseModel):
    """手动触发一次策略试运行（受咨询锁保护，与守护线程互斥）。"""
    only: list[str] | None = Field(
        default=None, description="只跑这些 article_id；不给则跑所有候选")
    force: bool = Field(
        default=False,
        description="忽略「今天跑过 / 没到点」的去重。不会绕过咨询锁")
    min_score: int | None = Field(
        default=None, ge=0, le=100, description="覆盖 portable_score 门槛")


# ---- 本地行情 / 回测 ----
class KlineSyncIn(BaseModel):
    codes: list[str] = Field(min_length=1, max_length=200)
    years: float = Field(default=3.0, gt=0, le=20)


class BacktestIn(BaseModel):
    universe: list[str] = Field(min_length=1, max_length=100)
    start: str = Field(min_length=8, max_length=10)
    end: str = Field(min_length=8, max_length=10)
    hold_days: int = Field(default=5, ge=1, le=250)
    rebalance: str = Field(default="period")     # period/daily/never
    init_cash: float = Field(default=1000000.0, gt=0)
    benchmark: str = Field(default="", max_length=8)
    save: bool = Field(default=True, description="是否把结果落库（可做验证图）")


# ---- 挖新股（discover）的请求模型 ----
class DiscoverRosterIn(BaseModel):
    pass          # 目前无参，留着以后加「只刷某个市场」


class DiscoverMineIn(BaseModel):
    hours: int | None = Field(default=None, ge=1, le=720,
                              description="回看多少小时；留空用配置值")
    auto_add: bool = Field(default=True, description="跑完是否按门槛自动加自选")
    dry_run: bool = Field(default=False, description="只报告不加自选")


class DiscoverAutoAddIn(BaseModel):
    dry_run: bool = Field(default=True, description="默认只看会加哪些，不真加")


class DiscoverDecideIn(BaseModel):
    code: str = Field(min_length=1, max_length=8)
    action: str = Field(description="promote=加自选 / dismiss=忽略 / reset=放回候选池")
    note: str = Field(default="", max_length=255)


@app.get("/api/paper/strategies")
def paper_strategies_list():
    """可用的止盈/止损策略 + 已挂到模拟持仓上的绑定 + 扫描运行态。"""
    d = paper_strategy.list_bindings(_paper_strategy_deps())
    sc = (_conf_section("paper") or {}).get("strategy") or {}
    d["runtime"] = dict(_paper_strategy_state)
    d["schedule"] = {
        "scan_enabled": bool(sc.get("scan_enabled", True)),
        "scan_interval_minutes": int(sc.get("scan_interval_minutes", 30) or 30),
        "note": "独立守护线程 sa_paper_strategy，不依赖 paper.enabled / 交易时段 / LLM；"
                "服务启动即扫一轮，之后按间隔循环。价格不变时幂等。",
    }
    return d


@app.post("/api/paper/strategies/preset")
def paper_strategies_preset():
    """写入预置的三套策略（保守/标准/激进）。已存在同名则跳过。"""
    return {"ok": True, "added": paper_strategy.ensure_preset()}


@app.post("/api/paper/strategies/bind")
def paper_strategy_bind(body: PaperStrategyBindIn):
    """给某只票挂上策略（影子模式：只记录，不真卖、不动现金）。"""
    try:
        return paper_strategy.bind(_paper_strategy_deps(),
                                   body.code, body.strategy_id, body.note or "")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.patch("/api/paper/strategies/bind/{bid}")
def paper_strategy_toggle(bid: int, body: PaperStrategyToggleIn):
    """临时停用/恢复一条绑定（保留历史影子卖出，不删）。"""
    ok = paper_strategy.set_enabled(_paper_strategy_deps(), bid, body.enabled)
    if not ok:
        raise HTTPException(404, "绑定不存在")
    return {"ok": True, "enabled": body.enabled}


@app.delete("/api/paper/strategies/bind/{bid}")
def paper_strategy_unbind(bid: int):
    ok = paper_strategy.unbind(_paper_strategy_deps(), bid)
    if not ok:
        raise HTTPException(404, "绑定不存在")
    return {"ok": True}


@app.get("/api/paper/strategy-compare")
def paper_strategy_compare(code: str = ""):
    """策略对照：策略卖 vs 持有到今天 vs LLM 实际怎么卖。"""
    return paper_strategy.compare(_paper_strategy_deps(), code=code)


@app.get("/api/paper/adopted-strategies")
def paper_adopted_strategies(include_rejected: bool = False):
    """模拟盘这边「已采纳的外部策略」。

    为什么这一栏是空的也要有：paper_strategy 那一套（sa_strategies /
    sa_paper_strategy_bindings）只支持 6 种**卖出**策略（移动止盈、回撤止盈、
    固定止盈、分批、止损、时间止盈）。聚宽社区策略是**选股**逻辑 ——
    决定买哪只、什么时候买 —— 两者不在一个维度上，硬塞进 sa_strategies 会
    得到一个语义错误的绑定（把「选股」当成「卖出条件」）。

    所以采纳走另一条路：沙箱验证通过 → 写 sa_strategy_def
    （portable_score 打分、enabled=TRUE 表示采纳）→ 这里列出来。
    enabled=TRUE 只代表「验证结论可信、值得作为选股参考」，**不代表它已经在
    替你下单**。真要让它参与模拟盘选股，需要另外把它编译成 sa_strategies
    能表达的规则形态（runnable='rules'），那是另一件事。

    include_rejected=true 时把被否决的也列出来，附否决原因 —— 「为什么不
    用它」和「为什么用它」一样需要留痕。
    """
    sql = """SELECT s.id, s.name, s.article_id, s.runnable, s.portable_score,
                    s.enabled, s.note, s.created_at,
                    (SELECT max(r.created_at) FROM sa_backtest_run r
                      WHERE r.strategy_id = s.id) AS last_run,
                    (SELECT br.total_return FROM sa_backtest_run br
                      WHERE br.strategy_id = s.id
                      ORDER BY br.id DESC LIMIT 1) AS total_return,
                    (SELECT br.annual_return FROM sa_backtest_run br
                      WHERE br.strategy_id = s.id
                      ORDER BY br.id DESC LIMIT 1) AS annual_return,
                    (SELECT br.max_drawdown FROM sa_backtest_run br
                      WHERE br.strategy_id = s.id
                      ORDER BY br.id DESC LIMIT 1) AS max_drawdown,
                    (SELECT br.sharpe FROM sa_backtest_run br
                      WHERE br.strategy_id = s.id
                      ORDER BY br.id DESC LIMIT 1) AS sharpe,
                    s.universe
             FROM sa_strategy_def s
             WHERE (%s OR s.enabled)
             ORDER BY s.enabled DESC, s.portable_score DESC, s.id DESC
             LIMIT 50"""
    # ⚠️ 这里踩了**两个**叠加的坑，都靠「真发一次查询 + 断言行数」逮到：
    #
    # ① 列名被塞进参数位。原写法 `WHERE (%s = '' OR %s)` 传
    #    ("FALSE", "s.enabled") —— 第二个 %s 是列名却被参数化，psycopg2 渲染成
    #    带引号的字面量 `'s.enabled'`，Postgres 当 boolean 解析 →
    #    `invalid input syntax for type boolean` → 500。而且**两个分支都坏**：
    #    include_rejected=True 时渲染成 `('TRUE' = '' OR 'TRUE')`，同样把 'TRUE'
    #    当字符串字面量。也就是说这个端点从来没成功返回过一次。
    #    教训：**列名永远不能走参数位**，参数位只放值。
    #
    # ② 修完①还写反过一次布尔：一度传 `not include_rejected`，于是
    #    include_rejected=True 渲染成 `WHERE (FALSE OR s.enabled)` = 只留已采纳的
    #    —— 不抛异常、返回 200，但**恒 0 行**（库里一条都没采纳过）。这种
    #    「不炸但空」比 500 难发现得多，只有断言 `True 分支必须有行` 才逮得到。
    #    而当时我写的测试断言**也是同一个错误预期**，照常 PASS ——
    #    测试和代码一起错，是「看着通过」最阴的形态。
    #
    #    语义钉死（别再靠猜）：include_rejected=True → 全都要（TRUE OR ...）；
    #    False → 只要已采纳（FALSE OR s.enabled → 即 s.enabled）。
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET statement_timeout='20s'")
        cur.execute(sql, (include_rejected,))
        rows = cur.fetchall()
    items = []
    for r in rows:
        (sid, name, aid, runnable, score, enabled, note, created, last_run,
         tr, ar, mdd, sh, universe) = r
        # universe 可能是 NULL（老行）或 JSON 数组；一律给前端 list，
        # 免得前端拿到 null 还要写两套判空。
        pool = universe if isinstance(universe, list) else []
        items.append({
            "id": sid, "name": name, "article_id": aid,
            "runnable": runnable, "portable_score": score,
            "enabled": bool(enabled), "note": note,
            "created_at": str(created or ""), "last_run": str(last_run or ""),
            "total_return": _pct_or_none(tr), "annual_return": _pct_or_none(ar),
            "max_drawdown": _pct_or_none(mdd), "sharpe": sh,
            "universe": pool, "universe_n": len(pool),
            "drives_paper": False,      # 仍不直接下单；信号进决策走 paper.strategy_inject
        })
    return {"n": len(items), "items": items,
            "adopted": sum(1 for i in items if i["enabled"]),
            "hint": "已采纳=验证通过、可作选股参考；不等于已在替你下单。"}


@app.post("/api/paper/adopted-strategies/{sid}/to-watchlist")
def adopted_strategy_to_watchlist(sid: int):
    """把某条已登记策略的**股票池**（universe）批量加进自选。

    为什么这条路能通（前提已实测，不是猜的）：模拟盘 `run_decisions` 的候选池
    就是 `sa_watchlist` —— `paper_trading.py:1095`
    `SELECT code, name FROM sa_watchlist ORDER BY code`。所以「让策略参与模拟盘」
    当前最短的路径是把它的 universe 写进自选：**不改 schema、不改交易逻辑**。

    ⚠️ 但必须说清楚它**不等于策略在替你决策**：写进去的只是策略**自己声明的
    股票池**，买不买、何时买、何时卖仍由 run_decisions 的 LLM 决策 + 那 6 种
    卖出规则决定。聚宽策略是「选股」逻辑、sa_strategies 只支持「卖出」kind，
    两者不在一个维度（见 paper_adopted_strategies 的 docstring）。

    三个实现要点：
    1. **必须后端批量**：`fetch_quotes` 是批量接口（一次请求带全部 A股代码，
       app.py:791）。前端逐个调 `POST /api/watchlist` 会变成 N 次行情请求。
    2. **单个代码不许中断整批**：universe 里混一个格式非法/行情取不到的代码，
       不能导致整批加不进去 —— 分开报 added / already / invalid / no_quote。
    3. **`ON CONFLICT DO NOTHING` 而非 DO UPDATE**：POST /api/watchlist 那个
       是「编辑单只」语义，会覆盖 note/keywords；批量引用绝不能把用户已有的
       备注和关键词洗掉。
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT name, universe, enabled FROM sa_strategy_def WHERE id=%s",
                    (sid,))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, f"没有 id={sid} 的策略")
    name, universe, enabled = row
    if not isinstance(universe, list) or not universe:
        raise HTTPException(400, f"策略「{name}」没声明股票池（universe 为空），无从加入")

    # ① 规范化：非法格式逐个记账，不让一个坏码中断整批
    codes, invalid = [], []
    for raw in universe:
        s = str(raw or "").strip()
        try:
            codes.append(_normalize_code(s))
        except HTTPException:
            invalid.append(s or "(空)")
    codes = list(dict.fromkeys(codes))          # 去重、保持原顺序
    if not codes:
        raise HTTPException(400, f"universe 里没有可识别的 A股/港股代码：{universe}")

    # ② 一次行情请求验活（顺便拿到 name，入库要写）
    quotes = fetch_quotes(codes)
    alive, no_quote = {}, []
    for c in codes:
        q = quotes.get(c) or {}
        if q.get("error") or not q.get("name"):
            no_quote.append({"code": c, "reason": q.get("error") or "行情未返回"})
        else:
            alive[c] = q["name"]

    # ③ 插入：先看哪些已在自选里，避免把用户已有条目当「新增」报数
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT code FROM sa_watchlist WHERE code = ANY(%s)",
                    (list(alive),))
        existing = {r[0] for r in cur.fetchall()}
        fresh = [c for c in alive if c not in existing]
        if fresh:
            note = f"来自策略「{name}」股票池"
            cur.executemany(
                "INSERT INTO sa_watchlist (code, name, note, keywords, "
                "keywords_pos, keywords_neg) VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (code) DO NOTHING",
                [(c, alive[c], note, "", "", "") for c in fresh])
        conn.commit()

    return {
        "strategy_id": sid, "name": name, "enabled": bool(enabled),
        "pool": len(universe),
        "added": len(fresh), "already": len(existing),
        "invalid": invalid, "no_quote": no_quote,
        "added_codes": fresh,
        "hint": "已加进自选 = 模拟盘候选池；买不买仍由 run_decisions 决策，"
                "不等于该策略在替你下单。",
    }


@app.get("/api/paper/strategy-scorecard")
def paper_strategy_scorecard(days: int = 30):
    """策略使用记分卡（只读）：回答「哪些策略真的在影响决策」。

    三块：① 卖出策略侧（绑定/触发/影子盈亏/胜率）；② 近期触发 + 信号后
    7 个自然日内组合实际有没有卖同一只票；③ 聚宽库侧（采纳/沙箱/回测/自选引入）。
    只读聚合，不改任何交易行为。
    """
    with get_conn() as conn, conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        return paper_strategy.scorecard(cur, days=days)


# ---------- 聚宽策略每日结论（只出结论、绝不下单）----------
# 与「复现策略收益」是两件事：这里只回答「按这套策略，最后一个交易日实际
# 怎么调仓、折到你的账户是多少」。全模块没有任何下单路径。

_SD_STATE_LOCK = threading.RLock()
_SD_STATE = {"running": False, "run_id": "", "started_at": "",
             "finished_at": "", "result": None, "error": ""}


def _sd_state(**kw) -> dict:
    with _SD_STATE_LOCK:
        if kw:
            _SD_STATE.update(kw)
        return dict(_SD_STATE)


def _sd_deps() -> dict:
    return {"get_conn": get_conn}


def _sd_run_bg(conf, only, force):
    """后台跑一轮。**不在外层持锁跑** —— 互斥由 `run_all` 的 PG 咨询锁
    （918273647）保证，这里只做「本进程不叠两个」的簿记。

    `rows` 不留在状态里：它和 `GET /api/strategy/daily` 的 latest 是同一份
    数据，留在内存里只会让轮询响应翻倍。
    """
    try:
        if not force:
            due = strategy_daily.should_run(_sd_deps(), conf)
            if not due.get("due"):
                _sd_state(running=False,
                          finished_at=datetime.now().isoformat(timespec="seconds"),
                          result={"ok": False, "skipped": True,
                                  "reason": due.get("reason") or "未到运行时间"})
                return
        res = strategy_daily.run_all(_sd_deps(), conf, only or None)
        res = res if isinstance(res, dict) else {"ok": False, "reason": "返回值异常"}
        slim = {k: v for k, v in res.items() if k != "rows"}
        slim["n_rows"] = len(res.get("rows") or [])
        _sd_state(running=False,
                  finished_at=datetime.now().isoformat(timespec="seconds"),
                  run_id=str(res.get("run_id") or ""), result=slim)
    except Exception as exc:                     # noqa: BLE001
        print(f"[strategy_daily] 手动运行失败: {exc}", flush=True)
        _sd_state(running=False,
                  finished_at=datetime.now().isoformat(timespec="seconds"),
                  error=str(exc)[:300],
                  result={"ok": False, "reason": "运行异常：%s" % str(exc)[:300]})


@app.get("/api/strategy/daily")
def strategy_daily_get(runs: int = 20, limit: int = 200):
    """策略每日结论（只读）：轮次台账 + 逐策略最新结论 + 手动运行状态。"""
    conf = _conf_section("strategy_daily") or {}
    min_score = conf.get("min_score")
    if min_score is None:
        min_score = strategy_daily.DEFAULT_DAILY_CONF["min_score"]
    with get_conn() as conn, conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        run_rows = strategy_daily.load_runs(cur, max(1, min(runs, 90)))
        latest = strategy_daily.load_latest(cur, max(1, min(limit, 500)))
        universe = strategy_daily.load_universe(cur, min_score)
    return {"ok": True,
            "runs": run_rows,
            "latest": latest,
            "universe": universe,
            "conf": conf,
            "status_label": strategy_daily.STATUS_LABEL,
            "fail_status": list(strategy_daily.FAIL_STATUS),
            "state": _sd_state()}


@app.post("/api/strategy/daily/run")
def strategy_daily_run(body: StrategyDailyRunIn):
    """手动试运行一轮（后台跑，轮询 GET /api/strategy/daily 看结果）。

    为什么放后台：真跑一轮实测 383 秒（建切片 CSV 15MB + 上传 44MB +
    容器回测），同步请求必然超时。
    """
    with _SD_STATE_LOCK:
        if _SD_STATE.get("running"):
            return {"ok": False, "running": True,
                    "reason": "上一轮还在跑（%s）" % (_SD_STATE.get("run_id") or "未知")}
        _SD_STATE.update({
            "running": True, "run_id": "",
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "finished_at": "", "result": None, "error": ""})
    conf = dict(strategy_daily.DEFAULT_DAILY_CONF)
    conf.update({k: v for k, v in (_conf_section("strategy_daily") or {}).items()
                 if v is not None})
    # 手动点「试运行」是本人明确意图，不该被「每日自动调度是否开启」挡住
    # —— `enabled` 管的是守护线程要不要自己跑，不是禁止手动。
    conf["enabled"] = True
    if body.min_score is not None:
        conf["min_score"] = int(body.min_score)
    threading.Thread(target=_sd_run_bg, args=(conf, body.only, body.force),
                     daemon=True, name="sd-manual").start()
    return {"ok": True, "running": True,
            "hint": "已开始；轮询 GET /api/strategy/daily 看结果"}


# ---------- 策略库采集（聚宽社区，防重复爬取）----------

def _slib_deps() -> dict:
    return {"get_conn": get_conn, "conf": _conf_section("jq") or {}}


@app.get("/api/strategy-lib/stats")
def strategy_lib_stats():
    """采集统计：队列状态 / 已抓文章 / 有源码的 / 待抽取的。"""
    return strategy_crawler.stats(_slib_deps())


@app.post("/api/strategy-lib/enqueue")
def strategy_lib_enqueue(body: JqEnqueueIn):
    """抓聚宽社区列表页并入队。

    **防重复爬取就在这一步**：每条帖子算 url_hash（sha1），
    INSERT ... ON CONFLICT DO NOTHING —— 命中冲突说明之前见过，
    连详情请求都不会发。命中唯一键而不是「先查再插」是因为后者是竞态
    （两个进程同时插都会成功）。
    """
    return strategy_crawler.enqueue(_slib_deps(), pages=body.pages,
                                    limit=body.limit, cate=body.cate,
                                    type_=body.type_)


@app.post("/api/strategy-lib/fetch")
def strategy_lib_fetch(body: JqFetchIn):
    """取详情 + 源码并落库。

    正文和源码分开两次拿：列表的 content 是**截断摘要**（实测 123 字符，
    5 篇里 0 篇带代码块），完整正文和代码块只在 detailV2 里。
    评论区单独一次拿（with_replies，默认开）—— 抽取质量靠它。
    """
    return strategy_crawler.fetch_details(_slib_deps(), limit=body.limit,
                                         only_with_code=body.only_with_code,
                                         with_replies=body.with_replies)


@app.get("/api/strategy-lib/articles")
def strategy_lib_articles(has_code: bool = False, limit: int = 50,
                          offset: int = 0):
    """已抓文章列表（带是否含源码、是否待抽取）。"""
    sql = ("SELECT a.post_id, a.title, a.author, a.clone_count, a.reply_count,"
           " a.like_count, a.view_count, a.tags, a.published_at, a.url,"
           " length(a.content_text) AS chars, a.needs_reextract,"
           " (s.post_id IS NOT NULL) AS has_code, s.lines AS code_lines,"
           " s.origin AS code_origin, s.redacted, s.stub_sites,"
           " d.title_zh, d.portable_score"
           " FROM sa_strategy_article a"
           " LEFT JOIN sa_strategy_source s ON s.post_id = a.post_id"
           " LEFT JOIN sa_strategy_digest d ON d.article_id = a.post_id"
           " WHERE 1=1")
    args = []
    if has_code:
        sql += " AND s.post_id IS NOT NULL"
    sql += " ORDER BY a.clone_count DESC, a.like_count DESC LIMIT %s OFFSET %s"
    args += [int(limit), int(offset)]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        cols = [d[0] for d in cur.description]
        items = [dict(zip(cols, r)) for r in cur.fetchall()]
        for it in items:
            it["tags"] = it["tags"] if isinstance(it["tags"], list) else []
    return {"items": items, "n": len(items)}


@app.get("/api/strategy-lib/article")
def strategy_lib_article(post_id: str, with_code: bool = True):
    """单篇文章详情（可选带源码全文）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT * FROM sa_strategy_article WHERE post_id=%s",
                    (post_id,))
        r = cur.fetchone()
        if not r:
            raise HTTPException(404, "文章不存在（先抓详情）")
        art = dict(zip([d[0] for d in cur.description], r))
        cur.execute("SELECT lang, code, lines, origin, origin_author,"
                    " redacted, stub_sites, stub_reasons, n_blocks, blocks,"
                    " other_blocks"
                    " FROM sa_strategy_source WHERE post_id=%s", (post_id,))
        sr = cur.fetchone()
        src = dict(zip([d[0] for d in cur.description], sr)) if sr else None
        cur.execute("SELECT * FROM sa_strategy_digest WHERE article_id=%s",
                    (post_id,))
        dr = cur.fetchone()
        dig = dict(zip([d[0] for d in cur.description], dr)) if dr else None
    for k in ("tags",):
        if k in art and not isinstance(art[k], list):
            art[k] = json.loads(art[k] or "[]")
    if src:
        for k in ("other_blocks", "stub_reasons", "blocks"):
            if k in src and not isinstance(src[k], list):
                src[k] = json.loads(src[k] or "[]")
        if not with_code:
            src["code"] = src["code"][:2000] + "\n…(已截断)"
    if dig:
        for k in ("steps", "universe", "params", "perf_claimed", "applicable",
                  "unsuitable", "risk_notes", "dependencies", "extract_cost"):
            if k in dig and not isinstance(dig[k], (list, dict)):
                try:
                    dig[k] = json.loads(dig[k])
                except (TypeError, ValueError):
                    dig[k] = [] if k != "params" and k != "perf_claimed" \
                        and k != "extract_cost" else {}
    return {"article": art, "source": src, "digest": dig}


# ---------- LLM 结构化抽取（文章 -> 可落地的字段）----------

@app.post("/api/strategy-digest/extract")
def strategy_digest_extract(body: JqExtractIn):
    """用本地 LLM 把文章抽成结构化字段，落 sa_strategy_digest。

    抽哪几篇：
    - 传 post_id = 抽这一篇（不管队列状态）
    - 不传 = 认领队列里待抽的任务（FOR UPDATE SKIP LOCKED 原子认领，
      两个线程不会抽同一篇 —— 那等于白花钱）

    **每抽一篇真金白银**，所以做了三层省：
      1. 内容没变（content_hash 相同）且已抽过 -> 不入队（enqueue_extract 拦）
      2. 失败指数退避，连续 3 次失败标 skip，不再重试
      3. 不传 post_id 时一次最多认领 limit 篇
    """
    conf = llm_advisor.load_llm_conf()
    if not conf.get("api_key"):
        raise HTTPException(400, "没配 LLM api_key（配置页「🤖 Claude API」）")
    done, errs = [], []
    with get_conn() as conn:
        with conn.cursor() as cur:
            if body.post_id:
                if not SX.load_article(cur, body.post_id):
                    raise HTTPException(404, "文章不存在（先抓详情）")
                ids = [body.post_id]
            else:
                ids = SX.claim_batch(cur, body.limit)
                if not ids:
                    return {"ok": True, "extracted": 0,
                            "msg": "队列里没有待抽取的。先抓详情；"
                                    "内容没变化时不会重复入队"}
            for pid in ids:
                t0 = time.time()
                try:
                    art = SX.load_article(cur, pid)
                    src = SX.load_source(cur, pid)
                    reps = SX.load_replies(cur, pid)
                    system, user = SX.build_prompt(art, src, reps)
                    res, cost = SX.call_llm(system, user, conf)
                    d, comp = SX.save_digest(cur, pid, res, cost, conf["model"])
                    SX.mark_done(cur, pid)
                    done.append({"post_id": pid, "title_zh": d["title_zh"],
                                 "steps": len(d["steps"]),
                                 "portable_score": d["portable_score"],
                                 "completeness": comp,
                                 "needs_research": d["needs_research"],
                                 "perf_verified": d["perf_verified"],
                                 "truncated": bool(cost.get("truncated")),
                                 "tokens": cost.get("input_tokens", 0)
                                 + cost.get("output_tokens", 0),
                                 "secs": round(time.time() - t0, 1)})
                    print("[digest] %s -> %s（%d 步，%d 分，%d tok，%.0fs%s）"
                          % (pid[:10], d["title_zh"][:18], len(d["steps"]),
                             d["portable_score"],
                             cost.get("input_tokens", 0)
                             + cost.get("output_tokens", 0),
                             time.time() - t0,
                             "，被截断" if cost.get("truncated") else ""),
                          flush=True)
                except Exception as exc:          # noqa: BLE001
                    SX.mark_failed(cur, pid, str(exc))
                    errs.append({"post_id": pid, "error": str(exc)[:200]})
            conn.commit()
    return {"ok": not errs, "extracted": len(done), "items": done, "errors": errs}


@app.post("/api/strategy-digest/enqueue")
def strategy_digest_enqueue(body: JqExtractIn):
    """把已抓的文章排进抽取队列（force=true 时连已抽过的也重排）。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            if body.post_id:
                if not SX.load_article(cur, body.post_id):
                    raise HTTPException(404, "文章不存在")
                n = 1 if SX.enqueue_extract(cur, body.post_id,
                                            force=body.force) else 0
                conn.commit()
                return {"ok": True, "enqueued": n,
                        "msg": "" if n else "内容没变化且已抽过 —— 没重复排队"}
            sql = "SELECT post_id FROM sa_strategy_article"
            args: list = []
            if not body.force:
                sql += " WHERE needs_reextract"
            if only_runnable_cfg():
                # 只排「有完整源码」的：脱敏帖的函数体是空的，抽出来的
                # 实现步骤价值低，而且一样要花钱
                sql += (" AND post_id IN (SELECT post_id FROM sa_strategy_source"
                        " WHERE NOT redacted)")
            sql += " ORDER BY clone_count DESC LIMIT %s"
            args.append(max(1, body.limit) * 10)
            cur.execute(sql, args)
            n = 0
            for (pid,) in cur.fetchall():
                if SX.enqueue_extract(cur, pid, force=body.force):
                    n += 1
            conn.commit()
    return {"ok": True, "enqueued": n}


def only_runnable_cfg() -> bool:
    """配置「只抽有完整源码的」。读不出来就当 False（全抽）。"""
    try:
        return bool((_conf_section("jq") or {}).get("extract", {}).get(
            "only_runnable", True))
    except Exception:                       # noqa: BLE001
        return True


@app.get("/api/strategy-digest/list")
def strategy_digest_list(limit: int = 50, offset: int = 0, min_score: int = 0,
                         needs_research: bool = False, has_code: bool = False,
                         q: str = ""):
    """抽好的摘要列表（前端「策略库」页用）。

    默认按 portable_score 降序 —— 我要的是「最可能能搬进模拟盘的」排最前，
    不是「最新抓的」。
    """
    sql = ("SELECT d.article_id, a.title, a.author, a.url, a.clone_count,"
           " d.title_zh, d.summary, d.strategy_type, d.portable_score,"
           " d.portable_why, d.perf_claimed, d.perf_verified, d.applicable,"
           " d.unsuitable, d.risk_notes, d.completeness, d.needs_research,"
           " d.uncertainty, d.research_hint, d.extract_at, d.extract_model,"
           " (s.post_id IS NOT NULL) AS has_code, s.lines AS code_lines,"
           " s.redacted, s.n_blocks"
           " FROM sa_strategy_digest d"
           " JOIN sa_strategy_article a ON a.post_id = d.article_id"
           " LEFT JOIN sa_strategy_source s ON s.post_id = d.article_id"
           " WHERE d.portable_score >= %s")
    args: list = [int(min_score)]
    if needs_research:
        sql += " AND d.needs_research"
    if has_code:
        sql += " AND s.post_id IS NOT NULL AND NOT s.redacted"
    if q:
        sql += (" AND (a.title ILIKE %s OR d.title_zh ILIKE %s"
                " OR d.summary ILIKE %s)")
        args += ["%%%s%%" % q] * 3
    sql += (" ORDER BY d.portable_score DESC, a.clone_count DESC"
            " LIMIT %s OFFSET %s")
    args += [int(limit), int(offset)]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        cols = [c[0] for c in cur.description]
        items = [dict(zip(cols, r)) for r in cur.fetchall()]
    for it in items:
        for k in ("perf_claimed", "applicable", "unsuitable", "risk_notes"):
            if k in it and not isinstance(it[k], (list, dict)):
                try:
                    it[k] = json.loads(
                        it[k] or ("{}" if k == "perf_claimed" else "[]"))
                except (TypeError, ValueError):
                    it[k] = {} if k == "perf_claimed" else []
    return {"items": items, "n": len(items)}


@app.get("/api/strategy-digest/queue")
def strategy_digest_queue():
    """抽取队列状态（前端显示进度 / 失败原因）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT state, count(*) FROM sa_strategy_extract_queue"
                    " GROUP BY state")
        q = {r[0]: r[1] for r in cur.fetchall()}
        cur.execute("SELECT article_id, state, try_count, left(last_error, 160)"
                    " FROM sa_strategy_extract_queue"
                    " WHERE state IN ('failed','skip')"
                    " ORDER BY updated_at DESC LIMIT 20")
        cols = [c[0] for c in cur.description]
        bad = [dict(zip(cols, r)) for r in cur.fetchall()]
    return {"queue": q, "problems": bad}


def _sandbox_slice(post_id: str, start: str, end: str, limit_codes: int
                   ) -> dict:
    """准备一次沙箱运行所需的材料：源码 + 标的清单 + 区间。

    数据从哪来、给多少，都是「沙箱里没有数据库」逼出来的：沙箱只能看到我们
    显式切给它的 CSV，所以标的范围和区间必须在这儿定好。

    标的按**覆盖天数降序**取，不是按代码序。理由：截面里如果混着一半只有
    几十天数据的票（新股/停牌久），那些票在「按市值排序取最小的 N 只」时会被
    当成最便宜，策略优先选中它们，回测结果就失真了。
    """
    with get_conn() as conn, conn.cursor() as cur:
        if post_id:
            cur.execute("""SELECT a.post_id, a.title, s.code, s.syntax_state,
                                  s.syntax_ok, s.redacted, s.n_blocks
                           FROM sa_strategy_article a
                           LEFT JOIN sa_strategy_source s
                                  ON s.post_id = a.post_id
                           WHERE a.post_id = %s""", (post_id,))
        else:
            cur.execute("""SELECT a.post_id, a.title, s.code, s.syntax_state,
                                  s.syntax_ok, s.redacted, s.n_blocks
                           FROM sa_strategy_article a
                           JOIN sa_strategy_source s ON s.post_id = a.post_id
                           WHERE s.syntax_ok
                           ORDER BY a.clone_count DESC LIMIT 1""")
        r = cur.fetchone()
        if not r:
            raise HTTPException(404, "文章不存在" if post_id else
                                "库里没有 syntax_ok 的策略源码（先跑采集+抽取）")
        pid, title, code, syn, syn_ok, red, nblocks = r
        if not code:
            raise HTTPException(400, "这篇没抽到源码（syntax_state=%s）"
                                % (syn or "none"))
        cur.execute("SELECT min(trade_date), max(trade_date) "
                    "FROM sa_market_kline")
        dmin, dmax = cur.fetchone()
    end = end or str(dmax or "")
    if not end:
        raise HTTPException(400, "sa_market_kline 是空的，先灌数据")
    if dmin and start < str(dmin):
        start = str(dmin)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT code, count(*) FROM sa_market_kline
                       WHERE trade_date BETWEEN %s AND %s
                       GROUP BY code ORDER BY count(*) DESC LIMIT %s""",
                    (start, end, int(limit_codes)))
        codes = [r[0] for r in cur.fetchall()]
    if not codes:
        raise HTTPException(400, "%s ~ %s 区间里没有行情数据" % (start, end))
    return {"post_id": pid, "title": title, "code": code,
            "syntax_state": syn or "", "syntax_ok": bool(syn_ok),
            "redacted": bool(red), "n_blocks": nblocks,
            "codes": codes, "start": start, "end": end}


def _pct_or_none(v):
    return None if v is None else round(float(v) * 100.0, 4)


def _precheck_verdict(m: dict, scan: dict, all_mkt: bool,
                      est: dict = None) -> str:
    """给人看的一句话结论 —— 把「为什么不能跑」讲清楚，而不是只给个布尔。"""
    if m["syntax_state"] == "fragment":
        return ("不能跑：作者把源码拆成多段贴，机械拼接拼不出可运行文件。"
                "要跑得先人工或用 LLM 拼回一个完整文件。")
    if m["syntax_state"] == "syntax_error":
        return "不能跑：拼接后源码语法错误，需要改写。"
    if not m["syntax_ok"]:
        return "不能跑：syntax_state=%s" % (m["syntax_state"] or "未知")
    # 没有 initialize 就是空跑，而空跑**不报错**：沙箱逐日驱动完，回测正常
    # 收尾，净值是一条直线。sandbox_runner 里也拦了一道，但那时候 400 只
    # 数据已经切完、传完了，白花 250 秒。这里提前拦。
    if not scan.get("has_initialize"):
        if scan.get("n_funcs"):
            return ("不能跑：源码有 %d 个函数但没有 initialize —— 聚宽靠它注册"
                    "回调，缺了就是空跑，净值是一条直线。"
                    % scan["n_funcs"])
        return ("不能跑：抽出来的源码里一个函数都没有（作者贴的是 g.xxx = ... "
                "这类参数片段，不是可运行策略）。")
    if m["redacted"]:
        return ("能跑但结果不可信：作者用省略号把核心逻辑藏了（脱敏），"
                "跑出来的净值不代表真实策略。")
    if all_mkt and scan["n_funcs"] < 3:
        return ("疑似全市场策略但函数很少 —— 确认一下它是不是靠 "
                "get_fundamentals 选票（那必须有市值数据）")
    # 内存放不下要在跑之前说。放不下的表现是**被 OOM killer 直接杀掉**：
    # 没有 traceback、stdout 全空，从外面看和超时一模一样，排查起来最费时间。
    if est and not est.get("fits", True):
        return ("截面 %d 只装不下：估算峰值内存 %.0fMB，容器上限 %dMB"
                "（差 %.0fMB）。会被 OOM killer 静默杀掉。"
                "要么调小截面，要么加 JQ_MAX_CODES 并同时调高 memory。"
                % (est["codes"], est["est_peak_rss_mb"], est["memory_cap_mb"],
                   -est["headroom_mb"]))
    if est and all_mkt:
        return ("可以跑，但注意：这是需要全市场的策略，而沙箱只能给它 "
                "%d 只（容器内存所限）。截断发生在策略自己的选股之前，"
                "所以它的收益数字**不代表真实表现** —— 实测同一个策略："
                "400 只 +16.95%%、800 只 +87.72%%、1600 只 +128.57%%，"
                "截面一变结果就大变。要看真实表现只能提高内存上限。"
                % est["codes"])
    return "可以跑。"


@app.get("/api/sandbox/health")
def sandbox_health_ep():
    """沙箱通不通。跑之前先看这个 ——「镜像不存在」和「策略跑失败」是两回事，
    不先分清每次都要人去翻远端日志。"""
    h = JS.sandbox_health()
    h["limits"] = JS.SANDBOX_DEFAULTS
    return h


@app.post("/api/sandbox/precheck")
def sandbox_precheck(body: SandboxPrecheckIn):
    """跑之前的体检：不花钱、不跑容器、不切数据。

    回答三件事：源码能不能跑 / 有没有危险调用 / 需要多大截面。
    为什么单独做：容器跑一次要上传 2~3MB、切几秒、跑几十秒。语法错的话这些
    全是白花 —— 我调 API 语义那一轮，绝大多数错误都是本地干跑阶段暴露的。
    """
    m = _sandbox_slice(body.post_id, body.start, body.end, body.limit_codes)
    scan = JS.static_scan(m["code"])
    refs = JS.referenced_codes(m["code"])
    all_mkt = "__ALL_MARKET__" in refs
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT count(*) FROM sa_stock_valuation
                       WHERE trade_date BETWEEN %s AND %s""",
                    (m["start"], m["end"]))
        vdays = cur.fetchone()[0]
    # estimate_universe 是后加的（内存估算，2026-09-30 沙箱内存标定那次）。
    # 刻意按可选处理：取不到就传 None —— _precheck_verdict 本来就接受
    # est=None（两处都判空）并会落到"可以跑。"。直接 JS.estimate_universe(...)
    # 一旦这个函数不存在，整个 precheck 端点 500，而体检功能本身与它无关。
    # 顺带说明：77a0b7f 那次提交确实短暂缺过这个函数（当时 app.py 带了调用、
    # jq_sandbox.py 的实现还没提交），2c3e19a 补齐了；这里留作长期兜底。
    est = None
    if hasattr(JS, "estimate_universe"):
        est = JS.estimate_universe(len(m["codes"]))
    else:
        print("[sandbox] jq_sandbox.estimate_universe 不可用，"
              "precheck 跳过内存估算", flush=True)
    return {"post_id": m["post_id"], "title": m["title"],
            # can_run = 语法过 **且** 有 initialize。缺 initialize 的源码编译
            # 是过的（sandbox_runner 会另外抛 RuntimeError），但它不是策略 ——
            # 只判 syntax_ok 会让「作者贴的参数片段」显示成可跑，而实测要等
            # 切完 400 只数据传上容器才炸，白花 250 秒（2026-10-05 修）。
            "can_run": bool(m["syntax_ok"]) and bool(scan["has_initialize"]),
            "syntax_ok": m["syntax_ok"],
            "syntax_state": m["syntax_state"],
            "has_initialize": scan["has_initialize"],
            "redacted": m["redacted"], "n_blocks": m["n_blocks"],
            "n_lines": scan["n_lines"], "n_funcs": scan["n_funcs"],
            "funcs": scan["funcs"], "risks": scan["risks"],
            "looks_redacted": scan["looks_redacted"],
            "needs_all_market": all_mkt,
            "referenced_codes": [r for r in refs if not r.startswith("__")],
            "universe_size": len(m["codes"]),
            "universe_estimate": est,
            "period": [m["start"], m["end"]],
            "valuation_days": vdays,
            "verdict": _precheck_verdict(m, scan, all_mkt, est)}


def _save_sandbox_trace(m: dict, r: dict, where: str, ki: dict, vi: dict,
                        scan: dict, cash: float, bench: str) -> None:
    """写 sa_sandbox_run：隔离参数/镜像/被拒订单/告警/失败原因全留档。

    失败的也留 ——「为什么它没跑」比「跑成功」更需要查。
    """
    met = r.get("metrics") or {}
    ts = r.get("trade_stats") or {}
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO sa_sandbox_run
                       (article_id, post_id, strategy_name, syntax_state, host,
                        image, limits, ok, error, n_days, n_trades, n_rejected,
                        n_callback_errors, total_return, annual_return,
                        max_drawdown, sharpe, win_rate, warnings, rejected,
                        result, elapsed)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                               %s,%s,%s,%s,%s,%s,%s)""",
                    (m["post_id"], m["post_id"], m["title"][:200],
                     m["syntax_state"], JS.DEFAULT_HOST, JS.DOCKER_IMAGE,
                     json.dumps(dict(JS.SANDBOX_DEFAULTS, where=where,
                                     universe=len(ki.get("codes") or []),
                                     days=ki.get("days"),
                                     val_codes=len(vi.get("codes") or []),
                                     risks=len(scan["risks"]),
                                     init_cash=cash, benchmark=bench),
                                ensure_ascii=False),
                     bool(r.get("ok")),
                     ((r.get("error") or "") + "\n"
                      + (r.get("traceback") or ""))[:4000],
                     int(r.get("n_days") or 0),
                     int(r.get("n_trades_total") or 0),
                     int(r.get("n_rejected") or 0),
                     int(r.get("n_callback_errors") or 0),
                     _pct_or_none(met.get("total_return")),
                     _pct_or_none(met.get("annual_return")),
                     _pct_or_none(met.get("max_drawdown")),
                     met.get("sharpe"), _pct_or_none(ts.get("win_rate")),
                     json.dumps((r.get("warnings") or [])[:40],
                                ensure_ascii=False),
                     json.dumps((r.get("rejected") or [])[:50],
                                ensure_ascii=False),
                     json.dumps({k: v for k, v in r.items()
                                 if k not in ("daily", "trades", "traceback")},
                                ensure_ascii=False, default=str)[:60000],
                     r.get("elapsed") or 0))
            conn.commit()
    except Exception as exc:                    # noqa: BLE001
        print("[sandbox] 留痕失败: %s" % str(exc)[:150], flush=True)


@app.post("/api/sandbox/run")
def sandbox_run(body: SandboxRunIn):
    """跑一次沙箱回测。

    where=local     无隔离、快（10~60 秒），用来试错
    where=container 完整隔离，结果才建议落库
    两者不是替代关系：调 API 语义的阶段全靠 local 快速暴露问题，
    确认能跑通了再上 container 出数。
    """
    m = _sandbox_slice(body.post_id, body.start, body.end, body.limit_codes)
    scan = JS.static_scan(m["code"])
    bench = m["codes"][0] if m["codes"] else ""
    tdir = tempfile.mkdtemp(prefix="sa_sbx_")
    try:
        k_csv = Path(tdir) / "data.csv"
        v_csv = Path(tdir) / "val.csv"
        ki = JS.build_slice_csv(get_conn, m["codes"], m["start"], m["end"],
                                k_csv, benchmark=bench)
        vi = JS.build_valuation_csv(get_conn, m["codes"], m["start"], m["end"],
                                    v_csv)
        if body.where == "container":
            h = JS.sandbox_health()
            if not h.get("ok"):
                raise HTTPException(503, "沙箱不可用：%s"
                                    % (h.get("hint") or h.get("error")))
            r = JS.run_in_docker(m["code"], k_csv, m["start"], m["end"],
                                 body.cash, benchmark=bench,
                                 timeout=body.timeout, val_csv=v_csv)
        else:
            r = JS.run_local(m["code"], k_csv, m["start"], m["end"], body.cash,
                             benchmark=bench, timeout=body.timeout,
                             val_csv=v_csv)
        run_id = None
        if body.save and r.get("ok"):
            try:
                run_id = JS.save_run(get_conn, r, m["title"][:150], m["start"],
                                     m["end"], m["codes"][:60], {}, body.cash,
                                     benchmark=bench, article_id=m["post_id"])
            except Exception as exc:            # noqa: BLE001
                r["save_error"] = str(exc)[:200]
        _save_sandbox_trace(m, r, body.where, ki, vi, scan, body.cash, bench)
        r.pop("daily", None)          # 逐日净值太大，走 sa_backtest_daily 取
        r.pop("trades", None)
        return {"ok": r.get("ok"), "run_id": run_id, "post_id": m["post_id"],
                "title": m["title"], "where": body.where,
                "slice": {"codes": len(ki["codes"]), "days": ki["days"],
                          "bytes": ki["bytes"],
                          "val_codes": len(vi.get("codes") or [])},
                "result": r}
    finally:
        shutil.rmtree(tdir, ignore_errors=True)


@app.post("/api/sandbox/judge")
def sandbox_judge(body: SandboxRunIn, submit: bool = True):
    """判「这次沙箱结果能不能用」，并把结论写回 sa_strategy_def。

    为什么和 /sandbox/run 分开：run 只回答「代码跑完了吗」（ok 字段），
    而实测 4 个候选 ok 的比例不低，但**没有一个的收益数字能直接用** ——
    ok=True 只说明代码没崩。所以「跑通」和「可信」必须是两个字段，
    否则前端那个绿色对勾就是在骗人。

    这里不重跑：直接读最近一次 sa_sandbox_run（body.post_id 为空则取
    limit 天内全部）。判定逻辑全在 strategy_gate.judge()，纯函数、可单测。
    """
    rows = _latest_sandbox_runs(body.post_id, limit=8)
    out = []
    for d in rows:
        j = SG.judge_row(d)
        item = {"post_id": d["post_id"], "title": d["title"],
                "verdict": j["verdict"], "score": j["score"],
                "usable": SG.usable(j), "flags": j["flags"],
                "blockers": j["blockers"], "penalties": j["penalties"],
                "line": SG.one_line(d["title"], j),
                "metrics": j["metrics"], "created_at": str(d["created_at"] or "")}
        if submit:
            try:
                item["strategy_id"] = SG.submit(get_conn, d["post_id"],
                                                d["title"], j)
            except Exception as exc:                    # noqa: BLE001
                item["submit_error"] = str(exc)[:200]
        out.append(item)
    return {"n": len(out), "items": out}


def _latest_sandbox_runs(post_id: str = "", limit: int = 8) -> list[dict]:
    """最近一次沙箱运行（每个 post_id 只留最新那条）。

    返回的 dict 形状与 SG.judge_row 的入参一致 —— 判定逻辑只有
    strategy_gate 一份，这里**不重复实现**。曾经两边各判一次，
    结论能不一致（report_lines 只读列、这里只读 result）。
    """
    sql = """SELECT DISTINCT ON (r.post_id)
                    r.post_id, a.title, r.ok, r.error, r.total_return,
                    r.annual_return, r.max_drawdown, r.sharpe, r.win_rate,
                    r.n_trades, r.n_rejected, r.warnings, r.host,
                    r.created_at, s.redacted, s.syntax_state, s.syntax_ok,
                    s.code, r.limits, r.result
             FROM sa_sandbox_run r
             JOIN sa_strategy_article a ON a.post_id = r.post_id
             LEFT JOIN sa_strategy_source s ON s.post_id = r.post_id
             WHERE (%s = '' OR r.post_id = %s)
             ORDER BY r.post_id, r.created_at DESC
             LIMIT %s"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SET statement_timeout='20s'")
        cur.execute(sql, (post_id or "", post_id or "", int(limit)))
        rows = cur.fetchall()
    # 前 18 列与 SG._ROW_COLS 同序；后两列（limits/result）不在判定入参里，
    # 但 metrics_from_row / trade_stats_from_row 要用，所以一并塞进 dict。
    out = []
    for row in rows:
        d = dict(zip(SG._ROW_COLS, row[:len(SG._ROW_COLS)]))
        d["limits"] = row[len(SG._ROW_COLS)]
        d["result"] = row[len(SG._ROW_COLS) + 1]
        out.append(d)
    return out


@app.post("/api/sandbox/batch")
def sandbox_batch(body: SandboxBatchIn):
    """批量跑「有完整源码」的策略，挨个跑并汇总。

    刻意**不并发**：每个沙箱运行本身已吃满 1 个 CPU，而 101 只有 4 核且还跑着
    9 个容器。并发只会互相抢 CPU，墙钟超时反而更容易触发 —— 那时候拿到的是
    被 timeout 杀掉的半个回测，比慢更糟。
    """
    out = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT s.post_id, a.title FROM sa_strategy_source s
                       JOIN sa_strategy_article a ON a.post_id = s.post_id
                       WHERE (%s OR s.syntax_ok)
                       ORDER BY a.clone_count DESC LIMIT %s""",
                    (body.only_ok_syntax, body.limit * 4))
        cands = cur.fetchall()
    for pid, title in cands:
        if len(out) >= body.limit:
            break
        item = {"post_id": pid, "title": title}
        try:
            r = sandbox_run(SandboxRunIn(
                post_id=pid, start=body.start, end=body.end,
                limit_codes=body.limit_codes, where=body.where,
                save=body.save))
            res = r.get("result") or {}
            met = res.get("metrics") or {}
            item.update({"ok": r.get("ok"), "run_id": r.get("run_id"),
                         "total_return": _pct_or_none(met.get("total_return")),
                         "annual_return": _pct_or_none(
                             met.get("annual_return")),
                         "max_drawdown": _pct_or_none(met.get("max_drawdown")),
                         "n_trades": res.get("n_trades_total"),
                         "error": (res.get("error") or "")[:180]})
        except HTTPException as exc:
            item.update({"ok": False, "error": str(exc.detail)[:200]})
        except Exception as exc:                # noqa: BLE001
            item.update({"ok": False, "error": str(exc)[:200]})
        out.append(item)
    return {"n": len(out), "items": out}


@app.get("/api/sandbox/runs")
def sandbox_runs(limit: int = 30, offset: int = 0, only_failed: bool = False):
    """沙箱运行留痕。失败的也留着 —— 那才是需要查的。"""
    sql = ("SELECT id, post_id, strategy_name, syntax_state, host, image,"
           " limits, ok, left(error, 400) AS error, n_days, n_trades,"
           " n_rejected, n_callback_errors, total_return, annual_return,"
           " max_drawdown, sharpe, win_rate, warnings, elapsed, created_at"
           " FROM sa_sandbox_run")
    args: list = []
    if only_failed:
        sql += " WHERE NOT ok"
    sql += " ORDER BY id DESC LIMIT %s OFFSET %s"
    args += [int(limit), int(offset)]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, args)
        cols = [c[0] for c in cur.description]
        items = [dict(zip(cols, r)) for r in cur.fetchall()]
    for it in items:
        for k in ("limits", "warnings"):
            if k in it and not isinstance(it[k], (dict, list)):
                try:
                    it[k] = json.loads(it[k] or ("{}" if k == "limits" else "[]"))
                except (TypeError, ValueError):
                    it[k] = {} if k == "limits" else []
    return {"items": items, "n": len(items)}


@app.get("/api/sandbox/compare")
def sandbox_compare(post_id: str, limit: int = 8):
    """同一篇文章的多次运行对比，重点是看「本地 vs 容器」是否一致。

    不一致意味着有环境依赖（时区、浮点精度、库版本、随机数），
    那这个结果就不能信 —— 所以这里直接把差异字段名列出来。
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT id, limits->>'where' AS where_, ok, n_trades,
                              total_return, annual_return, max_drawdown,
                              sharpe, elapsed, created_at
                       FROM sa_sandbox_run WHERE post_id = %s
                       ORDER BY id DESC LIMIT %s""", (post_id, int(limit)))
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    verdict = ""
    if len(rows) >= 2:
        loc = next((r for r in rows if r["where_"] == "local"), None)
        ctn = next((r for r in rows if r["where_"] == "container"), None)
        if loc and ctn:
            keys = ("total_return", "annual_return", "max_drawdown", "sharpe",
                    "n_trades")
            diff = [k for k in keys
                    if loc[k] is None or ctn[k] is None
                    or abs(float(loc[k]) - float(ctn[k])) > 1e-6]
            verdict = ("本地与容器完全一致" if not diff else
                       "本地与容器在 %s 上有差异 -> 存在环境依赖，结果不可信"
                       % ", ".join(diff))
    return {"post_id": post_id, "rows": rows, "verdict": verdict}


# ---------- 本地行情数据 + 回测（供策略本地验证）----------

def _bt_deps() -> dict:
    return {"get_conn": get_conn}


@app.get("/api/market/kline/coverage")
def market_kline_coverage(codes: str):
    """看数据覆盖：缺数据就别开回测。codes 逗号分隔。"""
    cs = [c.strip() for c in codes.split(",") if c.strip()][:200]
    return {"items": market_data.coverage(_bt_deps(), cs)}


@app.post("/api/market/kline/sync")
def market_kline_sync(body: KlineSyncIn):
    """同步 K 线到库（增量，已有的日期不会重复拉）。"""
    return market_data.sync_many(_bt_deps(), body.codes, years=body.years)


@app.post("/api/backtest/run")
def backtest_run(body: BacktestIn):
    """本地回测。返回汇总指标 + **逐日净值/回撤序列**（= 验证图的数据源）。

    为什么不直接信文章里的「年化 100%」：社区文章普遍有幸存者偏差/未来函数/
    过拟合/不算成本。实测一页 21 条策略帖有 7 条标题直接吹年化 100%~710%。
    本地重跑是唯一能验证的办法。
    """
    strat = {"universe": body.universe, "hold_days": body.hold_days,
             "rebalance": body.rebalance}
    r = backtest.run(_bt_deps(), strat, body.start, body.end,
                     init_cash=body.init_cash, benchmark=body.benchmark)
    if r.get("ok") and body.save:
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO sa_backtest_run
                       (name, start_date, end_date, universe, params, init_cash,
                        total_return, annual_return, max_drawdown, sharpe,
                        win_rate, trade_count, turnover, benchmark,
                        bench_return, excess, elapsed_ms)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       RETURNING id""",
                    ("回测 %s" % body.universe[0], body.start, body.end,
                     json.dumps(body.universe), json.dumps(
                         {"hold_days": body.hold_days, "rebalance": body.rebalance}),
                     body.init_cash, r["summary"]["total_return"],
                     r["summary"]["annual_return"], r["summary"]["max_drawdown"],
                     r["summary"]["sharpe"], r["summary"]["win_rate"],
                     r["summary"]["trade_count"], r["summary"]["turnover"],
                     r["summary"]["benchmark"], r["summary"]["bench_return"],
                     r["summary"]["excess"], r["summary"]["elapsed_ms"]))
                run_id = cur.fetchone()[0]
                from psycopg2.extras import execute_values
                if r["daily"]:
                    execute_values(
                        cur,
                        """INSERT INTO sa_backtest_daily
                           (run_id, trade_date, equity, cash, position_value,
                            drawdown, holdings) VALUES %s""",
                        [(run_id, d["trade_date"], d["equity"], d["cash"],
                          d["position_value"], d["drawdown"],
                          json.dumps(d["holdings"], ensure_ascii=False))
                         for d in r["daily"]], page_size=1000)
                conn.commit()
            r["run_id"] = run_id
        except Exception as exc:       # noqa: BLE001
            r["save_error"] = str(exc)[:150]
    return r


@app.get("/api/backtest/runs")
def backtest_runs(limit: int = 50):
    """历史回测（按时间倒序）。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT id, name, start_date, end_date, universe, total_return,
                      annual_return, max_drawdown, sharpe, win_rate,
                      trade_count, benchmark, bench_return, excess, created_at
               FROM sa_backtest_run ORDER BY created_at DESC LIMIT %s""",
            (int(limit),))
        cols = [d[0] for d in cur.description]
        return {"items": [dict(zip(cols, r)) for r in cur.fetchall()]}


@app.get("/api/backtest/curve")
def backtest_curve(run_id: int):
    """取某次回测的逐日净值与回撤 —— 前端「验证图」直接画这个。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT trade_date, equity, drawdown, position_value "
                    "FROM sa_backtest_daily WHERE run_id=%s ORDER BY trade_date",
                    (int(run_id),))
        cols = [d[0] for d in cur.description]
        return {"run_id": run_id,
                "curve": [dict(zip(cols, r)) for r in cur.fetchall()]}


# ---------- 挖新股：全市场发现 ----------

@app.get("/api/discover/roster")
def discover_roster():
    """名册状态：多少只、多久没刷了、上次抓取有没有抓全。"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT fetched_at, got, pages, declared_count, meta "
                    "FROM sa_stock_roster_meta WHERE id=1")
        row = cur.fetchone()
        cur.execute("SELECT count(*) FILTER (WHERE NOT stale) AS live, "
                    "count(*) FILTER (WHERE stale) AS stale, "
                    "count(*) FILTER (WHERE list_date >= CURRENT_DATE - 20) AS fresh20, "
                    "count(*) FILTER (WHERE list_date >= CURRENT_DATE - 90) AS fresh90 "
                    "FROM sa_stock_roster")
        stat = cur.fetchone()
    age_h = None
    if row and row[0]:
        age_h = round((datetime.now() - row[0].replace(tzinfo=None)).total_seconds()
                      / 3600.0, 1)
    return {"roster": {"got": row[1] if row else 0,
                       "pages": row[2] if row else 0,
                       "declared_count": row[3] if row else 0,
                       "fetched_at": row[0].isoformat() if row and row[0] else None,
                       "age_hours": age_h,
                       "complete": bool(row and row[4] and row[4].get("complete"))},
            "counts": {"live": stat[0], "stale": stat[1],
                       "listed_20d": stat[2], "listed_90d": stat[3]}}


@app.post("/api/discover/roster/refresh")
def discover_roster_refresh(body: DiscoverRosterIn):
    """强制刷新名册（5638 只约 15 秒 / 12 个请求）。"""
    return stock_roster.refresh_roster(_discover_deps(), force=True)


@app.post("/api/discover/mine")
def discover_mine(body: DiscoverMineIn):
    """跑一轮挖掘：扫各内容源 -> 名册解析代码 -> 打分 -> 候选池。"""
    result = stock_discovery.mine(_discover_deps(), hours=body.hours or None)
    if result.get("ok") and body.auto_add:
        result["auto"] = stock_discovery.auto_add(_discover_deps(),
                                                  dry_run=body.dry_run)
    return result


@app.get("/api/discover/candidates")
def discover_candidates(status: str = "new", limit: int = 200):
    """候选池。带完整证据（原文片段 + 来源 + 链接）。"""
    items = stock_discovery.list_candidates(_discover_deps(), status=status,
                                           limit=limit)
    return {"items": items, "n": len(items),
            "runtime": {"last_run": _discover_state["last_run"],
                        "last_error": _discover_state["last_error"],
                        "auto_added": _discover_state["last_auto_added"][:10],
                        "last_result": _discover_state["last_result"]}}


@app.post("/api/discover/auto-add")
def discover_auto_add(body: DiscoverAutoAddIn):
    """按门槛把高置信候选加进自选股。dry_run=true 只看会加哪些。"""
    return stock_discovery.auto_add(_discover_deps(), dry_run=body.dry_run)


@app.post("/api/discover/decide")
def discover_decide(body: DiscoverDecideIn):
    """人工裁决：promote 加自选 / dismiss 忽略（永久不再出现）/ reset 放回。"""
    return stock_discovery.decide(_discover_deps(), body.code, body.action,
                                 body.note or "")


@app.get("/api/discover/new-listings")
def discover_new_listings(days: int = 30, only_unwatched: bool = True,
                          limit: int = 100):
    """最近 N 天上市的票（新股/次新股通道），按上市日期倒序。"""
    import stock_roster as SR
    with get_conn() as conn, conn.cursor() as cur:
        sql = ("SELECT code, name, list_date, industry, market FROM sa_stock_roster "
               "WHERE stale = FALSE AND list_date IS NOT NULL "
               "AND list_date >= CURRENT_DATE - %s")
        args = [int(days)]
        if only_unwatched:
            sql += " AND code <> ALL(SELECT code FROM sa_watchlist)"
        sql += " ORDER BY list_date DESC LIMIT %s"
        args.append(int(limit))
        cur.execute(sql, args)
        rows = cur.fetchall()
        today = datetime.now().date()
        out = []
        for code, name, ld, ind, mkt in rows:
            d0 = None
            if ld:
                try:
                    d0 = (ld if isinstance(ld, _dt_mod.date)
                          else datetime.strptime(str(ld)[:10], "%Y-%m-%d").date())
                except ValueError:
                    d0 = None
            out.append({"code": code, "name": name or "",
                        "list_date": str(ld)[:10] if ld else None,
                        # max(0,...)：名册里会出现「明天上市」的票（新股日历会提前披露），
                        # 直接相减会得到 -1，显示成「上市 -1 天」。
                        "listed_days": max(0, (today - d0).days) if d0 else None,
                        "industry": ind or "", "market": mkt or ""})
    return {"days": days, "n": len(out), "items": out}


# ---------------------------------------------------------------------------
# 选股打分器（2026-12-15）
# ---------------------------------------------------------------------------
# 机制本体在 stock_picker.py（纯计算、可离线测）；这里只负责「喂数据」。
# 三条纪律（照 AGENTS.md）：
#   1. 「高胜率」是数字 —— 数字只来自 /api/stock-picker/backtest 的真实回测；
#      样本不足 30 笔（strategy_gate 同口径）时只说样本不足，不给数字。
#   2. 缺数据 ≠ 中性分 —— 拿不到就标 missing，不拿 50 分充数。
#   3. 建议 ≠ 下单 —— 本块**只读**，不写任何账户数据。

_PICKER_BACKTEST_CACHE: dict = {}      # (日期, 关键参数) -> 回测结果


def _picker_conf() -> dict:
    """选股机制配置（顶层 stock_picker: 段）。读不到就用 stock_picker 的默认值。"""
    return _conf_section("stock_picker") or {}


def _hk_sector_conf() -> dict:
    """港股板块评分配置（顶层 hk_sector: 段）。读不到就用 hk_sector 的默认值。"""
    return _conf_section("hk_sector") or {}


_HK_SECTOR_CACHE: dict = {}       # 配置指纹 -> (取数时刻, 结果)


def _hk_sector_bundle(ttl_min: int = 10) -> dict:
    """港股板块分 + 健康度（默认缓存 10 分钟）。

    为什么缓存：算一次要读 1 万行港股日线 + 合成上百个板块指数，
    而港股板块分一天变一次就够；每次扫描都重算会把只读端点拖慢。
    """
    conf = _hk_sector_conf()
    key = json.dumps(conf, sort_keys=True, default=str)
    hit = _HK_SECTOR_CACHE.get(key)
    now = time.time()
    if hit and (now - hit[0]) < max(1, int(ttl_min)) * 60:
        return hit[1]
    try:
        out = hk_sector.load_board_scores(get_conn, conf)
    except Exception as exc:                       # noqa: BLE001
        print("[picker] 港股板块评分失败: %s" % str(exc)[:150])
        out = {"scores": {}, "health": {"as_of": "", "stale": True,
                                        "error": str(exc)[:200]}}
    _HK_SECTOR_CACHE[key] = (now, out)
    return out


def _hk_sector_loop():
    """港股板块归属采集线程（东财 slist -> sa_hk_stock_boards）。

    为什么单独一个线程：港股板块归属只能一只只查（板块指数行情在 101 上取不到），
    109 只港股一轮约 1 分钟，放在后台跑，扫描时不阻塞。
    """
    conf = _hk_sector_conf()
    try:
        hk_sector.collect_loop(get_conn, sector_mod.fetch_stock_boards, conf)
    except Exception as exc:                       # noqa: BLE001
        print("[hk_sector] 采集线程退出: %s: %s" % (type(exc).__name__, str(exc)[:150]))


def _picker_universe(cur) -> list[dict]:
    """打分池 = 自选股 + 候选池高分票（去重）。

    为什么不是全市场 5000 只：每只票都要取行情/基本面/均线/板块，
    全市场会把只读端点拖成分钟级；而「用户盯着的 + 系统挖出来的」
    才是这个机制的真实使用场景。
    """
    out: list = []
    seen = set()
    cur.execute("SELECT code, name FROM sa_watchlist ORDER BY code")
    for code, name in cur.fetchall():
        if code:
            out.append({"code": code, "name": name or "", "source": "watchlist"})
            seen.add(code)
    try:
        cur.execute("""SELECT code, name, score FROM sa_discover_candidates
                        WHERE status = 'new' ORDER BY score DESC NULLS LAST LIMIT 60""")
        for code, name, score in cur.fetchall():
            if code and code not in seen:
                out.append({"code": code, "name": name or "", "source": "discover",
                            "discover_score": float(score) if score is not None else None})
                seen.add(code)
    except Exception as exc:                   # noqa: BLE001
        print("[picker] 候选池读取失败: %s" % str(exc)[:120])
    return out


def _picker_deps(conf: dict, run_backtest: bool = True, codes=None) -> dict:
    """给 stock_picker 注入依赖。**全部只读**。

    契约见 stock_picker.collect() 的注释 —— 离线测试用假实现替换同一批键。

    🔴 ~codes~ = **限定打分池**（2026-12-27）。接回监控链路只跑它自己那几只票：
       全池 121 只的实测后果是单 worker 行情服务被打出 30~40s read timeout、
       一轮扫描 >10 分钟 —— 定时任务里绝不能这么跑。
    """
    qcache: dict = {}

    def _watchlist():
        if codes:
            cl = [str(c) for c in codes if c]
            try:
                names = _stock_names(cl)
            except Exception as exc:            # noqa: BLE001
                print("[picker] 名称读取失败: %s" % str(exc)[:120])
                names = {}
            return [{"code": c, "name": names.get(c, c), "source": "reentry"}
                    for c in cl]
        with get_conn() as conn, conn.cursor() as cur:
            return _picker_universe(cur)

    def _quotes(codes):
        codes = list(codes)
        qcache.update(fetch_quotes(codes))
        return qcache

    def _fundamentals(codes):
        codes = list(codes)
        quotes = qcache or fetch_quotes(codes)
        dps_map = {}
        try:
            payload = _svc_get("/dividend", {"codes": ",".join(codes)}, timeout=45)
            dps_map = payload.get("dividends") or {}
        except Exception as exc:               # noqa: BLE001
            # 分红/财务源挂掉 -> 增长与股息列缺失（那一项会按「缺字段」处理，不是 0 分）
            print("[picker] 分红/财务源失败: %s" % str(exc)[:120])
        out = {}
        for c in codes:
            out[c] = watch_fundamental.fundamental_row(quotes.get(c) or {}, dps_map.get(c))
        return out

    def _ma(codes):
        try:
            kmap = watch_fluct.fetch_klines(_da_kline, list(codes))
        except Exception as exc:               # noqa: BLE001
            print("[picker] 均线取数失败: %s" % str(exc)[:120])
            return {}
        out = {}
        for c in codes:
            closes = [p for _, p in watch_fluct.parse_series(kmap.get(c))]
            out[c] = {f"ma{n}": watch_fluct.ma_last(closes, n)
                      for n in (5, 10, 20, 30, 60)}
        return out

    def _boards(codes):
        """个股 -> 所属板块。**分批取**：stock_board_exposure 一次最多 30 只，
        整池 100+ 只时不分批的话，后面的票会静默没有板块（会被当成「没有板块数据」）。
        """
        codes = list(codes)
        out: dict = {}
        for i in range(0, len(codes), 30):
            try:
                out.update(sector_mod.stock_board_exposure(codes[i:i + 30]) or {})
            except Exception as exc:           # noqa: BLE001
                print("[picker] 板块归属读取失败: %s" % str(exc)[:120])
        return out

    def _sector_health():
        """板块数据的新鲜度。**stale 与 healthy 必须一起看**：
        healthy 只看连续失败次数，9 天前的快照 healthy 仍是 True（2026-12-15 实测）。
        """
        h: dict = {}
        try:
            h = dict(sector_mod.collect_health() or {})
        except Exception as exc:               # noqa: BLE001
            h = {"healthy": False, "error": str(exc)[:120]}
        try:
            ov = sector_mod.build_overview(with_details=False) or {}
            h["snap_date"] = ov.get("snap_date") or h.get("latest_snap_date") or ""
            if ov.get("stale_days") is not None:
                h["stale_days"] = ov.get("stale_days")
            h["stale"] = bool(ov.get("stale")) or bool(h.get("stale"))
            h["stale_note"] = ov.get("stale_note") or ""
        except Exception as exc:               # noqa: BLE001
            h.setdefault("error", str(exc)[:120])
        # 港股板块的新鲜度**单独算**：它看的是 sa_hk_kline，不是 A 股板块快照
        hk = _hk_sector_bundle()
        h["hk"] = hk.get("health") or {}
        return h

    def _sector_scores():
        """板块评分（0~100）。

        A 股：sector 官方口径（涨幅40+资金30+涨停20+动量10，data_service 算好）。
        港股：**没有现成口径** —— data_service 没有港股板块，东财也没有港股板块指数行情
        （101 实测 secid 全 null），只有「个股 -> 板块归属」；所以用 hk_sector 自算
        （涨幅40+量能30+动量10，**涨停家数不计** —— 港股无涨跌停）。
        两边**不是同一把尺子**，各自带 note 说明口径，别混着比。
        """
        out: dict = {}
        try:
            ov = sector_mod.build_overview(with_details=True) or {}
            out.update({b.get("code"): b for b in (ov.get("boards") or []) if b.get("code")})
        except Exception as exc:               # noqa: BLE001
            print("[picker] 板块概览失败: %s" % str(exc)[:120])
        hk = _hk_sector_bundle()
        for code, info in (hk.get("scores") or {}).items():
            row = dict(info)
            row["market"] = "hk"
            out[code] = row
        return out

    def _factor():
        try:
            with get_conn() as conn, conn.cursor() as cur:
                r = factor_zoo.load_latest_all(cur)
        except Exception as exc:               # noqa: BLE001
            print("[picker] 因子快照读取失败: %s" % str(exc)[:120])
            return {"as_of": "", "codes": {}}
        d = (r or {}).get("data") or {}
        return {"as_of": d.get("as_of") or "", "codes": d.get("codes") or {}}

    def _market_temp():
        try:
            d = market_temperature.read() or {}
        except Exception as exc:               # noqa: BLE001
            return {"temp": None, "band": {"key": "na", "label": "无数据"},
                    "as_of": "", "error": str(exc)[:120]}
        if not d or d.get("error"):
            # read() 出错时返回 {"error": ...} 而不是 None —— 别把「报错」当「有数据但为空」
            return {"temp": None, "band": {"key": "na", "label": "无数据"},
                    "as_of": "", "error": str((d or {}).get("error") or "无数据")[:120]}
        mk = None
        for m in (d.get("markets") or []):
            if m.get("group") == "a":
                mk = m
                break
        mk = mk or (d.get("markets") or [{}])[0] or {}
        return {"temp": mk.get("temp"), "band": mk.get("band") or {},
                "as_of": d.get("as_of") or "", "prev_temp": mk.get("prev_temp"),
                "group": mk.get("group") or "a"}

    def _news(codes, days):
        out: dict = {}
        codes = list(codes)
        if not codes:
            return out
        try:
            with get_conn() as conn, conn.cursor(
                    cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT n.url, n.title, n.source, n.media, n.publish_time,
                           n.sentiment, COALESCE(r.code, n.code) AS code
                      FROM sa_news n
                      LEFT JOIN sa_news_related r ON r.url = n.url
                     WHERE (n.code = ANY(%s) OR r.code = ANY(%s))
                       AND n.publish_time IS NOT NULL
                       AND n.publish_time >= now() - make_interval(days => %s)
                     ORDER BY n.publish_time DESC
                     LIMIT 400
                """, (codes, codes, int(days)))
                rows = cur.fetchall()
        except Exception as exc:               # noqa: BLE001
            print("[picker] 新闻读取失败: %s" % str(exc)[:120])
            return out
        for r in rows:
            code = r.get("code")
            if not code:
                continue
            pt = r.get("publish_time")
            out.setdefault(code, []).append({
                "title": r.get("title") or "", "source": r.get("source") or "",
                "media": r.get("media") or "", "url": r.get("url") or "",
                "publish_time": pt.isoformat() if pt else "",
                "sentiment": r.get("sentiment") or ""})
        return out

    def _candidates(limit):
        try:
            return stock_discovery.list_candidates(_discover_deps(), status="new",
                                                   limit=limit)
        except Exception as exc:               # noqa: BLE001
            print("[picker] 候选池原文证据读取失败: %s" % str(exc)[:120])
            return []

    def _trade_wins():
        try:
            with get_conn() as conn, conn.cursor(
                    cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""SELECT code, trade_date, side, shares, price
                                 FROM sa_trades ORDER BY code, trade_date""")
                rows = [dict(r) for r in cur.fetchall()]
        except Exception as exc:               # noqa: BLE001
            print("[picker] 成交记录读取失败: %s" % str(exc)[:120])
            return {}
        return stock_picker.compute_trade_wins(rows, conf)

    def _holdings():
        try:
            return _holdings_with_pnl(_derive_holdings())
        except Exception as exc:               # noqa: BLE001
            print("[picker] 持仓读取失败: %s" % str(exc)[:120])
            return []

    def _backtest():
        return _picker_run_backtest(conf) if run_backtest else None

    return {"watchlist": _watchlist, "quotes": _quotes, "fundamentals": _fundamentals,
            "ma": _ma, "boards": _boards, "sector_health": _sector_health,
            "sector_scores": _sector_scores, "factor": _factor,
            "market_temp": _market_temp, "news": _news, "candidates": _candidates,
            "trade_wins": _trade_wins, "holdings": _holdings,
            "risk_conf": lambda: _risk_conf(), "backtest": _backtest}


def _picker_run_backtest(conf: dict) -> dict:
    """真实回测：库里的日线 + 估值 → 月频截面选票 → 统计**卖出笔数**胜率。

    样本不足 30 笔时**不给胜率数字**（与 strategy_gate 同口径）。
    数据区间以库里实际有的为准（当前日线只到 2026-09-30，输出里会写明）。
    """
    key = (datetime.now().strftime("%Y-%m-%d"), conf.get("backtest_top_n"),
           conf.get("momentum_days"), conf.get("hold_days"), conf.get("cost_bps"),
           conf.get("backtest_start"))
    cached = _PICKER_BACKTEST_CACHE.get(key)
    if cached:
        return cached
    start = str(conf.get("backtest_start") or "")
    if not start:
        start = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT code FROM sa_watchlist")
        codes = [r[0] for r in cur.fetchall() if r[0]]
        try:
            cur.execute("""SELECT code FROM sa_discover_candidates
                            WHERE status = 'new' ORDER BY score DESC NULLS LAST LIMIT 100""")
            for (c,) in cur.fetchall():
                if c and c not in codes:
                    codes.append(c)
        except Exception:                      # noqa: BLE001
            pass
        if not codes:
            return {"status": "insufficient", "n_trades": 0,
                    "note": "库里没有可回测的标的（自选与候选池都是空）"}
        cur.execute("""SELECT code, trade_date, close FROM sa_market_kline
                        WHERE code = ANY(%s) AND close IS NOT NULL AND trade_date >= %s
                        ORDER BY code, trade_date""", (codes, start))
        prices_a: dict = {}
        for code, d, close in cur.fetchall():
            # NUMERIC 回来是 Decimal，和 float 混算会 TypeError（2026-09-16 实炸过）
            prices_a.setdefault(code, {})[str(d)] = float(close)
        # 港股：**单独一张表** sa_hk_kline（factor_zoo.ensure_tables 建表）。
        # 绝不能混进 sa_market_kline —— volume 单位（股 vs 手）不同，
        # A 股回测会把 5 位港股代码当成 A 股标的选进来。
        prices_hk: dict = {}
        try:
            cur.execute("""SELECT code, trade_date, close FROM sa_hk_kline
                            WHERE close IS NOT NULL AND trade_date >= %s
                            ORDER BY code, trade_date""", (start,))
            for code, d, close in cur.fetchall():
                prices_hk.setdefault(code, {})[str(d)] = float(close)
        except Exception as exc:                   # noqa: BLE001
            print("[picker] 港股日线读取失败: %s" % str(exc)[:120])
        cur.execute("""SELECT code, trade_date, pe_ttm FROM sa_stock_valuation
                        WHERE code = ANY(%s) AND pe_ttm IS NOT NULL AND pe_ttm > 0
                          AND trade_date >= %s
                        ORDER BY code, trade_date""", (codes, start))
        vals: dict = {}
        for code, d, pe in cur.fetchall():
            vals.setdefault(code, {})[str(d)] = float(pe)
    # **分市场各做一次截面**：A 股「动量+低PE」，港股没有历史估值 -> 纯动量。
    # 两个市场成分不同、交易日历也不同，混在一起做截面等于拿两把尺子量同一张表。
    picks_a = stock_picker.build_historical_picks(prices_a, vals, conf)
    picks_hk = stock_picker.build_historical_picks(prices_hk, {}, conf)
    picks = picks_a + picks_hk
    prices: dict = dict(prices_a)
    prices.update(prices_hk)
    bt = stock_picker.backtest_score(picks, prices, conf)
    bt["rule"] = ("月频截面，**分市场各算各的**：A股 = %d 日动量 z + 截面低 PE z 各 50%%，"
                  "取前 %d 只；港股 = 库里没有历史估值（sa_stock_valuation 只有 A 股）"
                  "只能纯动量 %d 日，取前 %d 只；持有 %d 个交易日"
                  % (int(conf.get("momentum_days") or 60),
                     int(conf.get("backtest_top_n") or 5),
                     int(conf.get("momentum_days") or 60),
                     int(conf.get("backtest_top_n") or 5),
                     int(conf.get("hold_days") or 10)))
    dates = [p["date"] for p in picks]
    bt["data_range"] = ("%s ~ %s" % (min(dates), max(dates))) if dates else ""
    bt["n_codes"] = len(prices)
    bt["n_codes_by_market"] = {"a": len(prices_a), "hk": len(prices_hk)}
    n_hk_univ = len([c for c in codes if len(str(c)) == 5])
    n_hk_univ_data = len([c for c in codes if len(str(c)) == 5 and c in prices_hk])
    bt["pool_note"] = ("A股回测池 = 自选 + 候选池（%d 只有日线）；"
                       "港股回测池 = sa_hk_kline 全池（%d 只）—— 不是自选池："
                       "自选+候选池里的港股只有 %d 只、其中 %d 只有日线，做不出横截面"
                       % (len(prices_a), len(prices_hk), n_hk_univ, n_hk_univ_data))
    bt["n_picks"] = len(picks)
    bt["n_picks_by_market"] = {"a": len(picks_a), "hk": len(picks_hk)}
    _PICKER_BACKTEST_CACHE[key] = bt
    return bt


@app.get("/api/stock-picker/scan")
def stock_picker_scan(top: int = 0, backtest: int = 1):
    """选股打分：候选池 + 每只票的分项得分 + 买/等/不买的建议。**只读**。

    top=0 表示用配置里的 top_n；backtest=0 表示跳过回测（回测较慢）。
    """
    conf = stock_picker.conf_of(_picker_conf())
    if top:
        conf["top_n"] = int(top)
    return stock_picker.scan(_picker_deps(conf, run_backtest=bool(backtest)), conf)


@app.get("/api/hk-sector/boards")
def hk_sector_boards():
    """港股板块评分（自算口径）。**只读**。

    为什么单独一个端点：港股板块分是**另一把尺子**（涨幅40+量能30+动量10，
    涨停家数不计 —— 港股无涨跌停），要能单独看到口径说明，
    不能混进 A 股板块列表让人直接比大小。
    """
    out = _hk_sector_bundle()
    scores = out.get("scores") or {}
    items = sorted(scores.values(), key=lambda x: -(x.get("score") or 0))
    return {"ok": True,
            "as_of": (out.get("health") or {}).get("as_of") or "",
            "health": out.get("health") or {},
            "n": len(items),
            "items": items[:60],
            "disclaimer": "港股板块分为自算口径（成分等权合成指数），"
                          "与 A 股板块分不是同一把尺子，不可直接比较；"
                          "仅供建议，不构成下单指令。"}


@app.get("/api/stock-picker/backtest")
def stock_picker_backtest():
    """本机制的真实回测 —— **胜率数字只从这儿来**。

    样本不足 30 笔时只返回「样本不足」，不给胜率数字（strategy_gate 同口径）。
    """
    conf = stock_picker.conf_of(_picker_conf())
    bt = _picker_run_backtest(conf)
    return {"ok": True, "backtest": bt,
            "win_rate": stock_picker.win_rate_note(bt),
            "rule": bt.get("rule") or "",
            "data_range": bt.get("data_range") or "",
            "disclaimer": stock_picker.DISCLAIMER}


# ---------------- 选股建议留痕 / 事后评估（picker_advice.py，2026-12-28） ----------------
# 🔴 只写 sa_picker_advice / sa_picker_outcome 两张表，绝不碰成交、持仓、现金。
#    「建议 ≠ 下单」这条纪律在这里同样成立；也**不自动改权重**（报告只给人看）。


def _picker_advice_conf() -> dict:
    """建议留痕/评估的配置（顶层 picker_advice 段）。读不到用模块默认值。"""
    return _conf_section("picker_advice") or {}


def _picker_bench_series(market: str) -> dict:
    """基准指数日线 {date: close}（A 股沪深300 / 港股恒生）。

    取不到就返回 {} —— 评估会把 alpha 留空，**不编数字**。
    """
    sym = {"a": "sh000300", "hk": "hkHSI"}.get(str(market or "a").lower(), "sh000001")
    out: dict = {}
    try:
        for line in _em_kline_fields(sym, 400, "f51,f53"):
            parts = str(line).split(",")
            if len(parts) < 2:
                continue
            d = parts[0][:10]
            v = _to_float(parts[1])
            if d and v:
                out[d] = v
    except Exception as exc:                            # noqa: BLE001
        print("[picker-advice] 基准日线失败(%s): %s" % (sym, str(exc)[:120]), flush=True)
    return out


@app.post("/api/stock-picker/advice/record")
def picker_advice_record():
    """跑一轮选股并把**全池**判定落库（建议留痕）。只写建议表，不碰成交/持仓。"""
    conf = stock_picker.conf_of(_picker_conf())
    deps = _picker_deps(conf, run_backtest=False)
    ctx = stock_picker.collect(deps, conf)
    # 留痕要全池：只留 top_n 会让 avoid/watch 样本系统性缺失，事后没法做对照
    conf["top_n"] = 100000
    res = stock_picker.build_result(ctx, conf)
    items = res.get("candidates") or []
    as_of = (res.get("as_of") or "")[:10] or datetime.now().strftime("%Y-%m-%d")
    with get_conn() as conn:
        out = picker_advice.record_advice(conn, as_of, items, _picker_advice_conf())
    return {"ok": True, "record": out, "n_items": len(items),
            "disclaimer": stock_picker.DISCLAIMER}


@app.post("/api/stock-picker/advice/evaluate")
def picker_advice_evaluate(limit: int = 0):
    """对已到期的建议算 T+N 结果（含双边成本 + 相对基准 alpha）。幂等，可重跑。"""
    with get_conn() as conn:
        out = picker_advice.evaluate(conn, bench_series=_picker_bench_series,
                                     conf=_picker_advice_conf(),
                                     limit=int(limit) or None)
    return {"ok": True, "evaluate": out}


@app.get("/api/stock-picker/advice/stats")
def picker_advice_stats(days: int = 0):
    """建议胜率：按 horizon × 市场 × 动作分组，带 95% 区间。"""
    with get_conn() as conn:
        out = picker_advice.stats(conn, _picker_advice_conf(), days=int(days) or 0)
    return {"ok": True, "stats": out,
            "note": "buy 看净收益>0；avoid 看净收益<0（躲对了）；watch 不判胜负。"}


@app.get("/api/stock-picker/advice/report")
def picker_advice_report(horizon: int = 10):
    """分项有效性报告：哪个分项真的有用 —— 给手动调权重用，系统不自动改。"""
    with get_conn() as conn:
        out = picker_advice.component_report(conn, _picker_advice_conf(), horizon=int(horizon))
    return {"ok": True, "report": out}


@app.post("/api/paper/strategies/scan")
def paper_strategy_scan():
    """手动触发一次扫描。与守护线程复用同一个函数，运行态也会更新。"""
    hits = _paper_strategy_scan("manual", quiet=True)
    return {"ok": True, "triggered": len(hits), "items": hits,
            "runtime": dict(_paper_strategy_state)}


@app.get("/api/paper/reconcile")
def paper_reconcile(fix: bool = False):
    """用成交流水重算现金并与账面比对。fix=true 才改写账面（不可逆，谨慎）。

    出现 drift > 0 说明某笔现金增减没落地过（历史上是守护线程重复启动导致
    的并发下单）。这类偏差不会自己报警，只会表现为「总资产涨了但对不上持仓」。
    """
    return paper_trading.reconcile_account(_paper_deps(), fix=fix)


@app.post("/api/paper/reset")
def paper_reset(body: PaperResetIn):
    """重置模拟账户（清空交易/经验/快照，回填初始资金）。须 confirm=true。"""
    if not body.confirm:
        raise HTTPException(400, "须传 confirm=true 才能重置")
    # 目标也一并清掉：净值归零后旧目标的 base_value 完全失去意义，
    # 留着只会让对比表里混进一批起点不同的样本
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE sa_paper_goals SET status = 'cancelled' "
                    "WHERE status = 'active'")
        conn.commit()
    return paper_trading.reset_account(_paper_deps(), body.initial_cash)


@app.post("/api/paper/deposit")
def paper_deposit(body: PaperDepositIn):
    """加本金（入金）：cash / initial_cash / total_value 三项同步增加。

    initial_cash 同步加是关键 —— 它是收益率分母，不同步会把入金算成
    「当天暴赚」；total_value 同步加让买入预算立即可用（不等日更快照）。
    审计流水在 data/paper_deposits.jsonl。
    """
    return paper_trading.deposit(_paper_deps(), body.amount, body.note)


@app.get("/api/paper/goal")
def paper_goal_get():
    """当前生效的目标 + 进度（进度按收盘价口径，与结算快照一致）。

    一次返回 active 目标、约束提示和历史列表，前端不用发多个请求。
    """
    deps = _paper_deps()
    total = paper_goal.current_total(deps)
    g = paper_goal.active_goal(deps)
    return {
        "current_total": total,
        "goal": paper_goal.goal_progress(g, total) if g else None,
        "constrain": paper_goal.constrain_note(deps),
        "history": [paper_goal.goal_progress(x, total) for x in
                    paper_goal.list_goals(deps, limit=30)],
    }


class PaperGoalIn(BaseModel):
    target_return_pct: float = Field(gt=0, le=100000, description="目标收益率 %，如 8 表示 8%")
    horizon_days: int = Field(gt=0, le=3650, description="期限（自然日，含今天）")
    mode: str = Field(default="observe", description="observe=只度量；constrain=临期收紧仓位")
    note: str = Field(default="", max_length=255)


@app.post("/api/paper/goal")
def paper_goal_create(body: PaperGoalIn):
    """设一个收益率目标。多个 observe 目标可并存用于对比，constrain 同时只能一个。"""
    try:
        return paper_goal.create_goal(_paper_deps(), body.target_return_pct,
                                      body.horizon_days, body.mode, body.note)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/paper/goal/{goal_id}/cancel")
def paper_goal_cancel(goal_id: int):
    """取消进行中的目标（不算达标也不算到期，status='cancelled'）。"""
    try:
        return paper_goal.cancel_goal(_paper_deps(), goal_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.post("/api/paper/goal/check")
def paper_goal_check():
    """手动跑一次目标判定（结算后自动跑，这个是给网页上的「立即检查」用）。"""
    return {"ok": True, "closed": paper_goal.evaluate_active(_paper_deps(), notify=True)}


@app.get("/api/paper/status")
def paper_status():
    """顺带把进程内线程清单回出来：用来确认守护线程没有起两份。

    历史上因为 app 被 `__main__` 和 `app` 两个模块对象各执行了一遍模块体，
    十几个守护线程全都起了两份（实测 _paper_loop 同时有 Thread-11 和 Thread-28，
    各自持有独立的 last_slot，于是同一个 slot 被判了两轮）。
    """
    conf = _conf_section("paper")
    now = datetime.now()
    iv = max(1, int(conf.get("interval_minutes", 30) or 30))
    sm_h, sm_m = _hhmm(conf.get("start_time"), 9, 35)
    em_h, em_m = _hhmm(conf.get("end_time"), 14, 40)
    cur_min = now.hour * 60 + now.minute
    in_win = sm_h * 60 + sm_m <= cur_min <= em_h * 60 + em_m
    # 下一轮还有几分钟（窗口外返回 None）
    nxt = None
    if in_win:
        nxt = iv - (cur_min % iv)
    elif cur_min < sm_h * 60 + sm_m:
        nxt = sm_h * 60 + sm_m - cur_min
    return {"running": _paper_state["running"], "settling": _paper_state["settling"],
            "current_slot": _paper_state["current_slot"],
            "interval_minutes": iv,
            "in_window": in_win,
            "trading_day": holiday_calendar.is_trading(now.date()),
            "next_in_minutes": nxt,
            "trading": paper_trading.market_session_state("", now),
            "latest_trade_time": _hhmm(conf.get("latest_trade_time"), 15, 5),
            "daemon_threads": sorted(
                t.name for t in threading.enumerate() if t.name.startswith("sa_")),
            "last_decision": _paper_state["last_decision"],
            "last_settle": _paper_state["last_settle"],
            "last_skip": _paper_state.get("last_skip")}


def _paper_strategy_loop():
    """策略对照扫描守护线程（独立于交易循环，2026-09-30）。

    为什么不能挂在交易轮次里：见下面那四点。核心是**策略探索不该依赖 LLM
    的可用性**，也不该被「用户关掉模拟交易」或「现在不是交易时段」这些与探索
    无关的条件挡住。

    频率是前端可配的（配置 → 模拟交易 → 策略扫描间隔），所以这里用短轮询
    盯「下次该扫的时间点」而不是直接 sleep 整个间隔 —— 否则把 30 分钟改成
    5 分钟要干等完原来那 30 分钟才生效，等于配了没用。
    """
    # 启动先扫一轮，不要让用户重启后干等一个间隔
    _paper_strategy_scan("startup")
    # 上一次读到的好配置。config.yaml 是整文件读写，PUT 保存的瞬间可能读到
    # 半截而让 _conf_section 返回 {}；那时若直接取默认值，会把间隔悄悄改回
    # 30 分钟，用户以为自己设了 5 分钟。
    last = {"enabled": True, "iv": 30}
    next_due = time.time() + last["iv"] * 60
    while True:
        try:
            sc = (_conf_section("paper") or {}).get("strategy")
            if isinstance(sc, dict) and sc:
                enabled = bool(sc.get("scan_enabled", True))
                iv = max(1, int(sc.get("scan_interval_minutes", 30) or 30))
                if enabled != last["enabled"] or iv != last["iv"]:
                    # 配置变了。调短间隔要把 due 提前（min 自然做到：
                    # 调长时 min 会保留原来更早的 due，不会推迟已排好的那次）；
                    # 从关到开则立刻扫一轮，不用等。
                    if enabled and not last["enabled"]:
                        next_due = time.time()
                    elif iv != last["iv"]:
                        next_due = min(next_due, time.time() + iv * 60)
                    print(f"[paper_strategy] 调度变更: "
                          f"{'开启' if enabled else '关闭'}, 间隔 {last['iv']} -> {iv} 分钟",
                          flush=True)
                last = {"enabled": enabled, "iv": iv}
            now = time.time()
            if last["enabled"] and now >= next_due:
                _paper_strategy_scan("timer")
                next_due = time.time() + last["iv"] * 60
            elif not last["enabled"]:
                next_due = now + 60
            _paper_strategy_state["current_interval"] = last["iv"]
            _paper_strategy_state["scan_enabled"] = last["enabled"]
            _paper_strategy_state["next_due"] = (
                datetime.fromtimestamp(next_due).isoformat(timespec="seconds")
                if last["enabled"] else None)
            time.sleep(min(15, max(1.0, next_due - time.time())))
        except Exception as exc:
            print(f"[paper_strategy] loop error: {exc}", flush=True)
            time.sleep(30)



def _paper_strategy_scan(trigger: str, quiet: bool = False) -> dict:
    """跑一轮策略扫描并记账（守护线程与手动按钮共用）。

    quiet=True 时只在有触发时打印（手动点按钮，每次都刷一行没意义）；
    定时任务则每轮都留一行 —— 后台任务静默干活，出问题时无从下手。
    """
    t0 = time.time()
    _paper_strategy_state["running"] = True
    try:
        hits = paper_strategy.scan_once(_paper_strategy_deps(), slot=trigger)
        _paper_strategy_state.update({
            "last_run": datetime.now().isoformat(timespec="seconds"),
            "last_trigger": trigger,
            "last_count": len(hits),
            "last_hits": hits[:20],
            "last_error": None,
            "elapsed_s": round(time.time() - t0, 1),
        })
        if hits:
            print(f"[paper_strategy] {trigger} 触发 {len(hits)} 次影子卖出: "
                  + ", ".join(f"{h.get('code')} {h.get('reason', '')}"
                              for h in hits[:5]), flush=True)
            try:
                notifier.notify(
                    f"🧪 策略对照触发 {len(hits)} 次: "
                    + "、".join(f"{h.get('code')}({h.get('reason','')[:20]})"
                                for h in hits[:5]),
                    event="paper_strategy")
            except Exception:
                pass
        elif not quiet:
            print(f"[paper_strategy] {trigger} 扫描完成，0 触发，"
                  f"用时 {_paper_strategy_state['elapsed_s']}s", flush=True)
        return hits
    except Exception as exc:
        _paper_strategy_state["last_error"] = str(exc)
        _paper_strategy_state["last_run"] = datetime.now().isoformat(timespec="seconds")
        print(f"[paper_strategy] 扫描失败: {exc}", flush=True)
        return []
    finally:
        _paper_strategy_state["running"] = False



def _paper_loop():
    """模拟交易守护线程：交易日按固定节奏反复判断，而不是盘后只判一次。

    一个交易日分三类时刻：
      1. 盘中轮次  —— [start_time, end_time] 内每 interval_minutes 跑一轮。
                     每轮先做**免 LLM 的止损扫描**（该跌的立刻走），再按需让 LLM
                     重新判断。轮次标签 slot='HH:MM'，同一 slot 内同股只判一次。
      2. 兜底补跑  —— 过了 decide_time 若当天一轮没跑过（服务中途才起来），
                     补一轮，避免整天被跳过。
      3. 收盘结算  —— settle_time 后 settle_and_reflect（错开相位给日K落库留时间）。

    幂等有两层：进程内 last_slot 防重复触发，DB 里 UNIQUE(trade_date,slot,code,side)
    兜底，所以手动触发和线程并发都不会写出重复行。
    config paper.enabled=false 时整轮跳过（改配置即生效，
    但本线程本身是进程启动时创建的，新增需重启一次）。"""
    last_slot = None          # 已跑过的 'YYYY-MM-DD HH:MM'
    last_decision_day = None  # 当天是否至少跑过一轮（兜底补跑用）
    last_settle_day = None
    while True:
        try:
            now = datetime.now()
            conf = _conf_section("paper")
            # 三态闸门（2026-10-04 改）：日历源不可用（None）时**交易轮次跳过**，
            # 结算/快照照常。原来用 is_trading() 把 None 折叠成周一~周五，
            # 导致 09-25（中秋）4 笔真实买入成交、10-01（国庆）跑了一轮 catchup。
            # 交易要求明确的 True；结算幂等、只读为主，True/None 都跑。
            _td = holiday_calendar.is_trading_day(now.date())
            if conf.get("enabled") and paper_trading.calendar_gate(_td, allow_when_unknown=True):
                dh, dm = _sched_time("paper", "decide_time")
                sh, sm = _sched_time("paper", "settle_time")
                iv = max(1, int(conf.get("interval_minutes", 30) or 30))
                sm_h, sm_m = _hhmm(conf.get("start_time"), 9, 35)
                em_h, em_m = _hhmm(conf.get("end_time"), 14, 40)
                cur_min = now.hour * 60 + now.minute
                slot = now.strftime("%H:%M")
                # 总闸门：A股/港股都没开市就不跑任何一轮。
                # 原来兜底补跑只判 `>= decide_time` 没有上界，于是 17:24/17:48
                # 还在成交（2026-09-28 实测），而那会儿行情接口返回的是当日
                # 收盘价 —— 真实盘接不到这种单。latest_trade_time 是最后
                # 允许成交的时刻（默认 15:05，A股 15:00 收市，留 5 分钟余量）。
                mkt = paper_trading.market_session_state("", now)
                last_h, last_m = _hhmm(conf.get("latest_trade_time"), 15, 5)
                within = cur_min <= last_h * 60 + last_m
                can_trade = within and mkt["open"]

                # 1) 盘中轮次：到点就跑（>= 而非 ==，迟一点起也能补上）
                due = (sm_h * 60 + sm_m) <= cur_min <= (em_h * 60 + em_m)
                on_mark = cur_min % iv == 0
                if (paper_trading.calendar_gate(_td, allow_when_unknown=False)
                        and can_trade and due and on_mark and last_slot != slot):
                    last_slot = slot
                    last_decision_day = now.date()
                    _paper_run_cycle(conf, slot, kind="intraday", trigger="interval")

                # 2) 兜底补跑：过了 decide_time 且当天还没跑过任何一轮。
                #    同样受 can_trade 约束 —— 收市后不再成交（结算不受影响）。
                elif (paper_trading.calendar_gate(_td, allow_when_unknown=False)
                      and can_trade and (now.hour, now.minute) >= (dh, dm)
                      and last_decision_day != now.date()
                      and last_slot != slot):
                    last_slot = slot
                    last_decision_day = now.date()
                    _paper_run_cycle(conf, slot, kind="catchup", trigger="decide_time")

                # 3) 收盘结算
                if (now.hour, now.minute) >= (sh, sm) and last_settle_day != now.date():
                    _paper_state["settling"] = True
                    try:
                        result = paper_trading.settle_and_reflect(_paper_deps(conf))
                        _paper_state["last_settle"] = result
                        last_settle_day = now.date()
                        print(f"[paper] settled {len(result.get('settled', []))} trades",
                              flush=True)
                    except Exception as exc:
                        _paper_state["last_settle"] = {"error": str(exc)}
                        print(f"[paper] settle error: {exc}", flush=True)
                    finally:
                        _paper_state["settling"] = False
            time.sleep(30)
        except Exception as exc:
            print(f"[paper] loop error: {exc}", flush=True)
            time.sleep(30)


def _hhmm(v, default_h: int, default_m: int) -> tuple[int, int]:
    """解析 'HH:MM'，坏了就用默认值（不抛异常，免得整个轮询线程挂掉）。"""
    try:
        h, m = str(v).split(":")
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except Exception:
        return default_h, default_m


_paper_cycle_lock = threading.Lock()   # 进程内互斥（快速失败，不等）
# 跨进程互斥：PG 咨询锁。同一把钥匙（session 级）在同一时刻只允许一个持有者，
# 老老实实建一条连接持到整轮结束。**不能只靠进程内锁** —— 调试时起第二个实例、
# 或者上一个实例没退干净，都会让两轮同时下单，而 UNIQUE 只挡得住「同 slot 同方向」，
# 挡不住「同一天不同 slot 各买一笔」。
_PAPER_LOCK_KEY = 918273645


class _PaperAdvisoryLock:
    """PG 咨询锁 contextmanager。拿不到就让调用方跳过本轮。"""

    def __init__(self, key: int = _PAPER_LOCK_KEY):
        self.key = key
        self.conn = None
        self.got = False
        # F6：区分「锁被别的进程持有」与「取锁本身报错（库不可用）」——
        # 后者以前只打一行日志，调用方拿不到原因文本。
        self.error = ""

    def __enter__(self):
        try:
            self.conn = get_conn()
            cur = self.conn.cursor()
            cur.execute("SELECT pg_try_advisory_lock(%s)", (self.key,))
            self.got = bool(cur.fetchone()[0])
            self.conn.commit()
        except Exception as exc:
            print(f"[paper] 取咨询锁失败: {exc}", flush=True)
            self.error = f"{type(exc).__name__}: {exc}"
            self.got = False
        return self.got

    def __exit__(self, *a):
        if self.conn is not None:
            try:
                cur = self.conn.cursor()
                cur.execute("SELECT pg_advisory_unlock(%s)", (self.key,))
                self.conn.commit()
            except Exception:
                pass
            try:
                self.conn.close()
            except Exception:
                pass
        return False


def _paper_note_skip(conf: dict, slot: str, kind: str, trigger: str,
                     reason: str, cls: str) -> None:
    """把「跳过本轮」的原因落到可观测处（2026-10-16 F6）。

    以前两条早退路径（进程内锁 / 咨询锁）**只在日志留一句话**，页面和
    `sa_paper_cycles` 里什么都看不到 —— 2026-10-14 用户报「两天没触发」时，
    「轮次进行中」与「整轮被跳过」在页面上无法区分，就是缺这一步。

    两类必须分开（cls）：
      busy    —— 上一轮还在跑（正常节奏；一轮 30~50 分钟是已接受的成本）
      blocked —— 咨询锁被他进程持有 / 取锁报错（库不可用）→ 真正的「整轮被跳过」

    落库用 record_cycle（同一 date+slot 覆盖写）：若之后同 slot 真跑了一轮，
    会把它覆盖掉，不会留下过期信息。纯可观测性，不参与任何决策/成交。
    """
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _paper_state["last_skip"] = {"slot": slot, "kind": kind, "trigger": trigger,
                                 "reason": reason, "class": cls, "ts": stamp}
    note = (f"⏭ 跳过：上一轮进行中（进程内锁，非故障）｜{stamp}"
            if cls == "busy" else
            f"⏭ 跳过：整轮被跳过 —— {reason}｜{stamp}")
    try:
        paper_trading.record_cycle(
            _paper_deps(conf), datetime.now().strftime("%Y-%m-%d"), slot,
            kind=kind, trigger=trigger, note=note)
    except Exception as exc:      # noqa: BLE001
        print(f"[paper] 跳过原因落库失败（不影响本轮跳过）: {exc}", flush=True)


def _paper_run_cycle(conf: dict, slot: str, kind: str = "intraday",
                     trigger: str = "", only: set | None = None) -> dict:
    """跑一轮盘中判断：先免 LLM 止损，再（按需）LLM 重新决策，最后记台账。

    两道互斥：进程内 Lock + PG 咨询锁。任一拿不到就**跳过本轮**而不是并发跑 ——
    并发会让同一天同一只票下两笔单，正是 09-24 踩过的那个坑。
    35 只票一轮要十几分钟，很容易撞上下一个 30 分钟刻度，所以这个跳过是常态。
    """
    t0 = time.time()
    me = f"pid={os.getpid()} thread={threading.current_thread().name}"
    if not _paper_cycle_lock.acquire(blocking=False):
        print(f"[paper] {slot} {me} 上一轮还在跑（进程内锁），跳过本轮", flush=True)
        _paper_note_skip(conf, slot, kind, trigger,
                         "上一轮进行中（进程内锁）", cls="busy")
        return {"slot": slot, "kind": kind, "skipped_reason": "上一轮进行中"}
    adv = _PaperAdvisoryLock()
    if not adv.__enter__():
        _paper_cycle_lock.release()
        reason = (f"取咨询锁失败（库不可用？）: {adv.error}" if adv.error
                  else "另一进程持有咨询锁")
        print(f"[paper] {slot} {me} {reason}，跳过本轮", flush=True)
        _paper_note_skip(conf, slot, kind, trigger, reason, cls="blocked")
        return {"slot": slot, "kind": kind, "skipped_reason": reason}
    _paper_state["running"] = True
    _paper_state["current_slot"] = slot
    acted = holds = skipped = 0
    err = ""
    _miss_txt = ""          # 未成交逐条理由；finally 里要用，必须先初始化
    print(f"[paper] {slot} {me} {kind}/{trigger} 开跑", flush=True)
    try:
        deps = _paper_deps(conf)
        # 🔴 **开跑就先落一行台账**（2026-10-14 用户报「今日各轮记录也没有记录」）。
        #   原来只在 finally 里写，而 finally 只有**整轮跑完**才执行 ——
        #   一轮 43 只串行、每只 4~10 分钟（辩论开着）要几小时，
        #   于是轮次进行中页面永远是空的，看起来像「根本没跑」。
        #   纯粹是台账/可观测性，**不参与任何决策或成交**。
        #
        # ⚠️ 这里只刷 `elapsed_ms`（表示「还活着，已跑多久」），**不动**
        #   planned/acted/holds/skipped —— 那四个是**整轮跑完后的最终值**，
        #   拿中途的计数去覆盖它们会让页面上的数字自相矛盾
        #   （「计划 12 / 成交 0」，其实只是判了 12 只、还没到成交阶段）。
        #   要显示精确的「已判 X/43」需要加一列 note，那是改 schema，得先问用户。
        def _tick(seen: int = 0, total: int = 0, last_code: str = "") -> None:
            nonlocal _tick_seen, _tick_total, _tick_code
            _tick_seen, _tick_total, _tick_code = seen, total, last_code
            try:
                paper_trading.record_cycle(
                    deps, datetime.now().strftime("%Y-%m-%d"), slot,
                    kind=kind, trigger=trigger,
                    planned=acted + holds + skipped, acted=acted,
                    holds=holds, skipped=skipped,
                    elapsed_ms=int((time.time() - t0) * 1000), error=err,
                    note=("已判 %d/%d，最后 %s" % (seen, total, last_code)
                          if total else "准备中"))
            except Exception as tick_exc:      # noqa: BLE001
                print(f"[paper] 台账更新失败（不影响本轮）: {tick_exc}", flush=True)

        _tick_seen = _tick_total = 0
        _tick_code = ""
        _tick()
        # 1) 止损：不需要 LLM，先做，保证该跑的止损不会被 LLM 延迟/解析失败拖掉
        # 锚定股豁免严格止损（2026-11-09 用户要求：「锚定策略的股，不适用严格止损」）。
        # 这里只取锚定配置（纯字典归一化、无副作用）；seed_mirror 必须留在止损
        # 之后 —— 否则同一轮刚播的镜像仓会立刻被止损卖掉（2026-11-09 实发两次）。
        _anchor = paper_anchor.load_conf(conf.get("anchor") or {})
        _anchor_code = ""
        if _anchor.get("enabled") and _anchor.get("code"):
            _anchor_code = str(_anchor["code"]).strip()
        sl = paper_trading.check_stop_loss(deps, slot,
                                          anchor_code=_anchor_code or None)
        acted += len(sl.get("sold", []))
        _tick()
        # 2) 重新决策
        targets = only
        if targets is None and conf.get("judge_holdings_only"):
            with deps["get_conn"]() as conn:
                cur = conn.cursor()
                cur.execute("SELECT code FROM sa_watchlist")
                wset = {r[0] for r in cur.fetchall()}
            from paper_trading import _derive_paper_positions
            with deps["get_conn"]() as conn:
                targets = set(_derive_paper_positions(conn.cursor()).keys()) & wset
        # 锚定模式（2026-11-08 用户澄清：锚定是**独立轨道、优先级最高**，
        # 不收窄其他票 —— 其他自选照常决策，锚定票由 run_decisions 的
        # anchor_code 保证永远在候选（空仓回补也不被挤掉）、成交排最前。
        # 锚定股豁免严格止损（2026-11-09 用户要求），其余持仓照常止损。
        # 镜像建仓走 seed_mirror（幂等，一次性种子，失败不拖住决策轮）。
        if _anchor.get("enabled") and _anchor.get("code"):
            seed_res = paper_anchor.seed_mirror(deps, _anchor)
            print(f"[paper] 锚定 {_anchor_code}: {seed_res.get('reason')}",
                  flush=True)
        res = paper_trading.run_decisions(deps, slot=slot, only=targets,
                                          progress_fn=_tick,
                                          anchor_code=_anchor_code or None)
        decided = res.get("decided", [])
        for d in decided:
            if d.get("executed"):
                acted += 1
            elif d.get("action") == "hold":
                holds += 1
            else:
                skipped += 1
        planned = len(decided) + len(sl.get("sold", []))
        # 2.5) 做 T（2026-10-11）。**必须排在止损之后** —— 止损优先是不可
        # 协商的纪律：不允许「今天做 T 所以先不卖」。做 T 只动机动仓（默认 30%），
        # 且成交仍走 _execute_decision 的 T+1 / 资金 / 时段闸门。
        t_res = None
        if (conf.get("t_trading") or {}).get("enabled"):
            try:
                t_res = t_trading.scan_once(deps, conf.get("t_trading") or {},
                                            slot=slot,
                                            max_codes=int(
                                                (conf.get("t_trading") or {}).get(
                                                    "max_codes") or 0))
                acted += int(t_res.get("acted") or 0)
                planned += sum(1 for it in (t_res.get("items") or [])
                               if it.get("action") in ("t_sell", "t_buy"))
            except Exception as exc:      # noqa: BLE001
                # 做 T 失败绝不能带走整轮 —— 它是最后一步，前面止损/决策已经完成
                print(f"[paper] 做T扫描失败（不影响本轮其它决策）: {exc}", flush=True)
                t_res = {"error": str(exc)[:160]}
            _paper_state["last_t"] = t_res
        # 2.6) 锚定回补监控（2026-11-07）：空仓起始日落库 + 超期告警。
        # **只监控不下单** —— 回补时机仍由 LLM 结合注入的预案决定。
        if _anchor.get("enabled") and _anchor.get("code"):
            try:
                _rw = paper_anchor.refill_watch(deps, _anchor)
                if _rw.get("alerted"):
                    print(f"[paper] 锚定 {_anchor['code']} 回补超期告警已推送",
                          flush=True)
            except Exception as exc:      # noqa: BLE001
                print(f"[paper] 锚定回补监控失败（不影响本轮）: {exc}", flush=True)
        _paper_state["last_decision"] = res
        # 🔴 未成交的逐条理由落进台账 note（见 paper_trading.build_miss_note 的
        #   docstring —— 为什么原来查不到、为什么不插 sa_paper_trades 行）。
        _miss_txt = paper_trading.build_miss_note(res.get("decided") or [], sl)
        if _miss_txt:
            print(f"[paper] {slot} {me} {_miss_txt[:600]}", flush=True)
        print(f"[paper] {slot} {me} {kind}: 判断 {planned} 成交 {acted} 观望 {holds} "
              f"未成交 {skipped} 用时 {time.time()-t0:.0f}s", flush=True)
        _tick(_tick_total, _tick_total, _tick_code)
    except Exception as exc:
        err = str(exc)
        traceback.print_exc()
        print(f"[paper] cycle {slot} error: {exc}", flush=True)
    finally:
        elapsed = int((time.time() - t0) * 1000)
        try:
            # note：运行中是「已判 X/Y」，跑完后换成**未成交的逐条理由**
            # （见上面那段）。两者不会同时出现，所以一个字段够用。
            paper_trading.record_cycle(
                _paper_deps(conf), datetime.now().strftime("%Y-%m-%d"), slot,
                kind=kind, trigger=trigger, planned=acted + holds + skipped,
                acted=acted, holds=holds, skipped=skipped, elapsed_ms=elapsed,
                error=err, note=_miss_txt)
        except Exception:
            pass
        _paper_state["running"] = False
        _paper_state["current_slot"] = None
        adv.__exit__(None, None, None)     # 先放 PG 锁
        _paper_cycle_lock.release()        # 再放进程内锁
    return {"slot": slot, "kind": kind, "acted": acted, "holds": holds,
            "skipped": skipped, "elapsed_ms": elapsed, "error": err}


# ---------------- 新闻（多渠道免费抓取，见 news_fetcher.py） ----------------

import news_fetcher
import notifier

# 量化策略库 / 本地行情 / 回测的建表 DDL（见 schema_strategy_lib.sql）。
# 放独立文件的原因：init_db 的 ddl 用 split(";") 拆语句，长段 DDL 塞进
# 几千行的主字符串里很难维护。**注释必须逐行以 -- 开头**（用 # 会让 init_db
# 报 syntax error at or near "#" —— 这个坑本仓库踩过三次）。
# 位置必须在 init_db() 被调用之前：顶部的常量区最稳，不依赖任何调用顺序。
try:
    STRATEGY_LIB_DDL = (Path(__file__).resolve().parent
                        / "schema_strategy_lib.sql").read_text(encoding="utf-8")
except Exception as _exc:
    STRATEGY_LIB_DDL = ''
    print(f"[schema] 策略库 DDL 读取失败，相关功能不可用: {_exc}", flush=True)

CONFIG_FILE = BASE_DIR / "config.yaml"

_news_state = {"fetching": False, "last_run": None, "last_result": None}


def _read_conf() -> dict:
    return news_fetcher.load_config()


def _yaml_flow(val) -> str:
    """把 Python 值渲染成 YAML flow 风格（``{enabled: true, url: ''}``）。

    用 yaml.safe_dump 而不是手拼 f-string：searxng 的 url 可能含 ``:``、``#``、
    中文，手拼必须逐个加引号，漏一个就把配置文件写成非法 YAML，
    而这个函数的调用方（_write_conf_locked）**不做回读校验** ——
    写坏了要等到下一次 load_config 才炸，那时已经晚了。
    """
    import yaml
    return yaml.safe_dump(val, allow_unicode=True, default_flow_style=True,
                          sort_keys=False).strip().rstrip("\n")


def _write_conf(conf: dict) -> None:
    """把新闻配置写回 config.yaml（notify / bili 段由各自模块维护）。

    config.yaml 有 news / bili / notify 等多个模块段，整文件重写会互相踩，
    所以只替换 news: 块本身的行（含其上方紧邻的注释头），其余原样保留。

    整个函数体在 conf_util.WRITE_LOCK 内：它与「调度设置」页的整文件重写
    （PUT /api/schedule）都是读-改-写整文件，并发会丢段。
    """
    with conf_util.WRITE_LOCK:
        _write_conf_locked(conf)


def _write_conf_locked(conf: dict) -> None:
    """_write_conf 的实际写盘逻辑（调用方需已持有 conf_util.WRITE_LOCK）。"""
    ch = conf["channels"]
    # 渠道**通用序列化**，不硬编码渠道名。
    # 原来这里逐个 f-string 写死 eastmoney/baidu/sina/duckduckgo 四个，
    # 结果 2026-10-01 新加的 ak_em/bing/searxng 以及健康度参数
    # 在网页点一次「保存设置」就被静默抹掉 —— 配置文件里的渠道少一个，
    # 而界面上的复选框还亮着，看起来「保存成功了」。
    ch_lines = ["  channels:"]
    for cname, cval in ch.items():
        ch_lines.append(f"    {cname}: {_yaml_flow(cval)}")
    news_block = "\n".join([
        "# Stock Advisor 新闻抓取配置",
        "# 网页「新闻」标签页也可修改以下配置（保存后下一轮抓取生效）",
        "# 各渠道实测可用性见 news_fetcher.py 文件头的表格；排查先跑 news_fetcher.py --health",
        "news:",
        *ch_lines,
        f"  fetch_interval_minutes: {conf['fetch_interval_minutes']}",
        f"  items_per_query: {conf['items_per_query']}",
        f"  keywords_extra: {json.dumps(conf.get('keywords_extra', []), ensure_ascii=False)}",
        "  # 渠道健康度：连续失败 N 次后跳过整轮 M 分钟。",
        "  # 「HTTP 200 但 0 条」不算失败（那是正常空结果），只有连接异常/反爬/解析失败才计数。",
        f"  health_fail_threshold: {conf.get('health_fail_threshold', 3)}",
        f"  health_cooldown_minutes: {conf.get('health_cooldown_minutes', 30)}",
    ])
    old = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
    lines = old.splitlines()
    # news: 块范围 = 其注释头 + news: 行 + 块体 + 块后空行。
    # 下一段的注释头（空行之后、下一个顶层 key 之前）属于下一段，必须保留。
    start = next((i for i, l in enumerate(lines) if l.rstrip() == "news:"), None)
    if start is None:
        new_text = old.rstrip("\n") + ("\n" if old.strip() else "") + news_block + "\n"
    else:
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j] and not lines[j][0].isspace() and not lines[j].startswith("#"):
                end = j
                break
        head = start
        # 上方紧邻的注释行和空行都归属新闻段（避免旧注释/空行残留堆积）
        while head > 0 and (lines[head - 1].startswith("#") or not lines[head - 1].strip()):
            head -= 1
        # 块尾到下一段之间：先跳过空行，再跳过下一段自己的注释头 → 从注释头处接上
        seg = end
        while seg < len(lines) and not lines[seg].strip():
            seg += 1
        seg_with_comment = seg
        while seg_with_comment > 0 and lines[seg_with_comment - 1].startswith("#"):
            seg_with_comment -= 1
        new_text = "\n".join(lines[:head]).rstrip("\n")
        if new_text:
            new_text += "\n\n"
        new_text += news_block + "\n"
        if seg < len(lines):  # 后面还有别的段（含其注释头）：补空行分隔后原样接上
            new_text += "\n" + "\n".join(lines[seg_with_comment:]) + "\n"
    CONFIG_FILE.write_text(new_text, encoding="utf-8")


class ConfIn(BaseModel):
    fetch_interval_minutes: int | None = Field(default=None, ge=0, le=1440)
    items_per_query: int | None = Field(default=None, ge=1, le=50)
    channels: dict | None = None


@app.get("/api/brain")
def brain_map():
    """系统大脑白盒 —— 前端「🧠 决策大脑」页的唯一数据源（2026-11-14 用户要求
    「白盒化系统逻辑，页面是动的，介绍数据的流动，决策怎么来的」）。

    **设计铁律：这里不做任何硬编码描述 —— 每个节点的开关、参数、说明都
    在请求时从真实配置/真实模块常量里读**。用户改 config.yaml（开辩论、
    调门槛）或改 news_context 常量，本端点返回的管道结构自动跟着变，
    前端页面随之刷新 —— 「后续改动逻辑都要动态改动逻辑介绍页」由此成立：
    改逻辑的人只需保证逻辑本身更新了它引用的常量/配置，这个页面就永远不会
    与真实行为脱节。

    返回结构：
      sources[]   : 数据从哪来（采集渠道 + 各自的启停状态）
      brain       : 消息面大脑（news_context）的实时规则常量与效果统计
      pipelines[] : 三条决策管道（模拟盘 LLM+辩论 / 实盘买卖评审 / 实盘做T），
                    每条是 stages[] 顺序流，每个 stage 带 enabled/params/desc；
      stats       : 各管道近期的真实活动数据（轮次/条数），证明管道活着。
    """
    import news_context as NC
    import debate as debate_mod

    paper_conf = _conf_section("paper") or {}
    debate_conf = debate_mod.load_debate_conf(paper_conf)
    news_conf = _read_conf()
    t_conf = paper_conf.get("t_trading") or {}

    # ---- 数据源层：全部从真实配置读启停 ----
    channels = []
    for name, ch in (news_conf.get("channels") or {}).items():
        if not isinstance(ch, dict):
            continue
        channels.append({"name": name, "enabled": bool(ch.get("enabled")),
                         "desc": {"eastmoney": "东财快讯（按股票名抓）",
                                  "bing": "Bing 新闻搜索（关键词轮）",
                                  "searxng": "SearxNG 元搜索（关键词轮）",
                                  "ak_em": "AKShare 东财频道",
                                  }.get(name, name)})
    sources = [
        {"name": "行情/K线", "enabled": True,
         "desc": "东财+腾讯双源：实时价、240日K、5分钟分时、港币汇率"},
        {"name": "新闻采集", "enabled": any(c["enabled"] for c in channels),
         "desc": "关键词轮（利好/利空词）+股票名轮，渠道 %d 个开着 %d 个" % (
             len(channels), sum(1 for c in channels if c["enabled"]))},
        {"name": "社媒信号", "enabled": bool((paper_conf.get("social") or {}).get("enabled", True)),
         "desc": "公众号/B站/微博/X 采集，喂模拟盘决策上下文"},
        {"name": "事件日历", "enabled": True,
         "desc": "解禁/禁售/锁定讨论（180天窗）+财报预案窗口"},
    ]

    # ---- 消息面大脑：常量直接读模块（改 news_context 即改页面） ----
    brain = {
        "module": "news_context",
        "rules": [
            {"k": "评级词优先", "v": "、".join(NC.RATING_KW),
             "d": "标题命中即优先占名额（SQL 再按「股票名+机构看空词」定向捞14天）"},
            {"k": "转载合并", "v": "前12实义字（剥『快讯：』类前缀）",
             "d": "同一件事多家报道合成一条，标 ×N家"},
            {"k": "相关性分层", "v": "公司级优先，行业/宏观至多%d条" % NC.MACRO_QUOTA,
             "d": "标题不含股票名/自选股搜索词的全市场要闻（策略文/无关快讯）"
                  "尾部限流，不再挤占名额（2026-11-15：智谱10个名额被8条无关文吃掉）"},
            {"k": "语义去重", "v": "标题向量余弦 ≥%.2f 合并" % NC.TITLE_SIM_TH,
             "d": "bge-m3 标题向量（入库时算一次存 sa_news.title_vec），"
                  "前缀规则抓不到的换标题转载由这层合并；向量缺失自动退回纯规则"},
            {"k": "利空计分", "v": "%.0f分/条，封顶%.0f" % (NC.NEWS_NEG_W, NC.NEWS_NEG_CAP),
             "d": "买入判 con、卖出判 pro（模拟盘喂LLM时同权重中性呈现）"},
            {"k": "利好计分", "v": "%.0f分/条，封顶%.0f" % (NC.NEWS_POS_W, NC.NEWS_POS_CAP),
             "d": "买入判 pro、卖出判 con"},
        ],
        "quota": NC.NEWS_QUOTA,
        "shared_by": ["模拟盘 LLM 交易员", "实盘买卖评审", "新闻列表页去重"],
    }

    # ---- 三条决策管道：stage 的 enabled 全部来自真实配置 ----
    paper_pipeline = {
        "id": "paper", "name": "🧪 模拟盘（LLM 决策 + 辩论）",
        "trigger": "盘中每30分钟一轮 + 15:35 收盘决策轮",
        "stages": [
            {"name": "① 上下文组装", "enabled": bool(paper_conf.get("enabled", True)),
             "desc": "行情+60日K摘要+统一消息面(评级置顶/去重/判据块)+社媒+解禁事件+账户现状"},
            {"name": "② LLM 分析师", "enabled": True,
             "desc": "生成个股分析报告（模拟盘候选池=自选股）"},
            {"name": "③ LLM 交易员第一轮", "enabled": True,
             "desc": "输出 action/confidence/仓位，信心>=%d 才触发辩论" % debate_conf["min_confidence"]},
            {"name": "④ 多空辩论", "enabled": bool(debate_conf["enabled"]),
             "desc": "Bull→Bear→Research Manager 裁决，%d 轮，3次LLM/票；"
                     "stabilize_rating=%s（翻面须引新证据）" % (
                         debate_conf["max_rounds"],
                         "开" if debate_conf["stabilize_rating"] else "关")},
            {"name": "⑤ 评级否决", "enabled": bool(debate_conf["enforce_rating"]),
             "desc": "Judge 强看空(Sell/Underweight)时否决 buy→hold，只拦反向新增风险"},
            {"name": "⑥ 二轮决策+成交", "enabled": True,
             "desc": "辩论结论注入后重决策；资金/持仓数/T+1/单票上限/同日反向闸门在代码层兜底"},
        ]}

    review_stages = []
    review_pipeline = {
        "id": "review", "name": "🛡 实盘买卖评审（只读护栏，你说『我要买X』时触发）",
        "trigger": "对话/nanobot 调 /api/trade-review，秒级响应，零LLM",
        "stages": [
            {"name": "① 硬阻塞检查", "enabled": True,
             "desc": "手数整数倍/超可卖/超资金 —— 任一命中直接 dissuade"},
            {"name": "② 行情与K线判据", "enabled": True,
             "desc": "240日K趋势(MA20/60)、追高闸门、分时止跌、做T方向(VWAP)"},
            {"name": "③ 市场温度", "enabled": True, "desc": "A股/港股各自的温度计，>=70过热/<=30过冷"},
            {"name": "④ 财报窗口", "enabled": True, "desc": "event_risk 预案，临近披露日风险提示"},
            {"name": "⑤ 同日反向", "enabled": True, "desc": "今天已成交的反向腿，降权重提示"},
            {"name": "⑥ 消息面", "enabled": True,
             "desc": "统一大脑 news_context：评级置顶+去重+按条计分，与模拟盘同源"},
            {"name": "⑦ 判决", "enabled": True,
             "desc": "pro/con 净分：≥+25 support / ≤-35 dissuade / 其间 caution；缺口如实写进 gaps"},
        ]}
    review_stages = review_pipeline["stages"]

    # ---- 活动统计：证明管道活着（异常不影响页面，返回 None 即可） ----
    stats: dict = {"news_total": None, "last_trade_review": None,
                   "last_paper_cycle": None, "t_recent": None}
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM sa_news")
            stats["news_total"] = cur.fetchone()[0]
            cur.execute("SELECT trade_date, kind, acted, planned FROM sa_paper_cycles "
                        "ORDER BY id DESC LIMIT 1")
            r = cur.fetchone()
            if r:
                stats["last_paper_cycle"] = {"date": str(r[0]), "kind": r[1],
                                             "acted": r[2], "planned": r[3]}
            cur.execute("SELECT count(*) FROM sa_t_advisory_log "
                        "WHERE created_at > now() - interval '3 days'")
            stats["t_recent"] = cur.fetchone()[0]
    except Exception:
        pass

    t_pipeline = {
        "id": "t", "name": "🔁 实盘做T（纯规则引擎）",
        "trigger": "止损检查后定时扫描持仓",
        "stages": [
            {"name": "① 总开关", "enabled": bool(t_conf.get("enabled", False)),
             "desc": "t_trading.enabled —— 决定是否**真实成交**。当前停用时，"
                     "big_drop降本/spike异动减持/趋势减仓仍以**只建议不下单**"
                     "模式运行（近3天已产出 %s 条建议）" % (stats["t_recent"] if stats["t_recent"] is not None else "—")},
            {"name": "② 机动仓额度", "enabled": True,
             "desc": "持仓×机动比例向下取整，不足一手不做"},
            {"name": "③ 方向判定", "enabled": True,
             "desc": "日线趋势×分时VWAP → bull/bear/flat；flat 一律不做（做反T比不做惨）"},
            {"name": "④ 买回分支", "enabled": True,
             "desc": "锚=上次T成交价；下行方向必须先止跌确认才接回"},
            {"name": "⑤ 高抛分支", "enabled": True,
             "desc": "四层基准锚任一层高出门槛（含真实往返成本×安全倍数）才卖"},
            {"name": "⑥ 频次上限", "enabled": True, "desc": "单日高抛/补回次数封顶"},
        ]}

    return {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "sources": sources, "brain": brain,
        "pipelines": [paper_pipeline, review_pipeline, t_pipeline],
        "stats": stats,
    }


@app.get("/api/news")
def list_news(code: str = "", limit: int = 30, q: str = ""):
    """读已抓取的新闻（可按股票过滤），新→旧。每条附 related：关联的全部自选股代码。

    code 过滤时同时匹配主 code 与关联表（sa_news_related），保证按股筛选不漏关联新闻。
    q=关键词检索（2026-11-14 用户要求，与公众号检索同款）：扫标题/媒体/来源渠道；
    sa_news 不存正文，所以只搜这三处。% 和 _ 转义，检索时 limit 上限放宽到 200。

    ⚠️ 只列**有发布时间**的新闻，且不回退 fetched_at（用户 2026-10-08 定）：
    没有发布时间的条目时效未知，列出来会让人当成新消息看。
    """
    kw = (q or "").strip()
    limit = max(1, min(limit, 200 if kw else limit))
    params: list = []
    # 未来时间上界：与 _paper_news_rows 同一道闸门（见那里的第四条），
    # 否则库里历史坏行（被当成 UTC 的北京时间）会永远占据最新列表。
    conds = ["n.publish_time IS NOT NULL",
             "n.publish_time <= now() + interval '1 hour'"]
    join = ""
    if re.fullmatch(r"\d{5,6}", code or ""):
        target = code if len(code) == 6 else code.zfill(5)
        join = "LEFT JOIN sa_news_related r ON r.url = n.url "
        conds.insert(0, "(n.code = %s OR r.code = %s)")
        params += [target, target]
    if kw:
        esc = kw.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        like = f"%{esc}%"
        conds.append("(n.title ILIKE %s OR n.media ILIKE %s OR n.source ILIKE %s)")
        params += [like] * 3
    # DISTINCT ON 要求 ORDER BY 以 url 打头，所以去重必须放子查询里；
    # 否则外层 LIMIT 取的是 url 序最靠前的 N 条而不是最新的 N 条。
    sql = ("SELECT code, title, url, source, media, publish_time, fetched_at, sentiment, title_vec FROM ("
           "  SELECT DISTINCT ON (n.url) n.code, n.title, n.url, n.source, n.media, "
           "         n.publish_time, n.fetched_at, n.sentiment, n.title_vec FROM sa_news n "
           + join +
           "  WHERE " + " AND ".join(conds) +
           "  ORDER BY n.url, n.publish_time DESC"
           ") t ORDER BY publish_time DESC LIMIT %s")
    params.append(limit)
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
        # 批量取这批 URL 的全部关联（含主 code）
        if rows:
            urls = [r["url"] for r in rows]
            cur.execute(
                "SELECT url, code FROM sa_news_related WHERE url = ANY(%s)",
                (urls,))
            rel: dict[str, list[str]] = {}
            for u, c in cur.fetchall():
                rel.setdefault(u, []).append(c)
            for r in rows:
                codes = rel.get(r["url"], [r["code"]])
                r["related"] = codes
    for r in rows:
        for key in ("publish_time", "fetched_at"):
            r[key] = r[key].isoformat(timespec="seconds") if r[key] else None
    # 内容去重（2026-11-14 用户要求）：同一件事多家转载不重复占名额，
    # 规则与实盘评审/模拟盘同一份（news_context.dedup_news，保留全部
    # 字段 + 标 dup_count「×N 家」）。
    try:
        rows = news_context.dedup_news(rows)
    except Exception:
        # dedup 正常会剥离 title_vec（内部字段不进响应）；异常兜底也要剥，
        # 否则 1024 维浮点数组会把响应撑爆。
        for r in rows:
            r.pop("title_vec", None)
    return rows


@app.get("/api/event-calendar")
def list_event_calendar(code: str = "", limit: int = 100):
    """事件日历（模型发布/开源/权重可下载/仓库上线）——**每条带原链接与原发稿时刻**。

    口径分开存（用户 2026-12-28 定调）：市场交易的是「仓库先出现」这个预期，
    而「权重真能下载」当天反而可能暴跌 ⇒ 四种口径必须能分开查。
    返回里 publish_raw = 页面上的原发稿时刻原文，time_source = 这个时刻从哪儿来，
    source_url = 原链接（一手来源：官方博客 / GitHub / HF / 交易所报道）。
    event_time 拿不到精确时刻时是 null（不编时刻）。
    """
    if event_calendar is None:
        return {"ok": False, "error": "事件日历模块未装载", "events": [], "count": 0}
    try:
        with get_conn() as conn:
            rows = event_calendar.list_events(conn, code=code, limit=limit)
    except Exception as exc:                                # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200], "events": [], "count": 0}
    data = event_calendar.to_jsonable(rows)
    return {"ok": True, "count": len(data), "events": data}


@app.post("/api/news/fetch")
def trigger_news_fetch():
    """立即抓一轮（后台线程执行，立即返回）。"""
    if _news_state["fetching"]:
        return {"ok": True, "status": "已在抓取中，请稍后"}
    _news_state["fetching"] = True
    news_fetcher.reset_progress()

    def _run():
        try:
            _news_state["last_result"] = news_fetcher.fetch_watchlist(_read_conf())
        except Exception as exc:
            _news_state["last_result"] = {"error": str(exc)}
        finally:
            _news_state["last_run"] = datetime.now().isoformat(timespec="seconds")
            _news_state["fetching"] = False

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "status": "抓取已启动"}


@app.get("/api/news/status")
def news_status():
    """抓取状态。progress/health 让「抓取中…」不再是一句没有信息量的话。

    - progress：已抓 N/总数、当前标的、当前渠道、各渠道累计耗时、跳过原因
    - health  ：各渠道 ok/fail 次数与冷却剩余（排查「为什么这轮没抓到」先看它）
    """
    return {"fetching": _news_state["fetching"], "last_run": _news_state["last_run"],
            "last_result": _news_state["last_result"],
            "progress": news_fetcher.get_progress(),
            "health": news_fetcher.health_snapshot()}


@app.get("/api/config")
def get_config():
    return _read_conf()


@app.put("/api/config")
def update_config(body: ConfIn):
    conf = _read_conf()
    if body.fetch_interval_minutes is not None:
        conf["fetch_interval_minutes"] = body.fetch_interval_minutes
    if body.items_per_query is not None:
        conf["items_per_query"] = body.items_per_query
    if body.channels:
        for name, val in body.channels.items():
            if name not in conf["channels"]:
                continue
            if isinstance(val, dict):
                # searxng 这类渠道除 enabled 外还有 url / timeout，
                # 整段覆盖（前端会回传完整对象），只接受已知键以免塞进脏字段
                conf["channels"][name].update(
                    {k: v for k, v in val.items()
                     if k in conf["channels"][name]})
            else:
                conf["channels"][name]["enabled"] = bool(val)
    _write_conf(conf)
    return _read_conf()


# ---------------- 完整配置（config_schema.py：所有 config.yaml 项都能在网页改） ----------------
#
# 这是**通用入口**：模式里声明的每个键都能在这里读写，不必为每个模块手写输入框。
# 与并存的专用入口（/api/schedule、/api/llm/config、/api/notify/config…）写的是同一个
# config.yaml，都走 conf_util.WRITE_LOCK。
#
# 三条安全约定：
#  1. 写回前**逐项 coerce + 范围校验**，任何一项不合法就整批拒绝（400），
#     避免「写了一半、剩下的还是旧的」这种半成品配置。
#  2. 只写**真的变了**的键（set_nested_key 是行级手术），其余键、注释、
#     兄弟段一律原样保留。
#  3. secret 项（api_key / auth_code / mp.auth）前端只回掩码；回传掩码或空串
#     一律视为「不修改」，绝不用掩码覆盖真值。

def _load_config_yaml() -> dict:
    try:
        import yaml
        return yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def _unknown_keys(conf: dict) -> list[str]:
    """config.yaml 里有、但模式未覆盖的键（返回 `段.点号键` 形式）。

    刻意**不删除**它们（可能是我不知道的手工配置），但要在页面上如实报出来——
    「所有配置项都能改」这句话必须诚实，否则用户改完却发现某个键管不了。
    """
    known = config_schema.field_index()          # {(段, 点号键): 字段}
    out: list[str] = []

    def walk(node: dict, sec: str, prefix: str) -> None:
        for k, v in node.items():
            dotted = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                # 该 dict 只要有任一字段落在它下面，就认为「已覆盖」，继续往下走
                if not any(s == sec and (d == dotted or d.startswith(dotted + "."))
                           for s, d in known):
                    out.append(f"{sec}.{dotted}")
                else:
                    walk(v, sec, dotted)
            elif (sec, dotted) not in known:
                out.append(f"{sec}.{dotted}")

    for sec, val in conf.items():
        if sec not in config_schema.SCHEMAS:
            # 整段不在清单里：**段名本身**要报出来（2026-12-28 修）。
            # 原来这里直接 continue ⇒ 微信/页面都以为「没有未覆盖的键」，
            # 而实际这一整段谁都改不了 —— 诚实报告比假装干净重要。
            out.append(sec)
            continue
        if isinstance(val, dict):
            walk(val, sec, "")
        elif (sec, "") not in known:
            out.append(sec)
    return out


@app.get("/api/config/schema")
def config_schema_get():
    """配置模式（前端按它动态生成表单）。"""
    return {"sections": config_schema.schema_json()}


@app.get("/api/config/all")
def config_all_get():
    """全部配置项的当前值（模式默认值 → 各模块 DEFAULT_* → config.yaml 依次覆盖）。

    每个字段回：{value, is_default, has_value(secret 项)}。
    """
    conf = _load_config_yaml()
    dflt = config_schema.defaults()
    sections = []
    for meta in config_schema.schema_json():
        rows = []
        for f in meta["fields"]:
            sec = meta["section"]
            cur = conf_util.get_nested(conf.get(sec) or {}, f["key"])
            dft = conf_util.get_nested(dflt.get(sec) or {}, f["key"], f["default"])
            is_default = (cur is None) or (cur == dft)
            if f["secret"]:
                val, extra = ("", {"has_value": bool(cur)}) if cur else ("", {"has_value": False})
            else:
                val, extra = (dft if cur is None else cur), {}
            rows.append({**f, "value": val, "is_default": is_default, **extra})
        sections.append({**meta, "rows": rows})
    return {"sections": sections, "unknown": _unknown_keys(conf)}


class ConfigAllIn(BaseModel):
    # {段: {点号键: 值}}。允许空 dict（= 什么都不改）
    values: dict = Field(default_factory=dict)


@app.put("/api/config/all")
def config_all_put(body: ConfigAllIn):
    """批量写配置。整批校验通过后才落盘；只写变化的键。"""
    known = config_schema.field_index()
    ops: list[tuple[str, str, object]] = []
    skipped: list[str] = []
    errors: list[str] = []
    for sec, kv in (body.values or {}).items():
        if sec not in config_schema.SCHEMAS:
            errors.append(f"未知的配置段：{sec}")
            continue
        if not isinstance(kv, dict):
            errors.append(f"{sec} 的值必须是对象")
            continue
        for key, raw in kv.items():
            field = known.get((sec, key))
            if not field:
                errors.append(f"{sec} 不支持字段 {key}")
                continue
            try:
                val, skip = config_schema.coerce(sec, key, raw, field)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            if skip:
                skipped.append(f"{sec}.{key}")
                continue
            ops.append((sec, key, val))
    if errors:
        # 一项都不写：半成品配置比不改更危险
        raise HTTPException(400, "；".join(errors[:8]))
    if not ops:
        return {"ok": True, "written": [], "skipped": skipped}
    conf_util.write_many(CONFIG_FILE, key_ops=ops)
    print(f"[config] 页面改了 {len(ops)} 项: "
          + ", ".join(f"{s}.{k}" for s, k, _ in ops[:12])
          + ("…" if len(ops) > 12 else ""), flush=True)
    return {"ok": True, "written": [f"{s}.{k}" for s, k, _ in ops], "skipped": skipped}


# ---------------- 配置兜底通道：任意**已存在**的键都能改（2026-12-28） ----------------
# 为什么要有：config_schema.SCHEMAS 是**手写清单**，新增配置项忘了补进去，
# 就会出现「页面/微信都改不了」的死角（实测线上 15 个键、示例 44 个键在清单外）。
# 与其维护一份永远不会完整的清单，不如给一条兜底通道：
#   * 键**必须已经存在于 config.yaml** ⇒ 拼错路径、造垃圾键都不可能；
#   * 类型按**现值**推断（int/float/bool/str/list），字符串键写进去仍是字符串；
#   * 敏感键（名字含 api_key/token/secret/auth/password）**拒绝**走这条通道
#     （明文会进聊天记录）；这类项请走 schema 通道（config_set）。
_RAW_SECRET_HINTS = ("api_key", "token", "secret", "password", "auth",
                     "auth_code", "mineru_token")

_RAW_MISSING = object()


class ConfigRawIn(BaseModel):
    section: str = ""
    key: str = ""
    value: Any = None


@app.get("/api/config/raw")
def config_raw_get(section: str, key: str = ""):
    """读 config.yaml 里**任意已存在**的键（含 schema 清单外的）。

    清单外的键没有中文名/取值范围，只有**现值** —— 够机器人复述「旧值 → 新值」。
    敏感键只回「已配置/未配置」，不回真值。
    """
    sec = (section or "").strip()
    k = (key or "").strip()
    if not sec or not k:
        raise HTTPException(400, "section 和 key 都要给")
    conf = _load_config_yaml()
    if sec not in conf:
        raise HTTPException(400, "config.yaml 里没有这一段：%s" % sec)
    cur = conf_util.get_nested(conf.get(sec) or {}, k, _RAW_MISSING)
    if cur is _RAW_MISSING:
        raise HTTPException(400, "config.yaml 里没有这个键：%s.%s" % (sec, k))
    if isinstance(cur, dict):
        return {"ok": True, "section": sec, "key": k, "is_section": True,
                "value": "", "note": "这是个段，不能整体改；改它下面的叶子键"}
    low = k.lower()
    secret = any(h in low for h in _RAW_SECRET_HINTS)
    if secret:
        return {"ok": True, "section": sec, "key": k, "secret": True,
                "value": "", "has_value": bool(cur),
                "note": "敏感项：只报有没有配，不回真值"}
    return {"ok": True, "section": sec, "key": k, "value": cur,
            "in_schema": (sec in config_schema.SCHEMAS
                          and k in {f.get("key") for f in
                                    (config_schema.SCHEMAS[sec].get("fields") or [])}),
            "type": type(cur).__name__}


@app.put("/api/config/raw")
def config_raw_put(body: ConfigRawIn):
    """改**任何已经存在于 config.yaml 的配置项**（schema 没声明的也能改）。

    写的是**行级手术**（conf_util.write_many）：只动那一行，注释与兄弟键原样保留。
    类型按现值推断；**不造新键、不造新段** —— 拼错了直接 400，不会把垃圾写进配置。
    """
    sec = (body.section or "").strip()
    k = (body.key or "").strip()
    if not sec or not k:
        raise HTTPException(400, "section 和 key 都要给")
    conf = _load_config_yaml()
    if sec not in conf:
        raise HTTPException(400, "config.yaml 里没有这一段：%s（只能改**已存在**的项）" % sec)
    cur = conf_util.get_nested(conf.get(sec) or {}, k, _RAW_MISSING)
    if cur is _RAW_MISSING:
        raise HTTPException(400,
                            "config.yaml 里没有这个键：%s.%s（只能改**已存在**的项）" % (sec, k))
    if isinstance(cur, dict):
        raise HTTPException(400, "%s.%s 是个段，改它下面的叶子键" % (sec, k))
    low = k.lower()
    if any(h in low for h in _RAW_SECRET_HINTS):
        raise HTTPException(400,
                            "%s.%s 看着像敏感项，不走兜底通道（明文会进聊天记录）；"
                            "请用 config_set 的 schema 通道" % (sec, k))
    val = body.value
    if isinstance(cur, bool):
        if isinstance(val, str):
            val = val.strip().lower() in ("1", "true", "on", "yes")
        else:
            val = bool(val)
    elif isinstance(cur, int):
        try:
            val = int(str(val).strip())
        except (TypeError, ValueError):
            raise HTTPException(400, "%s.%s 现在是整数，新值也必须是整数" % (sec, k))
    elif isinstance(cur, float):
        try:
            val = float(str(val).strip())
        except (TypeError, ValueError):
            raise HTTPException(400, "%s.%s 现在是数字，新值也必须是数字" % (sec, k))
    elif isinstance(cur, list):
        if not isinstance(val, list):
            val = [x.strip() for x in str(val).split(",") if x.strip()]
    else:
        val = "" if val is None else str(val)
    conf_util.write_many(CONFIG_FILE, key_ops=[(sec, k, val)])
    print(f"[config] 兜底通道改了 {sec}.{k}", flush=True)
    return {"ok": True, "written": ["%s.%s" % (sec, k)],
            "old_value": cur, "new_value": val}


# ---------------- 通知（微信走腾讯官方 iLink Bot / 邮件 SMTP，见 notifier.py） ----------------

class NotifyConfIn(BaseModel):
    wx_enabled: bool | None = None
    email_enabled: bool | None = None
    smtp_host: str | None = None
    smtp_port: int | None = Field(default=None, ge=0, le=65535)
    from_addr: str | None = None
    auth_code: str | None = None
    to_addr: str | None = None


class NotifySendIn(BaseModel):
    title: str
    content: str = ""
    channels: list[str] | None = None  # ["wx","email"]，空 = 按启用渠道广播
    event: str | None = None           # 给了就按该事件的渠道矩阵发


class IlinkVerifyIn(BaseModel):
    verify_code: str = ""  # need_verifycode 时手机上显示的数字


class NotifyChatIn(BaseModel):
    text: str = Field(default="", max_length=20000)
    user_id: str = Field(default="", max_length=128)
    push: bool = Field(default=False, description="true=顺便推给该 user_id")
    dry_run: bool = Field(default=False, description="true=只生成不落库不推送")


_bind_state = {"qrcode": None, "created_at": None,
               "status": None, "bound": False, "error": None}

# 最近一次 notifystart（iLink 会话声明）的结果。进程级即可：iLink 侧的会话
# 本来就只活在服务端连接里，重启必然要重新声明一次。
_wx_session_state: dict = {"ok": None, "note": "尚未声明（服务启动时会自动做一次）"}


@app.get("/api/notify/config")
def notify_get_config():
    """通知配置。微信绑定关系（iLink 凭据）在云库，只返回「是否已登录」。

    auth_code 是邮箱授权码，**不回显明文**（只回 has_auth_code）。原实现直接
    把 load_notify_conf() 的结果原样返回，等于把授权码塞进每个 /api/notify/config
    响应里 —— 本地服务没有鉴权，别把它当无害。

    wx.session 报的是最近一次 notifystart 的结果：iLink 侧的「会话」只按
    内存记，**服务重启后会丢**，必须重新声明。所以这个值只在服务刚起来时
    有效，不能当成持久状态展示给用户。
    """
    conf = notifier.load_notify_conf()
    creds = notifier.ilink_creds()
    conf["wx"]["bound"] = bool(creds.get("bot_token"))
    conf["wx"]["session"] = _wx_session_state
    code = conf["email"].pop("auth_code", "") or ""
    conf["email"]["has_auth_code"] = bool(code)
    return conf


@app.post("/api/notify/wx/session")
def notify_wx_session():
    """重建 iLink 会话（notifystart）。不需要用户先发消息。

    服务重启后 iLink 侧不认为本客户端在线，出站会 ret=-2 prepare failed；
    调一次这个接口即可恢复。返回 {ok, ret, errmsg}。
    """
    global _wx_session_state
    _wx_session_state = notifier.ensure_session()
    _wx_session_state["at"] = datetime.now().isoformat(timespec="seconds")
    if not _wx_session_state.get("ok"):
        raise HTTPException(502, _wx_session_state.get("error")
                            or f"notifystart 失败 ret={_wx_session_state.get('ret')}")
    return {"ok": True, "session": _wx_session_state}


@app.put("/api/notify/config")
def notify_update_config(body: NotifyConfIn):
    """改渠道配置（总开关 + SMTP 参数）。事件矩阵走 /api/notify/events 单独改。

    ⚠️ auth_code 传空串一律视为「不修改」：前端的授权码输入框是 type=password，
    页面刷新后是空的（loadNotifyConf 刻意不回显），用户改别的东西顺手点保存时
    必然带上空串 —— 当成新值写下去就把真授权码抹了，之后邮件全部认证失败。
    """
    conf = notifier.load_notify_conf()
    wx, email = conf["wx"], conf["email"]
    if body.wx_enabled is not None:
        wx["enabled"] = body.wx_enabled
    if body.smtp_host is not None:
        email["smtp_host"] = body.smtp_host.strip()
    if body.smtp_port is not None:
        email["smtp_port"] = body.smtp_port
    if body.from_addr is not None:
        email["from_addr"] = body.from_addr.strip()
    if body.auth_code and body.auth_code.strip():
        email["auth_code"] = body.auth_code.strip()
    if body.to_addr is not None:
        email["to_addr"] = body.to_addr.strip()
    if body.email_enabled is not None:
        email["enabled"] = body.email_enabled
    notifier.save_notify_conf(conf)
    return notify_get_config()


@app.post("/api/notify/wx/bind")
def notify_wx_bind_start():
    """发起微信 iLink 扫码登录：生成二维码（base64 PNG 直接给前端 <img>）。

    返回 {qrcode_key, qrcode_png_b64, valid_seconds}；qrcode_key 仅为本次
    登录会话的引用，凭据轮询在服务端，二维码句柄不下发。
    """
    qr = notifier.create_login_qrcode()
    _bind_state.update(qrcode=qr["qrcode"], created_at=time.time(),
                       status="wait", bound=False, error=None)

    def _poll():
        """后台线程连续长轮询（每次调用服务端挂起约 35s），直到终态。"""
        deadline = time.time() + 300
        try:
            while time.time() < deadline:
                res = notifier.poll_login_status(_bind_state["qrcode"])
                _bind_state["status"] = res.get("status")
                if res.get("status") in ("confirmed", "error", "expired"):
                    if res.get("status") == "confirmed":
                        _bind_state["bound"] = True
                    if res.get("error"):
                        _bind_state["error"] = res["error"]
                    return
                time.sleep(1)
            _bind_state["status"] = "expired"
        except Exception as exc:
            _bind_state["error"] = str(exc)
            _bind_state["status"] = "error"

    threading.Thread(target=_poll, daemon=True).start()
    return {"ok": True, "qrcode_png_b64": qr["qrcode_png_b64"],
            "valid_seconds": qr["valid_seconds"]}


@app.get("/api/notify/wx/bind")
def notify_wx_bind_status():
    """前端 5 秒轮询：status=wait/scaned/need_verifycode/confirmed/expired/error。

    need_verifycode 时前端弹出数字输入框，用户填手机上显示的数字后调
    POST /api/notify/wx/bind/verify 提交，之后继续轮询本接口。
    """
    return {k: v for k, v in _bind_state.items() if k != "qrcode"}


@app.post("/api/notify/wx/bind/verify")
def notify_wx_bind_verify(body: IlinkVerifyIn):
    """提交扫码数字验证码（need_verifycode 状态后调用）。

    把后台轮询线程唤醒重试：直接在请求线程里跑一次带 verify_code 的长轮询，
    结果写回 _bind_state，后台线程下一轮自然感知到新状态。
    """
    if not _bind_state.get("qrcode"):
        raise HTTPException(400, "没有进行中的登录，请先生成二维码")
    code = body.verify_code.strip()
    if not code.isdigit():
        raise HTTPException(400, "验证码应为手机上显示的数字")
    try:
        res = notifier.poll_login_status(_bind_state["qrcode"], verify_code=code)
    except Exception as exc:
        res = {"status": "error", "error": str(exc)}
    _bind_state["status"] = res.get("status")
    if res.get("status") == "confirmed":
        _bind_state["bound"] = True
    if res.get("error"):
        _bind_state["error"] = res["error"]
    return res


@app.post("/api/notify/test")
def notify_test(channel: str = "wx"):
    """给指定渠道发一条测试消息（wx / email）。

    失败时**回显底层的真实报错**（如 `sendmessage ret=-2 errmsg=prepare failed`）
    与处置建议。原来只回「发送失败」，把原因全吞了 —— 2026-09-30 排查
    「微信通知失效」时被这个误导，绕去查了 token 有效性、端口、服务状态。
    """
    title = "Stock Advisor 通知测试"
    if channel == "wx":
        res = notifier.send_wx(title, "微信通知配置成功 ✓\n收到此消息说明绑定已生效。")
    elif channel == "email":
        res = notifier.send_email(title, "邮件通知配置成功 ✓\n收到此邮件说明 SMTP 配置正确。")
    else:
        raise HTTPException(400, "channel 仅支持 wx / email")
    if not res.get("ok"):
        detail = res.get("error", "发送失败")
        if res.get("hint"):
            detail += "\n\n" + res["hint"]
        if res.get("results"):
            detail += "\n\n" + json.dumps(
                [{"uid": r.get("uid"), "ok": r.get("ok"), "error": r.get("error")}
                 for r in res["results"]], ensure_ascii=False)
        # F7（2026-10-16）：detail 直接抛给 HTTP 的话，日志里什么都没有 ——
        # 只看日志就能复现失败原因，不必靠前端把响应拷回来。
        print(f"[notify] test {channel} 失败: {detail}", flush=True)
        raise HTTPException(400, detail)
    return res


@app.post("/api/notify/send")
def notify_send(body: NotifySendIn):
    """通用通知入口（供 Claude 定时任务 / 脚本 curl 调用），按启用渠道广播。

    传了 event 就走该事件的渠道矩阵（跟各守护线程同一条路径）；不传则广播给
    所有已启用渠道 —— 手工发的消息不该被事件开关误伤。
    """
    if body.event and body.event not in notify_events.EVENTS:
        raise HTTPException(400, f"未知事件：{body.event}")
    return notifier.notify(body.title, body.content, channels=body.channels,
                           event=body.event)


# ---- 事件 → 渠道开关矩阵（notify_events.py 登记表驱动的可视化配置） ----

@app.get("/api/notify/events")
def notify_events_get():
    """事件矩阵当前状态。给前端 🔔通知 页直接渲染成复选框表格。

    每行多回一个 `effective`（该渠道总开关 + 事件开关的与），页面据此把
    「渠道总开关关掉了」的行标灰 —— 否则用户会以为自己开了却没收到通知。
    """
    conf = notifier.load_notify_conf()
    events = conf.get("events") or {}
    out = []
    for group in notify_events.channels_json():
        rows = []
        for row in group["rows"]:
            key = row["key"]
            cur = events.get(key) or notify_events.event_default(key)
            on = {ch: bool(cur.get(ch)) for ch in notify_events.CHANNELS}
            rows.append({**row, "on": on,
                         "effective": {ch: on[ch] and bool((conf.get(ch) or {}).get("enabled"))
                                       for ch in notify_events.CHANNELS}})
        out.append({**group, "rows": rows})
    return {"channels": [{"key": ch,
                          "label": "📲 微信" if ch == "wx" else "✉️ 邮件",
                          "enabled": bool((conf.get(ch) or {}).get("enabled"))}
                         for ch in notify_events.CHANNELS],
            "groups": out}


class NotifyEventIn(BaseModel):
    on: dict = Field(default_factory=dict, description="{渠道: bool}")


@app.put("/api/notify/events/{event}")
def notify_events_put(event: str, body: NotifyEventIn):
    """改单个事件的渠道开关。只接受已登记的事件（防止前端拼错静默写坏 yaml）。"""
    if event not in notify_events.EVENTS:
        raise HTTPException(404, f"未登记的通知事件：{event}")
    unknown = [c for c in body.on if c not in notify_events.CHANNELS]
    if unknown:
        raise HTTPException(400, f"未知渠道：{', '.join(unknown)}")
    events = notifier.load_notify_conf()["events"]
    cur = events.get(event) or notify_events.event_default(event)
    events[event] = {ch: bool(body.on[ch] if ch in body.on else cur.get(ch))
                     for ch in notify_events.CHANNELS}
    try:
        notifier.save_notify_events(events)
    except RuntimeError as exc:      # config.yaml 坏了，拒绝写入
        raise HTTPException(500, str(exc))
    return notify_events_get()


@app.post("/api/notify/events/bulk")
def notify_events_bulk(body: dict = None):
    """批量改：{"on": {事件: {渠道: bool}}, "all": {渠道: bool|null}}。

    `all` 用于「这一列全开/全关」与「只留微信」：null = 不动。
    一次整段重渲染（notifier.save_notify_events），不做 38 次行级手术 ——
    后者在三层嵌套路径上会把 config.yaml 写坏，详见该函数注释。
    """
    body = body or {}
    on = body.get("on") or {}
    allc = body.get("all") or {}
    unknown_ch = [c for c in allc if c not in notify_events.CHANNELS]
    if unknown_ch:
        raise HTTPException(400, f"未知渠道：{', '.join(unknown_ch)}")
    for ev, chans in on.items():
        if ev not in notify_events.EVENTS:
            raise HTTPException(404, f"未登记的通知事件：{ev}")
        unknown = [c for c in (chans or {}) if c not in notify_events.CHANNELS]
        if unknown:
            raise HTTPException(400, f"{ev} 未知渠道：{', '.join(unknown)}")
    events = notifier.load_notify_conf()["events"]
    for ev in notify_events.EVENTS:
        cur = events.get(ev) or notify_events.event_default(ev)
        for ch in notify_events.CHANNELS:
            if ch in allc and allc[ch] is not None:
                cur[ch] = bool(allc[ch])
            if ch in (on.get(ev) or {}):
                cur[ch] = bool(on[ev][ch])
        events[ev] = {ch: bool(cur.get(ch)) for ch in notify_events.CHANNELS}
    try:
        notifier.save_notify_events(events)
    except RuntimeError as exc:
        raise HTTPException(500, str(exc))
    return {**notify_events_get(), "written": len(notify_events.EVENTS)}


@app.post("/api/notify/events/{event}/test")
def notify_events_test(event: str):
    """按该事件当前的路由发一条测试消息（不发也会告诉你为什么没发）。"""
    if event not in notify_events.EVENTS:
        raise HTTPException(404, f"未登记的通知事件：{event}")
    conf = notifier.load_notify_conf()
    routes = notifier.resolve_channels(event, conf)
    meta = notify_events.EVENTS[event]
    res = notifier.notify(f"Stock Advisor 测试 · {meta['label']}",
                          f"这是「{meta['label']}」的通知测试。\n"
                          f"当前路由：{('、'.join(routes)) or '（无可用渠道）'}",
                          conf=conf, event=event)
    if not res.get("sent"):
        return {"ok": False, "event": event, "routes": routes, **res}
    return {"ok": True, "event": event, "routes": routes, **res}


@app.get("/api/notify/wx/unbind")
def notify_wx_unbind():
    """解绑：清空云库里的 iLink 凭据与用户缓存，需重新扫码。

    **顺带清掉入站游标**：换了微信号/账号后还拿旧游标去问服务端，拿不到新消息，
    表现就是「解绑重绑之后微信发消息服务没反应」。
    """
    removed = notifier.ilink_creds_clear()
    wx_inbound.clear_cursor()
    _bind_state.update(qrcode=None, status=None, bound=False, error=None)
    return {"ok": True, "removed": removed}


# ---------------- 微信入站 / 对话（wx_inbound.py 收，wx_chat.py 回） ----------------

def _wx_deps() -> dict:
    """给 wx_inbound / wx_chat / wx_commands 注入依赖（它们不 import app，避免循环依赖）。

    `app` 指向本模块自身：wx_commands 要复用 _holdings_with_pnl / fetch_quotes /
    daily_reports 这些函数。这些都是**已存在的成熟函数**，重写一份只会让两边
    算出不同的数字 —— 微信里看到的持仓必须和「我的持仓」页完全一致。
    """
    import sys
    return {"get_conn": get_conn, "app": sys.modules[__name__]}


@app.get("/api/notify/wx/inbound")
def notify_wx_inbound_status():
    """入站轮询状态：有没有在跑、最近收到什么、上次回什么。

    `session` = 出站会话健康度（notifier.wx_session_status）：推送一直
    `prepare failed` 时这里能直接看到「断了多久、怎么恢复」，不用翻日志。
    """
    return {"inbound": wx_inbound.get_status(), "chat": wx_chat.get_status(),
            "commands": wx_commands.get_status(),
            "session": notifier.wx_session_status(),
            "supported": sorted(set(wx_commands.ALIASES.values()))}


@app.get("/api/notify/wx/chat")
def notify_wx_chat_history(limit: int = 30):
    """最近对话留档。LLM 对话最容易出的问题是"它到底说了什么"，
    没这个接口就只能去 WeChat 里翻。"""
    return {"items": wx_chat.recent(_wx_deps(), limit)}


@app.post("/api/notify/wx/chat")
def notify_wx_chat_send(body: NotifyChatIn):
    """让 bot 现在就说一句话（不等你在微信里发）。

    用途有二：验证 LLM 通不通（比"在微信里发一句再等 35 秒"快得多），
    以及给自己发长文本（微信输入框不好用）。
    """
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "说点什么吧")
    uid = body.user_id or "manual@local"
    reply = wx_chat.build_reply(_wx_deps(), uid, text)
    if reply is None:
        raise HTTPException(400, "对话已关闭（wx_chat.reply=false），不生成回复")
    if not body.dry_run:
        creds = notifier.ilink_creds()
        if body.push and creds.get("bot_token"):
            try:
                ilink_client.send_message(
                    creds["bot_token"],
                    creds.get("baseurl") or ilink_client.BASE_URL,
                    body.user_id or (creds.get("ilink_user_id") or ""),
                    reply, context_token=notifier._context_token_for(
                        body.user_id or (creds.get("ilink_user_id") or "")))
            except Exception as exc:
                raise HTTPException(502, f"已生成回复但推送失败：{exc}")
    return {"reply": reply}


# ---------------- 网页对话（web_chat；2026-11-08 用户裁决：与微信侧只共用 agent 与数据） ----------------

class ChatUploadIn(BaseModel):
    data_b64: str = Field(description="图片内容的 base64（前端 FileReader 读出）")
    ext: str = Field(description="扩展名 png/jpg/jpeg/gif/webp/bmp")


class ChatSendIn(BaseModel):
    sid: str = Field(min_length=6, max_length=64)
    text: str = ""   # 可为空：只发图片可以让 agent 先看图
    img_name: str = ""


_IMG_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}


def _chat_conf() -> dict:
    """网页对话配置（每请求现读 config.yaml，与 load_config 同口径：不重启生效）。"""
    return web_chat.load_conf()


@app.post("/api/chat/sessions")
def chat_session_new():
    """发一个新会话 id（web:<hex>）。前端马上用它开聊，也可以先不聊（不出现在列表）。"""
    return {"sid": web_chat.new_session_id(), "ok": True}


@app.get("/api/chat/sessions")
def chat_session_list(limit: int = 50):
    """会话侧栏：每组一条（最后一条消息 + 消息数），按最近活动排序。"""
    deps = {"get_conn": get_conn}
    if not _chat_conf().get("enabled", True):
        return {"items": [], "disabled": True}
    return {"items": web_chat.list_sessions(deps, limit=limit)}


@app.get("/api/chat/status")
def chat_status():
    """对话 tab 的健康态：开关、视觉模型列表、agent 是否配置、最近 agent 状态。"""
    conf = _chat_conf()
    st = {}
    try:
        st = wx_chat.get_status()
    except Exception:
        st = {}
    return {"enabled": bool(conf.get("enabled", True)),
            "vision_models": web_chat.vision_list(conf),
            "max_reply_chars": conf.get("max_reply_chars"),
            "agent_status": st}


@app.post("/api/chat/upload")
def chat_upload(body: ChatUploadIn):
    """上传一张图片（base64 走 JSON，不引 multipart 依赖）。返回 url=/api/chat/img/{name}。"""
    conf = _chat_conf()
    if not conf.get("enabled", True):
        raise HTTPException(409, "对话功能已关闭（web_chat.enabled=false）")
    import base64 as _b64
    try:
        data = _b64.b64decode(body.data_b64, validate=False)
    except Exception as exc:
        raise HTTPException(400, f"base64 解析失败：{exc}")
    try:
        name = web_chat.save_upload(bytes(data), body.ext, conf)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return {"name": name, "url": f"/api/chat/img/{name}"}


@app.get("/api/chat/img/{name}")
def chat_img(name: str):
    p = web_chat.upload_path(name)
    if p is None:
        raise HTTPException(404, "图片不存在")
    ext = p.suffix.lower()
    return FileResponse(p, media_type=_IMG_MIME.get(ext, "application/octet-stream"))


def _chat_transfer_prepare(body: "ChatSendIn", text: str,
                           conf: dict, deps: dict) -> dict:
    """「上传转账截图 + 说录入银证转账」→ 只解析成待确认表，**绝不写库**。

    刻意与通用对话分支隔离：不调 agent（nanobot 那侧的工具是只读的）、
    不走单轮 LLM 兜底、不生成「已记账」这类话术。解析结果只是候选行，
    真正落台账在 /api/chat/transfer-commit，且必须用户点过确认。
    """
    p = web_chat.upload_path(body.img_name)
    if p is None:
        raise HTTPException(404, f"图片不存在：{body.img_name}")
    try:
        raw = p.read_bytes()
    except OSError as exc:
        raise HTTPException(502, f"图片读取失败：{exc}")
    existing = broker_cash.list_flows()
    rows, model = web_chat.prepare_transfer_rows(raw, conf, existing=existing)
    clean = sum(1 for r in rows if not r["skip"] and not r["issues"])
    if rows:
        hint = (f"已从截图识别出 {len(rows)} 行，其中 {clean} 行可直接录入"
                f"（视觉模型 {model or '未知'}）。请核对下表再点「确认录入」——"
                f"在此之前没有写入任何数据。")
    else:
        hint = ("这次没能从图片里读出转账明细（视觉模型失败或返回不可解析），"
                "没有写入任何数据。可以重发一张更清晰的截图再试。")
    u_text = text or f"[图片：{body.img_name}]"
    try:
        web_chat.save_message(deps, body.sid, "user", u_text, body.img_name)
        web_chat.save_message(deps, body.sid, "assistant", hint, "", "agent")
    except Exception as exc:
        print(f"[web-chat] 转账确认落库失败: {type(exc).__name__}: {exc}", flush=True)
    return {"mode": "transfer_confirm", "rows": rows, "model": model,
            "img_name": body.img_name, "hint": hint,
            "user_message": {"role": "user", "text": u_text,
                             "img_name": body.img_name, "created_at": None},
            "assistant_message": {"role": "assistant", "text": hint,
                                  "src": "agent", "created_at": None}}


# 后台生成守卫：同一会话同时只跑一个生成线程（nanobot 的 session 历史是它自己的
# 存储，两条并发会把上下文顺序写乱；见 chat_send 内注释）。
_chat_gen_lock = threading.Lock()
_chat_gen_pending: set[str] = set()


def _chat_gen_worker(sid: str, deps: dict, conf: dict, agent_text: str) -> None:
    try:
        web_chat.generate_reply(deps, conf, sid, agent_text)
    finally:
        with _chat_gen_lock:
            _chat_gen_pending.discard(sid)


@app.post("/api/chat/send")
def chat_send(body: ChatSendIn):
    """网页对话主链路（2026-11-21 起异步返回；前端轮询 history 直到回复落库）：

    存 user 行（立刻）→ 有图先让视觉模型看图（尽力看，失败如实说）→
    后台线程把文本交给 nanobot agent（session 隔离 `web:<sid>`，同 agent 同工具）→
    失败回退单轮 LLM → 总失败也落一行（src=error）→ 前端轮询看到 assistant 行即渲染。
    agent 一轮可能 4~9 分钟（工具循环 × 网关延迟），同步返回会让「刷新/切走」丢回复。
    """
    import base64 as _b64mod
    conf = _chat_conf()
    if not conf.get("enabled", True):
        raise HTTPException(409, "对话功能已关闭（web_chat.enabled=false）")
    if not web_chat.check_sid(body.sid):
        raise HTTPException(400, "会话 id 不合法（须为 web:<hex>，请点「新开会话」重新获取）")
    text = (body.text or "").strip()[:2000]
    if not text and not body.img_name:
        raise HTTPException(400, "输入为空——写点什么，或先上传图片")

    # 0) 银证转账截图录入意图：本地结构化解析 → 待确认表，不经过 agent、不写库。
    #    必须「有图 + 命中意图」才走；普通聊天与「帮我看看这张图」行为逐字不变。
    if body.img_name and web_chat.is_transfer_intent(text):
        return _chat_transfer_prepare(body, text, conf, {"get_conn": get_conn})

    deps = {"get_conn": get_conn}
    # agent_text = 拼了图片描述后的完整输入；user_text = 界面上显示的原文。
    agent_text, user_text = text, text
    if body.img_name:
        p = web_chat.upload_path(body.img_name)
        if p is None:
            raise HTTPException(404, f"图片不存在：{body.img_name}")
        try:
            raw = p.read_bytes()
        except OSError as exc:
            raise HTTPException(502, f"图片读取失败：{exc}")
        note, vmodel = web_chat.describe_image(raw, conf)
        if note:
            agent_text = (f"[用户同时上传了一张图片「{body.img_name}」，"
                          f"由视觉模型 {vmodel} 识别如下（可能看错，仅供你参考，不要复述为事实）]:\n"
                          f"{note}\n\n用户的话：{text or '（用户只发了图片，请描述你看到的内容）'}")
            if not text:
                user_text = f"[图片：{body.img_name}]"
        elif text:
            agent_text = (f"[用户上传了一张图片「{body.img_name}」，但自动识别这次没有成功。"
                          f"请基于文字回答，并可向用户口头确认图片内容。]\n\n用户的话：{text}")
        else:
            agent_text = ("用户上传了一张图片，但自动识别这次没有成功。"
                          "你无法看到图片——请如实告诉用户识别失败，"
                          "可请他用文字描述，或稍后再发一次。")
            user_text = f"[图片：{body.img_name}]"

    # 1) 异步生成（2026-11-21 交互改造）：user 行立刻落库 → 后台线程跑
    #    agent → 单轮回退 → 落 assistant 行（web_chat.generate_reply），本请求马上
    #    返回 mode=async；前端轮询 /api/chat/history 直到最后一行是 assistant。
    #    修「同步等待 4~9 分钟 + typing 无限转 + 刷新/切走后回复永远不上屏」：
    #    回复本来就落库，缺的只是前端不再傻等一条请求。user 行现在提前落，就算
    #    进程中途死掉消息也不丢（旧行为是 agent+LLM 全失败时 502、消息不留痕）。
    #    同会话同时只允许一个生成：nanobot 的 session 历史是它自己的存储，
    #    两条并发会把上下文顺序写乱。
    with _chat_gen_lock:
        if body.sid in _chat_gen_pending:
            raise HTTPException(409, "上一条回复还在生成中，等它落库（会话列表可查看），别连发")
        _chat_gen_pending.add(body.sid)
    try:
        web_chat.save_message(deps, body.sid, "user", user_text, body.img_name)
    except Exception as exc:
        with _chat_gen_lock:
            _chat_gen_pending.discard(body.sid)
        raise HTTPException(502, f"对话落库失败：{exc}")
    threading.Thread(target=_chat_gen_worker, args=(body.sid, deps, conf, agent_text),
                     daemon=True, name="web-chat-gen").start()
    hist = web_chat.history(deps, body.sid, limit=1)
    return {"mode": "async", "pending": True,
            "user_message": hist[-1] if hist else None,
            "assistant_message": None}


class TransferCommitIn(BaseModel):
    sid: str = Field(default="", description="会话 id（可选，仅用于留一条页面记录）")
    rows: list[dict] = Field(default_factory=list, description="确认表里勾选的行")


@app.post("/api/chat/transfer-commit")
def chat_transfer_commit(body: TransferCommitIn):
    """把确认表里的行写进银证转账台账（broker_cash 侧车），逐条校验、逐条反馈。

    安全边界：
    - 前端传来的值一律不可信，重新跑 validate_transfer_rows 归一化 + 查重；
    - 只写侧车台账，**不碰 sa_trades**；账户锚点不用改，下游实时读侧车重算；
    - 重复行默认拦下（force=True 才放行，因为同额同日两笔是合法的真实流水）；
    - 单条写失败不影响其它行，失败原因逐行返回给前端。
    """
    if not body.rows:
        raise HTTPException(400, "没有勾选任何行")
    existing = broker_cash.list_flows()
    accepted, rejected = web_chat.validate_transfer_rows(body.rows, existing=existing)
    added, failed, seen = [], [], set()
    for r in accepted:
        key = (r["date"], r["side"], r["amount"], r["currency"])
        if key in seen and not r["force"]:
            failed.append({"row": r, "why": "本批次内重复，已跳过"})
            continue
        try:
            flow = broker_cash.add_flow(r["date"], r["side"], r["amount"],
                                        r["currency"], r["note"], r["account"])
            added.append({"id": flow["id"], "date": flow["date"],
                          "side": flow["side"], "amount": flow["amount"],
                          "currency": flow["currency"]})
            seen.add(key)
        except (ValueError, OSError) as exc:
            failed.append({"row": r, "why": str(exc)})
    skipped = len(rejected) + len(failed)
    if added:
        daily_pnl.invalidate(get_conn)  # 盈亏日历落库失效（截图导入也是出入金写入）
    msg = f"已录入 {len(added)} 笔银证转账" + (f"，{skipped} 笔跳过" if skipped else "")
    if web_chat.check_sid(body.sid):
        try:
            web_chat.save_message({"get_conn": get_conn}, body.sid,
                                  "assistant", msg, "", "agent")
        except Exception as exc:
            print(f"[web-chat] 转账结果落库失败: {type(exc).__name__}: {exc}", flush=True)
    return {"ok": True, "added": added, "failed": failed,
            "rejected": rejected, "message": msg}


@app.get("/api/chat/history")
def chat_history(sid: str, limit: int = 0):
    if not web_chat.check_sid(sid):
        raise HTTPException(400, "会话 id 不合法")
    return {"items": web_chat.history({"get_conn": get_conn}, sid, limit=limit)}


@app.delete("/api/chat/session/{sid}")
def chat_session_delete(sid: str):
    """删一个网页会话（页面记录）。agent 侧 nanobot sessions 是它自己的存储，
    本接口只清页面镜像 —— 真要把 agent 的记忆也清掉需要动 nanobot 目录，
    不在只读红线内，先不做。"""
    if not web_chat.check_sid(sid):
        raise HTTPException(400, "会话 id 不合法")
    n = web_chat.delete_session({"get_conn": get_conn}, sid)
    return {"ok": True, "deleted": n}

def _auto_fetch_loop():
    """按 config.yaml 的 fetch_interval_minutes 周期抓新闻；0 = 关闭。"""
    while True:
        try:
            interval = _read_conf().get("fetch_interval_minutes", 60)
            if interval and not _news_state["fetching"]:
                _news_state["fetching"] = True
                try:
                    _news_state["last_result"] = news_fetcher.fetch_watchlist(_read_conf())
                except Exception as exc:
                    _news_state["last_result"] = {"error": str(exc)}
                finally:
                    _news_state["last_run"] = datetime.now().isoformat(timespec="seconds")
                    _news_state["fetching"] = False
            time.sleep(max(interval or 60, 1) * 60)
        except Exception:
            time.sleep(300)  # 配置读取失败等异常，5 分钟后重试


# ---------------- B站动态（MediaCrawler，见 bili_monitor.py） ----------------

import bili_monitor

@app.get("/api/bili/creators")
def bili_creators_list():
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT uid, name, note, added_at FROM sa_bili_creators ORDER BY added_at")
        return [dict(r) for r in cur.fetchall()]


class BiliCreatorIn(BaseModel):
    uid: str = Field(min_length=1, max_length=255, description="UID 或 space.bilibili.com 链接")
    note: str = Field(default="", max_length=255)


@app.post("/api/bili/creators")
def bili_creators_add(body: BiliCreatorIn):
    raw = (body.uid or "").strip()
    m = re.search(r"space\.bilibili\.com/(\d+)", raw)
    uid = m.group(1) if m else raw
    if not re.fullmatch(r"\d{1,32}", uid):
        raise HTTPException(400, "UID 格式：纯数字（如 946974），或 space.bilibili.com 链接")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_bili_creators (uid, note) VALUES (%s,%s) ON CONFLICT (uid) DO NOTHING",
            (uid, body.note),
        )
        if cur.rowcount == 0:
            raise HTTPException(409, f"UID {uid} 已存在")
    return {"ok": True, "uid": uid}


@app.delete("/api/bili/creators/{uid}")
def bili_creators_remove(uid: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sa_bili_creators WHERE uid = %s", (uid,))
        if cur.rowcount == 0:
            raise HTTPException(404, "UID 不存在")
    return {"ok": True}


@app.get("/api/bili/dynamics")
def bili_dynamics(limit: int = 50, unread_only: bool = False, uid: str = ""):
    sql = ("SELECT dynamic_id, uid, author_name, dtype, title, text, bvid, aid, "
           "pub_ts, stats, is_read, fetched_at FROM sa_bili_dynamics ")
    conds, params = [], []
    if unread_only:
        conds.append("is_read = FALSE")
    if uid:
        conds.append("uid = %s")
        params.append(uid)
    if conds:
        sql += "WHERE " + " AND ".join(conds) + " "
    sql += "ORDER BY pub_ts DESC NULLS LAST LIMIT %s"
    params.append(min(max(limit, 1), 200))
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


@app.get("/api/bili/dynamics/unread-count")
def bili_unread_count():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM sa_bili_dynamics WHERE is_read = FALSE")
        return {"unread": cur.fetchone()[0]}


@app.get("/api/bili/dynamics/{dynamic_id}/comments")
def bili_comments(dynamic_id: str):
    # 视频帖的评论在 MediaCrawler 里按 aid 存（video_id 字段=aid），文字/图文按 dynamic_id
    # 存；两种都要查，否则视频帖永远"暂无评论"。
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT aid FROM sa_bili_dynamics WHERE dynamic_id = %s", (dynamic_id,))
        row = cur.fetchone()
        ids = [dynamic_id] + ([row["aid"]] if row and row["aid"] else [])
        cur.execute(
            "SELECT comment_id, dynamic_id, content, author, pub_ts, like_count "
            "FROM sa_bili_comments WHERE dynamic_id = ANY(%s) ORDER BY like_count DESC LIMIT 100",
            (ids,),
        )
        return [dict(r) for r in cur.fetchall()]


class BiliReadIn(BaseModel):
    ids: list[str] = Field(default_factory=list, description="动态ID列表；空列表配合 all=true 全部已读")
    all: bool = False


@app.post("/api/bili/read")
def bili_mark_read(body: BiliReadIn):
    with get_conn() as conn, conn.cursor() as cur:
        if body.all:
            cur.execute("UPDATE sa_bili_dynamics SET is_read = TRUE WHERE is_read = FALSE")
        elif body.ids:
            cur.execute("UPDATE sa_bili_dynamics SET is_read = TRUE WHERE dynamic_id = ANY(%s)",
                        (body.ids,))
        else:
            raise HTTPException(400, "ids 为空时需 all=true")
        return {"ok": True, "updated": cur.rowcount}


@app.post("/api/bili/fetch")
def bili_fetch():
    """线程触发一次完整抓取（读 UP 主 → MediaCrawler → 入库）。"""
    if _bili_state_flag():
        raise HTTPException(409, "已有抓取任务在运行")

    def _run():
        try:
            result = bili_monitor.fetch_bili()
            bili_monitor._state["last_result"] = result
        except Exception as exc:
            bili_monitor._state["last_result"] = {"error": str(exc)}

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "message": "抓取已开始，请稍后刷新状态"}


@app.post("/api/bili/login")
def bili_login():
    """弹出浏览器扫码登录B站（阻塞请求直到流程结束，前端提示用户扫码）。"""
    if _bili_state_flag():
        raise HTTPException(409, "已有抓取/登录任务在运行")
    try:
        result = bili_monitor.login_bili()
        return {"ok": result.get("ok", False),
                "message": "登录成功" if result.get("ok") else "未检测到登录态，请重试并完成扫码"}
    except Exception as exc:
        raise HTTPException(500, f"登录失败：{exc}")


@app.get("/api/bili/status")
def bili_status():
    return bili_monitor.get_status()


@app.get("/api/bili/digest")
def bili_digest(hours: int = 24):
    if not 1 <= hours <= 168:
        raise HTTPException(400, "hours 取值 1-168")
    return {"hours": hours, "markdown": bili_monitor.digest_markdown(hours)}


def _bili_state_flag() -> bool:
    return bili_monitor.get_status()["fetching"]


def _bili_auto_loop():
    """按 config.yaml bili.interval_minutes 周期抓 B站动态；0 = 关闭。"""
    while True:
        try:
            conf = bili_monitor.load_bili_conf()
            interval = int(conf.get("interval_minutes", 30)) if conf.get("enabled", True) else 0
            if interval and not bili_monitor.get_status()["fetching"]:
                try:
                    result = bili_monitor.fetch_bili()
                    bili_monitor._state["last_result"] = result
                except Exception as exc:
                    bili_monitor._state["last_result"] = {"error": str(exc)}
            time.sleep(max(interval or 60, 1) * 60)
        except Exception:
            time.sleep(300)  # 配置读取失败等异常，5 分钟后重试


# ---------------- 微博博主动态（MediaCrawler，见 wb_monitor.py） ----------------

import wb_monitor

@app.get("/api/wb/creators")
def wb_creators_list():
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT uid, name, note, added_at FROM sa_wb_creators ORDER BY added_at")
        return [dict(r) for r in cur.fetchall()]


class WbCreatorIn(BaseModel):
    uid: str = Field(min_length=1, max_length=255, description="博主 UID 数字或 weibo.com/u/<uid> 链接")
    note: str = Field(default="", max_length=255)


@app.post("/api/wb/creators")
def wb_creators_add(body: WbCreatorIn):
    raw = (body.uid or "").strip()
    m = re.search(r"weibo\.com/u/(\d+)", raw) or re.search(r"weibo\.com/(?:n/)?(\d+)", raw)
    uid = m.group(1) if m else raw
    if not re.fullmatch(r"\d{5,32}", uid):
        raise HTTPException(400, "UID 格式：纯数字（如 5756404150），或 weibo.com/u/xxxx 链接")
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_wb_creators (uid, note) VALUES (%s,%s) ON CONFLICT (uid) DO NOTHING",
            (uid, body.note),
        )
        if cur.rowcount == 0:
            raise HTTPException(409, f"UID {uid} 已存在")
    return {"ok": True, "uid": uid}


@app.delete("/api/wb/creators/{uid}")
def wb_creators_remove(uid: str):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sa_wb_creators WHERE uid = %s", (uid,))
        if cur.rowcount == 0:
            raise HTTPException(404, "UID 不存在")
    return {"ok": True}


@app.get("/api/wb/posts")
def wb_posts(limit: int = 50, unread_only: bool = False, uid: str = ""):
    sql = ("SELECT note_id, uid, author_name, text, pub_ts, stats, is_read, fetched_at "
           "FROM sa_wb_posts ")
    conds, params = [], []
    if unread_only:
        conds.append("is_read = FALSE")
    if uid:
        conds.append("uid = %s")
        params.append(uid)
    if conds:
        sql += "WHERE " + " AND ".join(conds) + " "
    sql += "ORDER BY pub_ts DESC NULLS LAST LIMIT %s"
    params.append(min(max(limit, 1), 200))
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


@app.get("/api/wb/posts/unread-count")
def wb_unread_count():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM sa_wb_posts WHERE is_read = FALSE")
        return {"unread": cur.fetchone()[0]}


@app.get("/api/wb/posts/{note_id}/comments")
def wb_comments(note_id: str):
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT comment_id, note_id, content, author, pub_ts, like_count "
            "FROM sa_wb_comments WHERE note_id = %s ORDER BY like_count DESC LIMIT 100",
            (note_id,),
        )
        return [dict(r) for r in cur.fetchall()]


class WbReadIn(BaseModel):
    ids: list[str] = Field(default_factory=list, description="微博ID列表；空列表配合 all=true 全部已读")
    all: bool = False


@app.post("/api/wb/read")
def wb_mark_read(body: WbReadIn):
    with get_conn() as conn, conn.cursor() as cur:
        if body.all:
            cur.execute("UPDATE sa_wb_posts SET is_read = TRUE WHERE is_read = FALSE")
        elif body.ids:
            cur.execute("UPDATE sa_wb_posts SET is_read = TRUE WHERE note_id = ANY(%s)",
                        (body.ids,))
        else:
            raise HTTPException(400, "ids 为空时需 all=true")
        return {"ok": True, "updated": cur.rowcount}


@app.post("/api/wb/fetch")
def wb_fetch():
    """线程触发一次完整抓取（读博主 → MediaCrawler → 入库）。"""
    if _wb_state_flag():
        raise HTTPException(409, "已有抓取任务在运行")

    def _run():
        try:
            result = wb_monitor.fetch_wb()
            wb_monitor._state["last_result"] = result
        except Exception as exc:
            wb_monitor._state["last_result"] = {"error": str(exc)}

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "message": "抓取已开始，请稍后刷新状态"}


@app.post("/api/wb/login")
def wb_login():
    """弹出浏览器扫码登录微博（阻塞请求直到流程结束，前端提示用户扫码）。"""
    if _wb_state_flag():
        raise HTTPException(409, "已有抓取/登录任务在运行")
    try:
        result = wb_monitor.login_wb()
        return {"ok": result.get("ok", False),
                "message": "登录成功" if result.get("ok") else "未检测到登录态，请重试并完成扫码"}
    except Exception as exc:
        raise HTTPException(500, f"登录失败：{exc}")


@app.get("/api/wb/status")
def wb_status():
    return wb_monitor.get_status()


@app.get("/api/wb/digest")
def wb_digest(hours: int = 24):
    if not 1 <= hours <= 168:
        raise HTTPException(400, "hours 取值 1-168")
    return {"hours": hours, "markdown": wb_monitor.digest_markdown(hours)}


def _wb_state_flag() -> bool:
    return wb_monitor.get_status()["fetching"]


def _wb_auto_loop():
    """按 config.yaml wb.interval_minutes 周期抓微博；0 = 关闭。"""
    while True:
        try:
            conf = wb_monitor.load_wb_conf()
            interval = int(conf.get("interval_minutes", 60)) if conf.get("enabled", True) else 0
            if interval and not wb_monitor.get_status()["fetching"]:
                try:
                    result = wb_monitor.fetch_wb()
                    wb_monitor._state["last_result"] = result
                except Exception as exc:
                    wb_monitor._state["last_result"] = {"error": str(exc)}
            time.sleep(max(interval or 60, 1) * 60)
        except Exception:
            time.sleep(300)  # 配置读取失败等异常，5 分钟后重试


# ---------------- 小红书关键词舆情（xiaohongshu-mcp REST API，见 xhs_watch_mcp.py） ----------------

import xhs_watch_mcp as xhs_watch


@app.get("/api/xhs/notes")
def xhs_notes(limit: int = 50, unread_only: bool = False, keyword: str = ""):
    sql = ("SELECT note_id, ntype, title, note_desc, nickname, pub_ts, stats, "
           "note_url, source_keyword, tag_list, is_read, fetched_at "
           "FROM sa_xhs_notes ")
    conds, params = [], []
    if unread_only:
        conds.append("is_read = FALSE")
    if keyword:
        conds.append("source_keyword = %s")
        params.append(keyword)
    if conds:
        sql += "WHERE " + " AND ".join(conds) + " "
    sql += "ORDER BY pub_ts DESC NULLS LAST LIMIT %s"
    params.append(min(max(limit, 1), 200))
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


@app.get("/api/xhs/notes/unread-count")
def xhs_unread_count():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM sa_xhs_notes WHERE is_read = FALSE")
        return {"unread": cur.fetchone()[0]}


@app.get("/api/xhs/notes/{note_id}/comments")
def xhs_comments(note_id: str):
    with get_conn() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            "SELECT comment_id, note_id, content, author, pub_ts, like_count, "
            "parent_comment_id FROM sa_xhs_comments WHERE note_id = %s "
            "ORDER BY like_count DESC, pub_ts DESC NULLS LAST LIMIT 100",
            (note_id,),
        )
        return [dict(r) for r in cur.fetchall()]


class XhsReadIn(BaseModel):
    ids: list[str] = Field(default_factory=list, description="笔记ID列表；空列表配合 all=true 全部已读")
    all: bool = False


@app.post("/api/xhs/read")
def xhs_mark_read(body: XhsReadIn):
    with get_conn() as conn, conn.cursor() as cur:
        if body.all:
            cur.execute("UPDATE sa_xhs_notes SET is_read = TRUE WHERE is_read = FALSE")
        elif body.ids:
            cur.execute("UPDATE sa_xhs_notes SET is_read = TRUE WHERE note_id = ANY(%s)",
                        (body.ids,))
        else:
            raise HTTPException(400, "ids 为空时需 all=true")
        return {"ok": True, "updated": cur.rowcount}


@app.post("/api/xhs/fetch")
def xhs_fetch():
    """线程触发一次完整抓取（关键词 → mcp 搜索 → 入库 → 推 sa_news）。"""
    if _xhs_state_flag():
        raise HTTPException(409, "已有抓取任务在运行")
    # 风控/登录失效暂停期间，手动抓取也挡住：用户多半没看到提示就点了重试，
    # 而风控时再抓一次等于亲手把限流夯成封号
    paused = xhs_watch.get_pause()
    if paused["active"]:
        raise HTTPException(409, xhs_watch._pause_message(paused))

    def _run():
        try:
            result = xhs_watch.fetch_xhs()
            xhs_watch._state["last_result"] = result
        except Exception as exc:
            xhs_watch._state["last_result"] = {"error": str(exc)}

    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "message": "抓取已开始，请稍后刷新状态"}


@app.post("/api/xhs/qr")
def xhs_qr():
    """获取登录二维码（立即返回 base64，后台轮询登录态）。"""
    result = xhs_watch.request_login_qr()
    if not result.get("ok"):
        raise HTTPException(409 if "已有" in (result.get("error") or "") else 500,
                            result.get("error", "获取二维码失败"))
    if result.get("already_logged_in"):
        return {"ok": True, "already_logged_in": True, "message": "已登录"}
    return {"ok": True, "img": result["img"]}


@app.get("/api/xhs/login-state")
def xhs_login_state():
    return xhs_watch.login_state()


@app.post("/api/xhs/login")
def xhs_login():
    """弹出浏览器扫码登录小红书（阻塞请求直到流程结束，前端提示用户扫码）。

    不再因「已有抓取/登录任务在运行」拒绝：登录是登录态失效时唯一的恢复通道，
    焊死它 = 用户彻底卡死。内部 request_login_qr 会回收残留轮询。
    """
    result = xhs_watch.login_xhs()
    if result.get("already_logged_in"):
        return {"ok": True, "message": "已处于登录状态"}
    if not result.get("ok"):
        raise HTTPException(409, result.get("error", "登录失败，请重试"))
    return {"ok": True, "message": "登录成功"}


@app.get("/api/xhs/status")
def xhs_status():
    return xhs_watch.get_status()


@app.post("/api/xhs/resume")
def xhs_resume():
    """解除暂停（风控冷却够了 / 扫码重新登录后调用）。

    默认会先探一次登录态：不把用户当成年人，不在登录态没恢复时放行。
    force=true 跳过该检查，仅供确认过登录态正常的场景使用。
    """
    paused = xhs_watch.get_pause()
    if not paused["active"]:
        return {"ok": True, "message": "当前未处于暂停状态"}
    result = xhs_watch.resume_fetch(verify_login=True)
    if not result.get("ok"):
        # 登录态还没恢复 —— 409 + 明确原因，前端据此提示"先去扫码"
        raise HTTPException(409, result.get("error", "无法解除暂停"))
    return {"ok": True, "message": "已解除暂停，下一轮定时抓取将照常进行"}


@app.get("/api/xhs/digest")
def xhs_digest(hours: int = 24):
    if not 1 <= hours <= 168:
        raise HTTPException(400, "hours 取值 1-168")
    return {"hours": hours, "markdown": xhs_watch.digest_markdown(hours)}


def _xhs_state_flag() -> bool:
    return xhs_watch.get_status()["fetching"]


def _xhs_auto_loop():
    """按 config.yaml xhs.interval_minutes + 随机抖动周期搜小红书笔记+评论；0 = 关闭。

    ⚠️ 必须加抖动：固定 120 分钟准点抓，在服务端看就是「脚本」特征，
    风控模型对这种规律性请求特别敏感。实际间隔 = interval + U(0, jitter)。
    jitter 默认 25% 间隔（120 分钟 → 多等 0~30 分钟），可由配置调。
    """
    while True:
        try:
            conf = xhs_watch.load_xhs_conf()
            interval = int(conf.get("interval_minutes", 120)) if conf.get("enabled", True) else 0
            paused = xhs_watch.get_pause()
            if paused["active"]:
                # 暂停期间整轮跳过：风控时继续抓会把临时限流夯成封号，
                # 登录失效时也只会拿空结果白跑 12 个词、还拖慢别的采集
                print(f"[xhs_auto] 暂停中（{paused['kind']}），本轮跳过：{paused['reason']}", flush=True)
            elif interval and not xhs_watch.get_status()["fetching"]:
                try:
                    result = xhs_watch.fetch_xhs()
                    xhs_watch._state["last_result"] = result
                except Exception as exc:
                    xhs_watch._state["last_result"] = {"error": str(exc)}
            if interval:
                # 抖动只加正偏移不减：减偏移会让两轮贴太近，反而像高频重试
                jitter_ratio = float(conf.get("interval_jitter_ratio", 0.25))
                jitter_ratio = min(max(jitter_ratio, 0.0), 1.0)
                jitter_sec = random.uniform(0, interval * 60 * jitter_ratio)
                wait_sec = interval * 60 + jitter_sec
                print(f"[xhs_auto] 下一轮 {wait_sec / 60:.0f} 分钟后"
                      f"（间隔 {interval} 分钟 + 抖动 {jitter_sec / 60:.0f} 分钟）", flush=True)
                time.sleep(wait_sec)
            else:
                time.sleep(60)
        except Exception:
            time.sleep(300)  # 配置读取失败等异常，5 分钟后重试


# ---------------- 板块轮动监控（sector.py） ----------------

import sector as sector_mod


@app.get("/api/sector/overview")
def sector_overview(details: bool = True):
    """板块轮动总览。**返回全量板块，不截断**（2026-09-30 起）。

    原来后端截到 200、前端再截到 60，1031 个板块只露出 60 个。而「净流出」
    的板块天然排在后面，于是评分榜看上去一个流出的都没有 —— 是没显示，不是没有。
    页面侧加了搜索/筛选来保证 1000+ 行仍然可用。

    `details` 参数已废弃、保留只为不打断既有调用方（两种取值现在行为一致）。
    """
    return sector_mod.build_overview(with_details=details)


@app.get("/api/sector/board/{bk_code}")
def sector_board(bk_code: str):
    """板块详情：成分股（按涨幅前 30）。"""
    items = sector_mod.fetch_board_constituents(bk_code, limit=30)
    if not items:
        raise HTTPException(404, f"板块 {bk_code} 无成分股数据")
    return {"code": bk_code, "items": items}


@app.post("/api/sector/snapshot")
def sector_snapshot():
    """手动采集一轮板块快照（平时也可用；自动采集在交易日收盘后）。"""
    result = sector_mod.collect_once()
    if result.get("skipped"):
        raise HTTPException(409, result.get("reason", "已有采集在进行"))
    return result


@app.get("/api/sector/status")
def sector_status():
    return {**sector_mod.get_status(),
            "health": sector_mod.collect_health(),
            "auto": "交易日收盘后自动采集（15:10 起，半小时一查）"}


@app.get("/api/sector/digest")
def sector_digest(hours: int = 24):
    """供 Claude 定时报告引用的板块轮动 markdown 摘要。"""
    return {"digest": sector_mod.digest(hours=hours)}


@app.get("/api/sector/stock-boards")
def sector_stock_boards(codes: str):
    """个股所属板块 + 板块当日表现（codes 逗号分隔，如 600519,000665）。

    自选/持仓页展开行时调；也用于看持仓的板块暴露。
    """
    code_list = [c.strip() for c in codes.split(",") if c.strip()][:30]
    if not code_list:
        raise HTTPException(400, "codes 参数为空")
    return sector_mod.stock_board_exposure(code_list)


@app.post("/api/sector/alerts/check")
def sector_alerts_check():
    """手动跑一次轮动预警（自动版在每日盘后快照后跑）。返回本次触发的提醒。"""
    alerts = sector_mod.check_rotation_alerts()
    return {"alerts": alerts, "count": len(alerts)}


@app.get("/api/sector/intraday")
def sector_intraday():
    """盘中实时板块视图（内存缓存，交易时段后台线程定时采样）。

    交易时段前端 60s 轮询；非交易时段返回的仍是最后一次盘中采样（updated_at 可判新旧）。
    """
    return sector_mod.get_intraday()


@app.post("/api/sector/intraday/collect")
def sector_intraday_collect():
    """手动采样一轮盘中数据（平时用不到，主要给测试/补采）。"""
    result = sector_mod._intraday_collect()
    return {"ok": True, **result}


# ---------------- 报告 ----------------

@app.get("/api/reports")
def list_reports():
    """返回各日期目录下的报告文件清单（新日期在前）。"""
    reports = []
    for day_dir in sorted(REPORTS_DIR.iterdir(), reverse=True):
        if day_dir.is_dir():
            files = sorted(p.name for p in day_dir.glob("*.md"))
            if files:
                reports.append({"date": day_dir.name, "files": files})
    return reports


@app.get("/api/reports/{date}/{name}")
def get_report(date: str, name: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or "/" in name or "\\" in name:
        raise HTTPException(400, "非法路径")
    path = REPORTS_DIR / date / name
    if not path.exists():
        raise HTTPException(404, "报告不存在")
    return {"date": date, "name": name, "content": path.read_text(encoding="utf-8")}


# ---------------- 每日报告（盘前简报 / 盘后复盘，daily_reports.py） ----------------
# 原为 Claude Code 会话级 cron（会话关掉即失效），现由本进程守护线程按时生成。

import daily_reports


def _report_calendar_lines() -> list[str]:
    """今明两日财经日历（规则事件 + 手动事件），给报告上下文。"""
    today = datetime.now().date()
    try:
        with get_conn() as conn:
            events = econ_calendar.upcoming_events(conn, months=1)
    except Exception:
        return []
    out = []
    for e in events:
        if e["date"] not in (today.isoformat(),
                             (today + timedelta(days=1)).isoformat()):
            continue
        mark = "⚡" if e.get("level") == "high" else "•"
        out.append(f"- {mark} {e['date']} {e.get('time') or ''} {e['title']}".rstrip())
    return out


def _report_paper_decisions() -> list[str]:
    """当日模拟交易决策（给盘后复盘）。"""
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT name, code, side, shares, price, confidence, reasoning "
                        "FROM sa_paper_trades WHERE trade_date::date = %s::date ORDER BY id",
                        (datetime.now().date(),))
            rows = cur.fetchall()
    except Exception:
        return []
    label = {"buy": "买入", "sell": "卖出", "hold": "观望"}
    out = []
    for name, code, side, shares, price, conf, reason in rows:
        if side == "hold":
            out.append(f"- 观望 {name}（{code}）：置信度 {conf or 0}，{(reason or '')[:80]}")
        else:
            out.append(f"- {label.get(side, side)} {name}（{code}）{shares} 股 @ {price}，"
                       f"置信度 {conf or 0}，{(reason or '')[:80]}")
    return out


def _report_deps() -> dict:
    """给 daily_reports 注入依赖（该模块不 import app）。"""
    return {
        "get_conn": get_conn,
        "quote_fn": fetch_quotes,
        "volume_fn": watchlist_volume_status,
        "board_fn": sector_mod.stock_board_exposure,
        "holdings_fn": lambda: _holdings_with_pnl(_derive_holdings()),
        "events_fn": _advice_event_lines,
        "sector_fn": _advice_sector_lines,
        "calendar_fn": _report_calendar_lines,
        "news_fn": _curated_news_fn,  # 与实盘评审同一份消息面大脑（news_context）
        "market_note_fn": _plan_market_note,
        # 盘前 8:00–9:30 注入日韩早盘领先参考（带报价时间/休市标记）
        "global_early_fn": _global_early_brief,
        "paper_fn": lambda: paper_trading.account_overview(_paper_deps()),
        "paper_decisions_fn": _report_paper_decisions,
        "crypto_fn": lambda: crypto_watch.crypto_lines(_crypto_deps()),
        "crypto_link_fn": lambda: crypto_watch.link_lines(_crypto_deps()),
        "strategy_gate_fn": lambda: SG.report_lines(get_conn, days=14, limit=6),
        # 因子桥：验证过的算子 → 自选股风格暴露。注入失败只是少一段，不影响报告。
        "factor_brief_fn": lambda codes: factor_zoo.brief_lines(
            factor_zoo.snapshot_all({"get_conn": get_conn}), codes),
        # 分析技法注入：单独建连接（不能复用其它 deps 的游标，那会串事务）
        "anal_tech_fn": lambda: _anal_tech_block_with_conn(),
        "mp_fn": lambda: wechat_mp.digest_lines(_mp_deps(), hours=36),
        "x_fn": lambda: x_monitor.digest_lines(_x_deps(), hours=24),
        "notify_fn": notifier.notify,
    }


_reports_state = {"premarket": False, "postmarket": False,
                  "last_premarket": None, "last_postmarket": None}


def _run_report(kind: str) -> None:
    """后台线程体：跑一次报告生成，异常记进 state 不外抛。"""
    _reports_state[kind] = True
    try:
        result = daily_reports.GENERATORS[kind](_report_deps())
        _reports_state[f"last_{kind}"] = result
        print(f"[reports] {kind} done: {result.get('path')}", flush=True)
    except Exception as exc:
        traceback.print_exc()
        _reports_state[f"last_{kind}"] = {"error": str(exc)}
    finally:
        _reports_state[kind] = False


@app.post("/api/reports/{kind}")
def report_generate(kind: str):
    """手动触发盘前简报/盘后复盘（后台线程执行，立即返回，约 1-3 分钟）。"""
    if kind not in daily_reports.GENERATORS:
        raise HTTPException(400, "kind 只能是 premarket 或 postmarket")
    if _reports_state[kind]:
        return {"ok": True, "status": "已在生成中，请稍后"}
    threading.Thread(target=_run_report, args=(kind,), daemon=True).start()
    return {"ok": True, "status": "已开始生成"}


@app.get("/api/reports/status")
def report_status():
    return _reports_state


def _daily_reports_loop():
    """日报守护线程：交易日按 schedule 段的两个时间点各跑一次（last_day 幂等守卫，
    仿 _paper_loop）。轮询 60s，改配置即生效，无需重启。

    迟到窗口 2 小时：服务在下午/晚上才启动时不再补一份过期的盘前简报（否则
    22:00 重启会推一份「今早简报」，内容全是昨天的收盘数据）。手动生成不受此限。
    """
    last_day = {"premarket": None, "postmarket": None}
    while True:
        try:
            now = datetime.now()
            if holiday_calendar.is_trading(now.date()):
                for kind, group, key in (("premarket", "premarket_report", "time"),
                                         ("postmarket", "postmarket_report", "time")):
                    group_conf = _conf_section("schedule").get(group) or {}
                    sh, sm = _sched_time(group, key)
                    due = now.hour * 60 + now.minute
                    if (group_conf.get("enabled", True)
                            and sh * 60 + sm <= due <= sh * 60 + sm + 120
                            and last_day[kind] != now.date()
                            and not _reports_state[kind]):
                        last_day[kind] = now.date()
                        _run_report(kind)   # 同步跑：本分钟只此一件，不占线程池
            time.sleep(60)
        except Exception as exc:
            print(f"[reports] loop error: {exc}", flush=True)
            time.sleep(300)


# ---------------- 币圈 24h 趋势参考（crypto_watch.py，gate.io 股票永续） ----------------

# ---------------- 国际期货盯盘（futures_watch.py，akshare 国际商品）----------------

class FuturesWatchIn(BaseModel):
    symbol: str = Field(min_length=2, max_length=16, description="品种代码，如 XAU / CL")
    name: str = Field(default="", max_length=64)


def _futures_deps() -> dict:
    return {"get_conn": get_conn, "notify_fn": notifier.notify}


@app.get("/api/futures/quotes")
def futures_quotes():
    deps = _futures_deps()
    try:
        items = futures_watch.quotes_summary(deps)
    except Exception:
        futures_watch._ensure_tables(deps)
        items = futures_watch.quotes_summary(deps)
    if not items or any(
        (not i.get("ts")) or (datetime.now(timezone.utc) - datetime.fromisoformat(i["ts"])).total_seconds() >= 300
        for i in items
    ):
        try:
            futures_watch.run_once(deps)
            items = futures_watch.quotes_summary(deps)
        except Exception as exc:
            print(f"[futures] refresh failed: {exc}", flush=True)
    return {"source": "akshare国际期货", "updated_at": datetime.now().isoformat(timespec="seconds"), "items": items}


@app.post("/api/futures/refresh")
def futures_refresh():
    return {"ok": True, **futures_watch.run_once(_futures_deps())}


def _futures_loop():
    """期货定时抓取：futures.enabled=false 或 interval_minutes<=0 时轮内跳过。

    24h 连续交易，不限 A 股时段；改配置下一轮生效（每轮现读 config.yaml）。
    """
    while True:
        try:
            conf = futures_watch.load_futures_conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled", True) and interval > 0:
                result = futures_watch.run_once(_futures_deps())
                print(f"[futures] {result.get('total', 0)} 个品种已更新"
                      f"（{','.join(result.get('symbols') or [])}）", flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[futures] loop error: {exc}", flush=True)
            time.sleep(300)


# ---------------- 汇率盯盘（fx_watch.py，新浪 hq.sinajs.cn）----------------

def _fx_deps() -> dict:
    return {"get_conn": get_conn, "notify_fn": notifier.notify}


@app.get("/api/fx/quotes")
def fx_quotes():
    deps = _fx_deps()
    try:
        items = fx_watch.quotes_summary(deps)
    except Exception:
        fx_watch._ensure_tables(deps)
        items = fx_watch.quotes_summary(deps)
    if not items or any(
        (not i.get("ts"))
        or (datetime.now(timezone.utc) - datetime.fromisoformat(i["ts"])).total_seconds() >= 300
        for i in items
    ):
        try:
            fx_watch.run_once(deps)
            items = fx_watch.quotes_summary(deps)
        except Exception as exc:
            print(f"[fx] refresh failed: {exc}", flush=True)
    return {"source": "新浪外汇", "updated_at": datetime.now().isoformat(timespec="seconds"),
            "items": items}


@app.post("/api/fx/refresh")
def fx_refresh():
    return {"ok": True, **fx_watch.run_once(_fx_deps())}


def _fx_loop():
    """汇率定时抓取：fx.enabled=false 或 interval_minutes<=0 时轮内跳过。"""
    while True:
        try:
            conf = fx_watch.load_fx_conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled", True) and interval > 0:
                result = fx_watch.run_once(_fx_deps())
                print(f"[fx] {result.get('total', 0)} 组汇率已更新"
                      f"（{','.join(result.get('pairs') or [])}）", flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[fx] loop error: {exc}", flush=True)
            time.sleep(300)


# ---------------- 市场温度计（market_temperature.py，PE 十年分位数）----------------

_mt_refresh_state = {"running": False, "result": None, "progress": "",
                     "started_at": ""}


@app.get("/api/market-temperature")
def market_temperature_view():
    d = market_temperature.read()
    return {"ok": bool(d) and "error" not in d,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "conf": market_temperature.conf(),
            "data": d}


@app.post("/api/market-temperature/refresh")
def market_temperature_refresh():
    """后台采样刷新。**不能同步跑**：约 60+ 次网络请求、1~3 分钟，会占死请求线程。"""
    if _mt_refresh_state["running"]:
        return {"ok": False, "running": True, "message": "已有一次在刷新"}
    _mt_refresh_state.update(running=True, result=None, progress="",
                             started_at=datetime.now().isoformat(timespec="seconds"))

    def _progress(msg: str) -> None:
        _mt_refresh_state["progress"] = msg

    def _run() -> None:
        try:
            res = market_temperature.refresh(progress=_progress)
            market_temperature.invalidate_cache()
            d = market_temperature.read(fresh=True) or {}
            _mt_refresh_state["result"] = {"refresh": res,
                                           "as_of": d.get("as_of"),
                                           "error": d.get("error")}
        except Exception as exc:  # noqa: BLE001
            _mt_refresh_state["result"] = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            _mt_refresh_state["running"] = False
            _mt_refresh_state["progress"] = ""

    threading.Thread(target=_run, name="mt_refresh", daemon=True).start()
    return {"ok": True, "started": True}


@app.get("/api/market-temperature/refresh")
def market_temperature_refresh_status():
    return {"ok": True, **_mt_refresh_state}


def _market_temp_loop():
    """市场温度采样：enabled=false 或 interval_minutes<=0 时轮内跳过。"""
    while True:
        try:
            conf = market_temperature.conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled", True) and interval > 0:
                if not _mt_refresh_state["running"]:
                    res = market_temperature.refresh()
                    market_temperature.invalidate_cache()
                    print(f"[market_temp] 采样刷新 as_of={res.get('as_of')}"
                          f" 新增申万 {res.get('sw_new', 0)} 份"
                          f"{'（' + res['note'] + '）' if res.get('note') else ''}",
                          flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(600)
        except Exception as exc:
            print(f"[market_temp] loop error: {exc}", flush=True)
            time.sleep(600)


class CryptoWatchIn(BaseModel):
    contract: str = Field(min_length=3, max_length=32, description="合约名，如 TSLA_USDT")
    name: str = Field(default="", max_length=64)


class CryptoRefreshIn(BaseModel):
    links: bool = Field(default=False, description="是否顺便重算一遍「币↔股」关联统计")


def _crypto_deps() -> dict:
    return {"get_conn": get_conn, "notify_fn": notifier.notify}


def _notifier_notify_safe(title: str, content: str, event: str = "") -> None:
    """包一层 notifier.notify，**不让推送失败把调用方的循环带崩**。

    背景：holiday/macro/ipo 的巡检都在守护线程里调 notify，一个 SMTP 超时
    或微信 token 过期不该让整个日历/收益率线程退出（原 calendar loop 里的
    notify 失败也是 try 过的，这里保持同一口径）。
    """
    try:
        notifier.notify(title, content, event=event or None)
    except TypeError:
        # notifier.notify 的 event 是关键字参数的老签名，退回不带 event
        try:
            notifier.notify(title, content)
        except Exception as exc:
            print(f"[notify] {title} 推送失败: {exc}", flush=True)
    except Exception as exc:
        print(f"[notify] {title} 推送失败: {exc}", flush=True)


@app.get("/api/crypto/quotes")
def crypto_quotes():
    """白名单合约的最新 24h 行情（页面卡片；超 5 分钟未刷新则现场取一次）。"""
    deps = _crypto_deps()
    try:
        items = crypto_watch.list_watch(deps)
    except Exception:
        crypto_watch._ensure_tables(deps)
        items = crypto_watch.list_watch(deps)
    fresh = items and all(
        i.get("ts") and
        (datetime.now(timezone.utc) - datetime.fromisoformat(i["ts"])).total_seconds() < 300
        for i in items)
    if not fresh:
        try:
            crypto_watch.run_once(deps)
            items = crypto_watch.list_watch(deps)
        except Exception as exc:
            print(f"[crypto] refresh failed: {exc}", flush=True)
    return {"source": "gate.io 股票永续（欧易 OKX 本机不可达）",
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "items": items}


@app.post("/api/crypto/watch")
def crypto_watch_add(body: CryptoWatchIn):
    """添加白名单合约（XXX_USDT）。"""
    try:
        return crypto_watch.add_watch(_crypto_deps(), body.contract, body.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/crypto/watch/{contract}")
def crypto_watch_del(contract: str):
    """移出白名单（历史行情保留）。"""
    try:
        return crypto_watch.remove_watch(_crypto_deps(), contract)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/crypto/refresh")
def crypto_refresh(body: CryptoRefreshIn | None = None):
    """立即跑一轮（取价→入库→异动判断），页面「立即刷新」用。

    body={"links": true} 时额外重算一遍关联统计——set_link 明确不挂在写请求上
    （要发 2N 个 HTTP，最长 30s），由前端拿到 200 后自己带这个参数补算。
    """
    out: dict = {"ok": True, **crypto_watch.run_once(_crypto_deps())}
    if body is not None and body.links:
        out["links"] = crypto_watch.refresh_links(_crypto_deps())
    return out


# ---------------- 币圈 ↔ 股票 关联统计（crypto_watch.link_*，gate.io 永续 vs 日收盘） ----------------
# 回答「这只币和它锚定的那只股票到底是什么关系」：日涨跌相关系数、beta、两侧波动率、
# 比价偏离。数据层在 crypto_watch.py（link_metrics/align_series 纯函数 + 自建历史表
# sa_crypto_link_stats），这里只做 API 与页面数据组装。

@app.post("/api/crypto/links/refresh")
def crypto_links_refresh(contracts: str = ""):
    """重算关联统计（默认全部配了股票的合约）。串行，2N 个 HTTP 请求。

    ⚠️ 这条路由**必须**注册在下面 `/api/crypto/links/{contract}` 之前：FastAPI 按
    注册顺序匹配，否则 "refresh" 会被 {contract} 吃掉、当成合约名，然后因为缺 body
    报 422（2026-09-26 实测踩过）。
    """
    want = [c.strip().upper() for c in contracts.split(",") if c.strip()]
    try:
        return {"ok": True, **crypto_watch.refresh_links(_crypto_deps(), want or None)}
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(502, f"关联统计重算失败：{exc}")


class CryptoLinkIn(BaseModel):
    stock_code: str = Field(default="", max_length=16,
                            description="A股6位/港股4-5位/美股字母；空串=解除关联")


def _us_quote(ticker: str) -> dict:
    """美股实时快照（经 101 `/quote`）。关联标的可能是美股，而 fetch_quotes
    只认 A股/港股（6位/4-5位数字），所以这里单独取一份，只给页面显示用。"""
    t = (ticker or "").strip().upper()
    if not re.fullmatch(r"[A-Z][A-Z.\-]{0,5}", t):
        return {}
    sym = "us" + t.replace(".", "-")
    try:
        payload = _svc_get("/quote", {"symbols": sym}, timeout=20)
        q = (payload.get("quotes") or {}).get(sym) or {}
    except Exception as exc:
        print(f"[us] {t} 行情失败: {exc}", flush=True)
        return {}
    price = _to_float(q.get("price"))
    if q.get("error") or price is None:
        return {}
    # market_cap（腾讯 f45）：A股/港股实测为「亿」原币；美股 2026-11-23 真机核对
    # usANT 与报道市值同量级（万亿 USD 级 → 亿 USD 口径），watch_anchor 按亿 USD 折算。
    return {"code": t, "name": q.get("name") or t, "market": "us",
            "currency": "USD", "price": price,
            "change_pct": _to_float(q.get("change_pct")),
            "market_cap": _to_float(q.get("market_cap"))}


def _linked_stock_quote(code: str) -> dict:
    """关联股票的实时快照。A股/港股复用 fetch_quotes，美股走 _us_quote。"""
    if not code:
        return {}
    if re.fullmatch(r"\d{4,6}", code):
        q = fetch_quotes([code]).get(code) or {}
        return {k: q.get(k) for k in ("code", "name", "market", "currency",
                                      "price", "change_pct") if q.get(k) is not None}
    return _us_quote(code)


def _links_view(deps) -> dict:
    """白名单 + 关联统计 + 关联股票实时行情，合成页面表格要的一行行数据。"""
    watch = {w["contract"]: w for w in crypto_watch.list_watch(deps)}
    try:
        stats = {r["contract"]: r for r in crypto_watch.recent_links(deps)}
    except Exception as exc:
        print(f"[crypto] links read failed: {exc}", flush=True)
        stats = {}
    out = []
    for contract, w in watch.items():
        st = stats.get(contract)
        code = w.get("stock_code") or ""
        # 关联统计里的 stock_code 可能是刚改的（还没重算），以白名单为准
        if st and code and st.get("stock_code") != code:
            st = None
        if st and not code:
            st = None
        out.append({
            "contract": contract,
            "stock_code": code,
            "label": {"a": "A股", "hk": "港股", "us": "美股"}.get(
                (st or {}).get("market", ""), ""),
            "quote": _linked_stock_quote(code) if code else {},
            "stats": st,
        })
    return {"items": out, "updated_at": datetime.now().isoformat(timespec="seconds")}


@app.get("/api/crypto/links")
def crypto_links():
    """每个白名单合约的关联配置 + 最新关联统计（不触发重算，重算走 POST）。"""
    return _links_view(_crypto_deps())


@app.get("/api/crypto/links/{contract}")
def crypto_link_detail(contract: str):
    """单个合约的已对齐日K 序列（页面画「合约 vs 股票」双线图）。"""
    return crypto_watch.link_series(_crypto_deps(), contract)


@app.post("/api/crypto/links/{contract}")
def crypto_link_set(contract: str, body: CryptoLinkIn):
    """设置/解除关联股票。空 stock_code = 解除。认不出的代码 400。

    注：本路由要排在 `/api/crypto/links/refresh` 之后，否则 refresh 会被当合约名。
    """
    try:
        row = crypto_watch.set_link(_crypto_deps(), contract, body.stock_code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # 解除关联时把历史统计删掉，否则页面还会显示一条陈旧的 corr
    if not row.get("stock_code"):
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM sa_crypto_link_stats WHERE contract = %s",
                        (row["contract"],))
    return row


def _crypto_link_loop():
    """关联统计守护线程：与抓价周期解耦，按 crypto.link_refresh_hours（默认 6 小时）
    到点重算一轮 + 比价偏离告警。轮询 5 分钟，改配置即生效。"""
    while True:
        try:
            conf = crypto_watch.load_crypto_conf()
            if conf.get("link_enabled", True) and int(conf.get("link_refresh_hours") or 0) > 0:
                deps = _crypto_deps()
                if crypto_watch.links_due(deps):
                    result = crypto_watch.refresh_links(deps)
                    if result.get("computed"):
                        print(f"[crypto] link recomputed {result['ok']}/{result['computed']}"
                              f" contracts", flush=True)
                    try:
                        crypto_watch._check_link_alerts(
                            deps, crypto_watch.recent_links(deps), conf)
                    except Exception as exc:
                        print(f"[crypto] link alert failed: {exc}", flush=True)
        except Exception as exc:
            print(f"[crypto] link loop error: {exc}", flush=True)
        time.sleep(300)


def _crypto_loop():
    """币圈监控守护线程：按 crypto.interval_minutes（默认 15，0=关闭）取价入库 +
    24h 异动推送（阈值与冷却在 crypto 段，网页可改）。24h 连续交易，不限 A 股时段。"""
    while True:
        try:
            conf = crypto_watch.load_crypto_conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled", True) and interval > 0:
                result = crypto_watch.run_once(_crypto_deps())
                if result.get("contracts"):
                    print(f"[crypto] {result['contracts']} contracts updated"
                          + (f", {result['pushed']} alerts" if result.get("pushed") else ""),
                          flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[crypto] loop error: {exc}", flush=True)
            time.sleep(300)


# ---------------- 微信公众号文章（wechat_mp.py：拉 RSS 源，见该文件头选型说明） ----------------

def _mp_deps() -> dict:
    return {"get_conn": get_conn, "notify_fn": notifier.notify}


class MpSourceIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    kind: str = Field(default="rss", description="werss=WeRSS 服务；rss=完整订阅地址")
    url: str = Field(default="", description="留空则用 config.yaml 的 mp.base_url")
    feed_id: str = Field(default="all", max_length=64)
    note: str = Field(default="", max_length=500)
    use_fresh: bool | None = Field(
        default=None, description="null=跟随全局 mp.use_fresh；true/false=本源覆盖")
    auth: str | None = Field(default=None, max_length=500,
                             description="本源专用 Authorization 头；留空=用全局 mp.auth")


class MpSourcePatchIn(BaseModel):
    name: str | None = None
    kind: str | None = None
    url: str | None = None
    feed_id: str | None = None
    enabled: bool | None = None
    note: str | None = None
    use_fresh: bool | None = None
    auth: str | None = None


class MpReadIn(BaseModel):
    ids: list[int] | None = None
    all: bool = False


@app.get("/api/mp/sources")
def mp_sources():
    return {"items": wechat_mp.list_sources(_mp_deps())}


@app.post("/api/mp/sources")
def mp_source_add(body: MpSourceIn):
    try:
        return wechat_mp.add_source(_mp_deps(), body.name, body.url, body.kind,
                                    body.feed_id, body.note, body.use_fresh, body.auth)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.patch("/api/mp/sources/{sid}")
def mp_source_patch(sid: int, body: MpSourcePatchIn):
    # 2026-09-29 修：原来用 model_dump() 再 `if v is not None` 过滤，
    # 于是「显式传 null」与「没传这个字段」变得无法区分 —— 而对
    # use_fresh / auth 来说 null 恰恰是有意义的值（= 交回全局 config.yaml）。
    # 实际后果：想把某个源改回「跟随全局」时收到 400「没有要改的字段」，
    # 只能绕过接口直接改数据库。
    # model_dump(exclude_unset=True) 只返回请求里**真正出现过**的键，
    # null 也会原样保留，交给 update_source 去写 NULL。
    try:
        return wechat_mp.update_source(_mp_deps(), sid,
                                      **body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/mp/sources/{sid}")
def mp_source_del(sid: int):
    try:
        return wechat_mp.remove_source(_mp_deps(), sid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/mp/articles")
def mp_articles(source_id: int = 0, unread_only: bool = False, limit: int = 50,
                q: str = ""):
    # q=关键词检索（标题/摘要/正文/作者/公众号名，见 wechat_mp.list_articles）。
    # 搜索时把 limit 上限放宽到 200：默认 60 对浏览够用，但检索目标是「找到那篇」，
    # 命中分散时截太短会让人以为没搜到。
    return {"items": wechat_mp.list_articles(_mp_deps(), source_id or None,
                                              unread_only,
                                              200 if (q or "").strip() else limit,
                                              q),
            "unread": wechat_mp.unread_count(_mp_deps())}


@app.get("/api/mp/articles/{aid}/body")
def mp_article_body(aid: int, embed_images: bool = True):
    """单篇正文（HTML 里的图片已转 base64 内嵌）。

    不放进列表接口的原因：60 篇的 content_text 才 38 KB，而 content_html
    要 784 KB、再把图片内嵌约 18.7 MB。按需取单篇（平均 2 张图 ≈ 324 KB）刚好。
    """
    try:
        return wechat_mp.get_article_body(_mp_deps(), aid, embed_images)
    except ValueError as exc:
        raise HTTPException(404, str(exc))


@app.post("/api/mp/read")
def mp_read(body: MpReadIn):
    return {"updated": wechat_mp.mark_read(_mp_deps(), body.ids, body.all)}


@app.post("/api/mp/fetch")
def mp_fetch():
    """手动拉一轮。同步跑（每源 1 个请求，25s 超时），页面按钮转圈等结果。"""
    result = wechat_mp.run_once(_mp_deps())
    if result.get("error"):
        raise HTTPException(502, result["error"])
    return result


@app.get("/api/mp/status")
def mp_status():
    return wechat_mp.get_status(_mp_deps())


@app.get("/api/mp/digest")
def mp_digest(hours: int = 36):
    lines = wechat_mp.digest_lines(_mp_deps(), hours)
    return {"hours": hours, "lines": lines, "markdown": "\n".join(lines)}


class MpExportIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


def _mp_export_headers(r: dict) -> dict:
    filename = r.get("filename") or "export"
    fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("_") or "export"
    headers = {
        # ASCII 兜底给老浏览器；filename*= 才是中文真名（RFC 5987）
        "Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                               % (fallback, quote(filename, safe="")),
        "X-MP-Exported": str(r.get("exported") or 0),
        "X-MP-Skipped": str(r.get("skipped") or 0),
        "Cache-Control": "no-store",
    }
    skipped = r.get("skipped_items") or []
    if skipped:
        info = "；".join("%s：%s" % (s.get("title") or s.get("id"),
                                    s.get("reason") or "正文为空")
                         for s in skipped)
        # HTTP 头只能是 latin-1，中文必须百分号编码，前端 decodeURIComponent 还原
        headers["X-MP-Skipped-Info"] = quote(info[:1500], safe="")
    return headers


@app.post("/api/mp/export/md")
def mp_export_md(body: MpExportIn):
    """批量导出 Markdown（多篇打 zip）。正文为空的会先回原文重抓，仍失败则跳过。"""
    try:
        r = wechat_mp.export_markdown(_mp_deps(), body.ids)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(422 if "正文均为空" in msg else 400, msg)
    return Response(content=r["data"], media_type=r["media_type"],
                    headers=_mp_export_headers(r))


def _parse_mp_export_ids(raw: str) -> list[int]:
    out: list[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError:
            raise HTTPException(400, "ids 里含非数字：%s" % part[:20])
        if v not in out:
            out.append(v)
    if not out:
        raise HTTPException(400, "请先选择要导出的文章（ids 为空）")
    if len(out) > wechat_mp.EXPORT_MAX_IDS:
        raise HTTPException(400, "一次最多导出 %d 篇" % wechat_mp.EXPORT_MAX_IDS)
    return out


@app.get("/api/mp/export/print")
def mp_export_print(ids: str = ""):
    """可打印的 A4 HTML，浏览器「打印 → 另存为 PDF」。

    不自建 PDF 引擎：weasyprint/reportlab 等依赖都不在 requirements 里，
    而浏览器的中文字体与图片渲染质量最好（AGENTS.md §0：加依赖要先问）。
    """
    try:
        r = wechat_mp.export_print_html(_mp_deps(), _parse_mp_export_ids(ids))
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(422 if "正文均为空" in msg else 400, msg)
    return HTMLResponse(content=r["html"], headers={
        "Cache-Control": "no-store",
        "X-MP-Exported": str(r.get("exported") or 0),
        "X-MP-Skipped": str(r.get("skipped") or 0),
    })


def _mp_loop():
    """公众号守护线程：按 mp.interval_minutes（默认 30，0=关闭）拉一轮 + 新文推微信。"""
    while True:
        try:
            conf = wechat_mp.load_mp_conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled", True) and interval > 0:
                result = wechat_mp.run_once(_mp_deps())
                if result.get("new"):
                    print(f"[mp] {result['new']} new articles from "
                          f"{len(result.get('items') or [])} sources", flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[mp] loop error: {exc}", flush=True)
            time.sleep(300)


# ---------------- X(Twitter) 指定用户发言（x_monitor.py + twscrape） ----------------

def _x_deps() -> dict:
    return {"get_conn": get_conn, "notify_fn": notifier.notify}


class XAccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    cookies: str = Field(min_length=10, description="auth_token=…; ct0=…")


class XWatchIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=500)
    with_replies: bool = False
    min_likes: int = Field(default=0, ge=0)


class XWatchPatchIn(BaseModel):
    note: str | None = None
    enabled: bool | None = None
    with_replies: bool | None = None
    min_likes: int | None = Field(default=None, ge=0)


class XReadIn(BaseModel):
    ids: list[int] | None = None
    all: bool = False


@app.get("/api/x/status")
def x_status():
    return x_monitor.get_status(_x_deps())


@app.get("/api/x/accounts")
def x_accounts():
    return {"items": x_monitor.list_accounts(_x_deps())}


@app.post("/api/x/accounts")
def x_account_save(body: XAccountIn):
    try:
        return x_monitor.save_account(_x_deps(), body.name, body.cookies)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/x/accounts/test")
def x_account_test(body: XAccountIn):
    return x_monitor.test_account(_x_deps(), body.name, body.cookies)


@app.delete("/api/x/accounts/{aid}")
def x_account_del(aid: int):
    try:
        return x_monitor.remove_account(_x_deps(), aid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/x/watch")
def x_watch():
    return {"items": x_monitor.list_watch(_x_deps())}


@app.post("/api/x/watch")
def x_watch_add(body: XWatchIn):
    try:
        return x_monitor.add_watch(_x_deps(), body.username, body.note,
                                   body.with_replies, body.min_likes)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.patch("/api/x/watch/{wid}")
def x_watch_patch(wid: int, body: XWatchPatchIn):
    try:
        return x_monitor.update_watch(_x_deps(), wid,
                                      **{k: v for k, v in body.model_dump().items()
                                         if v is not None})
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/x/watch/{wid}")
def x_watch_del(wid: int):
    try:
        return x_monitor.remove_watch(_x_deps(), wid)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/x/tweets")
def x_tweets(watch_id: int = 0, unread_only: bool = False, limit: int = 50):
    return {"items": x_monitor.list_tweets(_x_deps(), watch_id or None,
                                           unread_only, limit),
            "unread": x_monitor.unread_count(_x_deps())}


@app.post("/api/x/read")
def x_read(body: XReadIn):
    return {"updated": x_monitor.mark_read(_x_deps(), body.ids, body.all)}


@app.post("/api/x/fetch")
def x_fetch():
    """手动抓一轮。同步跑（每人一次 GraphQL，账号池内部轮换）。"""
    result = x_monitor.run_once(_x_deps())
    if result.get("error"):
        raise HTTPException(502, result["error"])
    return result


def _x_loop():
    """X 监控守护线程：按 x.interval_minutes（默认 30，0=关闭）抓一轮 + 新推文推微信。
    未配账号 / 未装 twscrape 时轮内直接跳过（每轮只读一次本地表，很便宜）。"""
    while True:
        try:
            conf = x_monitor.load_x_conf()
            interval = int(conf.get("interval_minutes") or 0)
            if conf.get("enabled", True) and interval > 0:
                result = x_monitor.run_once(_x_deps())
                if result.get("new"):
                    print(f"[x] {result['new']} new tweets", flush=True)
                elif result.get("error"):
                    print(f"[x] {result['error']}", flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[x] loop error: {exc}", flush=True)
            time.sleep(300)


def _model_watch_deps() -> dict:
    return {"get_conn": get_conn, "notify_fn": notifier.notify}


def _model_watch_loop():
    """模型发布监控守护线程：按 model_watch.interval_minutes（默认 60，0=关闭）
    逐主体拉一轮「新模型发布痕迹」→ sa_news（zai→02513、minimax→00100）。
    纯公开 API 免反爬，失败只打日志不重试（下轮自然重拉）。"""
    while True:
        try:
            conf = model_watch.load_conf()
            interval = int(conf["global"].get("interval_minutes") or 0)
            if conf["global"].get("enabled", True) and interval > 0:
                result = model_watch.run_once(_model_watch_deps())
                if result.get("inserted"):
                    print(f"[model-watch] {result['inserted']} new items "
                          f"(subjects: {result.get('subjects')})", flush=True)
                time.sleep(max(interval, 1) * 60)
            else:
                time.sleep(300)
        except Exception as exc:
            print(f"[model-watch] loop error: {exc}", flush=True)
            time.sleep(300)


def _discover_loop():
    """挖新股守护线程：按 discover.interval_minutes 跑一轮挖掘。

    刻意放成独立线程而不是挂进 _paper_loop：挖掘的价值与交易时段无关
    （盘后公众号/社媒的内容照样是信号），而且它有名册刷新这种「一跑就是
    12 个请求」的重量级操作，不该拖慢盘中每 30 分钟的决策节奏。
    """
    while True:
        try:
            conf = _conf_section("discover") or {}
            interval = int(conf.get("interval_minutes", 60) or 0)
            if not conf.get("enabled", True) or interval <= 0:
                time.sleep(300)
                continue
            result = stock_discovery.mine(_discover_deps())
            if result.get("ok"):
                added = 0
                if conf.get("auto_add", True):
                    aa = stock_discovery.auto_add(_discover_deps())
                    added = aa.get("added", 0)
                    if added:
                        print(f"[discover] 自动加自选 {added} 只: "
                              + ", ".join(x["code"] for x in aa.get("items", [])[:8]),
                              flush=True)
                        _discover_state["last_auto_added"] = aa.get("items", [])
                        try:
                            notifier.notify(
                                f"🔭 挖到 {added} 只高置信新标的，已加自选："
                                + "、".join(f"{x['name']}({x['code']})"
                                           for x in aa.get("items", [])[:8]),
                                event="discover")
                        except Exception:
                            pass
                msg = (f"[discover] 候选 {result.get('candidates', 0)} 只，"
                       f"自动加 {added} 只；各源 "
                       + json.dumps(result.get("scanned", {}), ensure_ascii=False))
                if result.get("source_errors"):
                    msg += "；源异常 " + json.dumps(result["source_errors"],
                                                   ensure_ascii=False)[:160]
                print(msg, flush=True)
                _discover_state.update({
                    "last_run": datetime.now().isoformat(timespec="seconds"),
                    "last_result": {k: v for k, v in result.items() if k != "roster"},
                    "auto_added": added})
            else:
                print(f"[discover] 挖掘失败: {result.get('why')}", flush=True)
                _discover_state["last_error"] = result.get("why")
            time.sleep(max(interval, 1) * 60)
        except Exception as exc:
            print(f"[discover] loop error: {exc}", flush=True)
            _discover_state["last_error"] = str(exc)
            time.sleep(300)


@app.get("/api/health")
def health():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1")
    # 顺带报一下策略监控状态（pending = 引用了策略且未触发的买入笔数）
    pending = 0
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM sa_trades t "
                        "JOIN sa_strategies s ON s.id = t.strategy_id "
                        "WHERE t.strategy_triggered_at IS NULL AND t.side = 'buy'")
            pending = cur.fetchone()[0]
    except Exception:
        pass
    return {"ok": True, "db": "cloud-pg",
            "strategy_pending": pending,
            "time": datetime.now().isoformat(timespec="seconds")}


# ---------------- 页面 ----------------

@app.get("/")
def index():
    # no-cache 不是「不缓存」：是每次都回来问一次 ETag。没收这行时浏览器会一直用
    # 旧副本——改完 static/index.html 刷新页面看到的还是老代码（表现为新加的字段
    # 渲染成 null、老映射还在用），很难看出是缓存问题。FileResponse 自带 ETag，
    # 所以未改动时仍是 304，代价只有一次条件请求。
    return FileResponse(BASE_DIR / "static" / "index.html",
                        headers={"Cache-Control": "no-cache"})


def _normalize_code(code: str) -> str:
    """A股：6 位数字；港股：4-5 位数字（统一补齐成 5 位，如 700 -> 00700）；
    美股/美股指数：us + 字母代码（如 usAAPL / usIXIC / usINX / usDJI）。"""
    code = (code or "").strip()
    if re.fullmatch(r"\d{6}", code):
        return code
    if re.fullmatch(r"\d{4,5}", code):
        return code.zfill(5)
    if re.fullmatch(r"us[A-Za-z.\-]{1,6}", code):
        return "us" + code[2:].upper()
    raise HTTPException(400, "股票代码格式：A股 6 位数字（600519）；港股 4-5 位数字（00700 或 700）；"
                             "美股/指数 us+代码（usAAPL / usIXIC）")


# ---------------------------------------------------------------------------
# 一次性副作用守卫
# ---------------------------------------------------------------------------
# 为什么需要：本文件以 `python app.py` 跑时模块名是 __main__，而
# bili_monitor / news_fetcher / wb_monitor / notifier / sector 里有
# `from app import get_conn` 这种**延迟导入**（为避开循环依赖）。第一次触发时
# Python 会把 app.py 再当作模块 `app` 完整执行一遍 —— 于是 init_db() 跑两次、
# 下面十几个守护线程也全部起了两份（实测 _paper_loop 同时存在 Thread-11 和
# Thread-28，各有各的 last_slot，于是同一个 slot 被判了两轮）。
#
# 这里用**进程级**判据而不是模块级标志：重复的那个是另一个模块对象，
# 模块级变量对它来说是全新的，挡不住。threading.enumerate() 是进程全局的，
# 按线程名去重才有效。
_BOOTSTRAPPED = "sa_bootstrap_done"


def _bootstrap_once() -> bool:
    """整个进程里只执行一次建表/种子/守护线程。返回是否真的执行了。"""
    import sys
    if getattr(sys, _BOOTSTRAPPED, False):
        return False
    setattr(sys, _BOOTSTRAPPED, True)
    return True


def _macro_loop():
    """宏观（美债/中债收益率）+ 新股排期 守护线程。

    频率与理由：
    - 收益率**每个交易日开盘后**同步一次即可（美债按美国交易日更新，一天一版），
      再加异动检查（10Y 日变动超阈值推微信，同向冷却 12 小时）。
    - 新股排期每天一次：申购/上市排期会调整，但不会盘中改。
    - 休市/调休提醒每天查一次：长假前最后一个交易日 + 调休上班的周末。

    三件事放一个线程里，因为都是「一天一次」的轻活，各自起线程没意义。
    """
    last_rate_day = None
    last_ipo_day = None
    last_holiday_day = None
    while True:
        try:
            today = datetime.now().date()
            mconf = _conf_section("macro")

            # ① 收益率同步 + 异动检查
            if mconf.get("enabled", True) and last_rate_day != today:
                last_rate_day = today
                if holiday_calendar.is_trading(today):
                    try:
                        with get_conn() as conn:
                            macro_rates.sync(conn, days=400)
                            macro_rates.check_alert(
                                conn, notify_fn=_notifier_notify_safe,
                                threshold=float(mconf.get("alert_threshold_bp", 5)) / 100,
                                cooldown_hours=int(mconf.get("alert_cooldown_hours", 12)))
                    except Exception as exc:
                        print(f"[macro] 收益率同步失败: {exc}", flush=True)
                    # 全球利率（FRED，2026-10-17 加）：与美债同一个「交易日一次」
                    # 节奏。6 个 CSV 每次 ~1s，不贵；月度序列也能第一时间拿到
                    # 月中更新。独立 try —— FRED 挂了不能把中美收益率同步标成失败。
                    if mconf.get("global_enabled", True):
                        try:
                            with get_conn() as conn:
                                macro_rates.sync_global(conn, days=400)
                        except Exception as exc:
                            print(f"[macro] 全球利率同步失败: {exc}", flush=True)

            # ② 新股排期同步 + 上市提醒 + 打新额度提醒
            if mconf.get("ipo_enabled", True) and last_ipo_day != today:
                last_ipo_day = today
                try:
                    ipo_calendar.sync()
                    for a in ipo_calendar.listing_alerts(
                            lead_days=int(mconf.get("ipo_alert_lead_days", 1))):
                        _notifier_notify_safe(a["title"], a["content"],
                                              event="ipo_listing")
                except Exception as exc:
                    print(f"[ipo] 排期同步失败: {exc}", flush=True)

                # 打新额度提醒（2026-10-01 加）
                # 额度按 T-2 日前 20 个交易日日均市值算，所以**必须提前很多天**：
                # 补仓只占 20 日窗口的 1/20，等 T-2 才动手日均爬不上去。
                # 提前量是按「配号数涨到目标需要几个交易日」倒推的，不是拍脑袋的常数。
                if mconf.get("ipo_quota_alert_enabled", True):
                    try:
                        import ipo_quota_alert
                        qa_alerts = ipo_quota_alert.build_alerts(
                            holdings=_holdings_for_ipo(),
                            days=int(mconf.get("ipo_quota_lookahead_days", 45)),
                            notify=True)
                        if qa_alerts:
                            _notifier_notify_safe(
                                f"🎫 打新额度提醒（{len(qa_alerts)} 只）",
                                ipo_quota_alert.format_wx(qa_alerts),
                                event="ipo_quota")
                        else:
                            print("[ipo] 今天没有到提醒时机的打新额度提醒",
                                  flush=True)
                    except Exception as exc:
                        print(f"[ipo] 额度提醒失败: {exc}", flush=True)

            # ③ 休市/调休提醒
            if last_holiday_day != today:
                last_holiday_day = today
                try:
                    holiday_calendar.check_holiday_alert(
                        notify_fn=_notifier_notify_safe)
                except Exception as exc:
                    print(f"[holiday] 休市提醒失败: {exc}", flush=True)

            # ④ 现金/存款基准同步（2026-11-08）：LPR + 货基 7 日年化，从 101
            # /cash-baseline 拉一条 HTTP。自带 sync_due（默认一周一次），
            # 缓存新鲜时这里是纯 no-op；失败沿用旧缓存，不影响其它 ③ 步。
            try:
                import cash_baseline as _cb
                if _cb.load_conf().get("enabled", True) and _cb.sync_due():
                    _cb.sync()
            except Exception as exc:
                print(f"[cash_baseline] loop 同步失败: {exc}", flush=True)
        except Exception as exc:
            print(f"[macro] loop error: {exc}", flush=True)
        time.sleep(1800)


def _etf_flows_loop():
    """核心宽基 ETF 资金流守护线程（2026-10-17 加）。

    节奏（两个窗口，都是幂等回补，不赌「第一次就拿到」）：
    - **早间 09:00~11:00**：补昨晚没出全的净值 / 把深市 T-1 快照写进它应在的日期；
    - **盘后 16:15 起每 30 分钟**：沪市当日份额 16:00 后才发布（发布时间不定），
      当日最多 8 轮（`pm_attempts`）—— 份额当天出不来时没必要一遍遍捶接口。

    周末/假日不跑（`is_trading` 折叠语义，与采集路径一致：宁可用陈旧数据、
    也不在休市日白刷接口）。反复跑安全：sync 对已存日期不重复请求、
    写入 ON CONFLICT upsert。
    """
    last_seen_day = None
    pm_attempts = 0
    while True:
        try:
            now = datetime.now()
            today = now.date()
            if last_seen_day != today:
                last_seen_day = today
                pm_attempts = 0                    # 跨日重置（不是按轮次累计）
            conf = _conf_section("etf_flows")
            if conf.get("enabled", True) and holiday_calendar.is_trading(today):
                hm = now.strftime("%H:%M")
                morning = "09:00" <= hm <= "11:00"
                evening = hm >= "16:15" and pm_attempts < 8
                if morning or evening:
                    if evening:
                        pm_attempts += 1
                    try:
                        with get_conn() as conn:
                            r = etf_flows.sync(
                                conn, days=int(conf.get("backfill_days", 30)))
                        print(f"[etf] 同步: stat_date={r.get('stat_date')} "
                              f"当日就绪={r.get('latest_is_today')} "
                              f"upserted={r.get('upserted')} "
                              f"errors={len(r.get('errors') or [])}", flush=True)
                    except Exception as exc:
                        print(f"[etf] 同步失败: {exc}", flush=True)
        except Exception as exc:
            print(f"[etf] loop error: {exc}", flush=True)
        time.sleep(1800)


def _holiday_loop():
    """节假日日历守护线程：确保今年/明年覆盖，每天查一次。

    为什么需要它：国务院办公厅的放假通知**每年 11 月上旬才发布**，跨年时
    新一年的日历还不存在。`holiday_calendar.is_trading()` 在没有当年日历时
    会退回「周一~周五」，等于长假期间又会把休市日当交易日。

    刻意不在启动路径上同步构建：build() 要抓公告 + 调 LLM（约 30 秒），
    放模块导入里会把整个服务启动阻塞掉。这里放到独立线程，缺了就补，
    有缓存就什么都不做。
    """
    last_check = None
    while True:
        try:
            today = datetime.now().date()
            if last_check != today:
                last_check = today
                missing = [y for y in (today.year, today.year + 1)
                           if holiday_calendar.calendar(y) is None]
                if missing:
                    print(f"[holiday] 缺 {missing} 年日历，尝试从国务院公告构建", flush=True)
                    res = holiday_calendar.refresh(missing)
                    if res.get("ok"):
                        print(f"[holiday] 已补齐 {res['ok']}", flush=True)
                    for y, err in (res.get("failed") or {}).items():
                        # 正常情况：次年通知还没发。降级成周一~周五，日志说清即可
                        print(f"[holiday] {y} 年构建失败（该年通知通常 11 月才发布）: "
                              f"{err}", flush=True)
        except Exception as exc:
            print(f"[holiday] loop error: {exc}", flush=True)
        time.sleep(3600)


def _start_daemon(target, name: str, args=()) -> bool:
    """按名字启动守护线程，**同一进程内每个名字只启动一次**。
    import sys 放在函数内：模块级已经有不少 import，这里不引入新的模块级依赖。

    为什么不用 `threading.enumerate()` 判活：那个判据依赖「线程此刻还活着」，
    一旦某个循环退出过（异常逃逸、或以后改成可结束的形态），重新导入模块时
    就会把它再起一份 —— 2026-09-28 实测 sa_mp / sa_x 就各多了一份。
    改用挂在 sys 上的进程级集合：模块对象有几个都无所谓，进程内唯一。

    sys 里的键不能用一个裸常量（模块各自一份），所以用固定字符串。
    """
    import sys
    started = getattr(sys, "sa_started_daemons", None)
    if started is None:
        started = set()
        setattr(sys, "sa_started_daemons", started)
    if name in started:
        return False
    started.add(name)
    threading.Thread(target=target, args=args, name=name, daemon=True).start()
    return True


# ---- 实例角色（2026-12-05）：replica = 只读调试实例 ----
# 必须在 init_db 之前判定：replica 不跑 DDL（见 init_db 里的说明），
# 否则与 primary 同时启动会互抢 ALTER TABLE 的 ACCESS EXCLUSIVE 锁 → 全卡死。
_INSTANCE_ROLE = str((_conf_section("instance") or {}).get("role") or "primary").strip().lower()
_IS_REPLICA = (_INSTANCE_ROLE == "replica")

# 全局单连接复用不需要：每请求短连接即可（本地工具规模）
_BOOTSTRAP = _bootstrap_once()
if _BOOTSTRAP:
    init_db()

# 快照落库（2026-11-23 用户裁决「所有快照都落库」）：DDL 建好后注入 DB 工厂，
# 之后 list/create/delete/report 全部读写 sa_trade_snapshots；侧车历史快照首次
# 「只插不覆盖」补进库（DB 为准，避免启动把库里的新快照回退成旧文件）。
# DB 不可用时退回文件后端，不阻断启动。
if _BOOTSTRAP:
    try:
        trade_snapshot.configure_db(get_conn)
        _sn_added, _sn_skipped = trade_snapshot.migrate_file_to_db()
        print(f"[snapshot] 存储=postgres/sa_trade_snapshots 迁移新增 {_sn_added} 跳过 {_sn_skipped}",
              flush=True)
    except Exception as exc:
        trade_snapshot.configure_db(None)
        print(f"[snapshot] 落库初始化失败，保持文件后端: {exc}", flush=True)

# 侧车落库（2026-11-30 用户要求「资金流水/持仓锚点/锚定配置落 101 数据库」）：
# 与快照同款——DDL 建好后注入 DB 工厂，侧车只在库空时导入（只插不覆盖，
# 避免用户删除后又被侧车「复活」）；DB 不可用则退回文件后端，不阻断启动。
if _BOOTSTRAP:
    for _mod_name, _mod, _tbl in (
            ("持仓锚点", account_anchors, "sa_account_anchors"),
            ("需求池", demands, "sa_demands"),
            ("银证转账", broker_cash, "sa_broker_cash_flows"),
            ("锚定配置", watch_anchor, "sa_watch_anchor_targets/bindings")):
        try:
            _mod.configure_db(get_conn)
            _a, _b = _mod.migrate_file_to_db()
            print(f"[{_mod_name}] 存储=postgres/{_tbl} 迁移新增 {_a} 跳过 {_b}", flush=True)
        except Exception as exc:
            _mod.configure_db(None)
            print(f"[{_mod_name}] 落库初始化失败，保持文件后端: {exc}", flush=True)

# 币圈白名单/行情表（幂等 DDL + 8 只种子合约，ON CONFLICT DO NOTHING）
if _BOOTSTRAP:
    try:
        crypto_watch._ensure_tables(_crypto_deps())
    except Exception as exc:
        print(f"[crypto] init tables failed: {exc}", flush=True)

    # 公众号订阅源/文章表（幂等 DDL）
    try:
        wechat_mp._ensure_tables(_mp_deps())
    except Exception as exc:
        print(f"[mp] init tables failed: {exc}", flush=True)

    # X 账号/监听用户/推文表（幂等 DDL）
    try:
        x_monitor._ensure_tables(_x_deps())
    except Exception as exc:
        print(f"[x] init tables failed: {exc}", flush=True)

    # 模拟盘目标模式表（幂等 DDL）
    try:
        paper_goal.ensure_tables(_paper_deps())
    except Exception as exc:
        print(f"[paper_goal] init tables failed: {exc}", flush=True)

    # 微信对话留档表（幂等 DDL）
    try:
        wx_chat.ensure_table(_wx_deps())
    except Exception as exc:
        print(f"[wx_chat] init tables failed: {exc}", flush=True)

    # 国际期货 / 汇率表（幂等 DDL；期货还会补种 OIL/白银/天然气/铜）
    try:
        futures_watch._ensure_tables(_futures_deps())
    except Exception as exc:
        print(f"[futures] init tables failed: {exc}", flush=True)
    try:
        fx_watch._ensure_tables(_fx_deps())
    except Exception as exc:
        print(f"[fx] init tables failed: {exc}", flush=True)
    # 聚宽策略每日结论：sa_strategy_daily（逐策略结论）+ sa_strategy_daily_run（轮次台账）
    try:
        strategy_daily._ensure_tables({"get_conn": get_conn})
    except Exception as exc:
        print(f"[strategy_daily] init tables failed: {exc}", flush=True)


def _warmup_mini_racer() -> None:
    """在起任何守护线程之前，先在主线程建一个 MiniRacer 并常驻引用。

    mini-racer 0.14 的 V8 platform 是惰性初始化的，且这一步不是线程安全的：
    两个守护线程同时首次 `MiniRacer()` 会 native abort
    （`partition_address_space.cc(243) Check failed: !IsConfigurablePoolInitialized()`），
    进程直接死、日志里只有一行 FATAL。akshare 有多个模块（同花顺板块、sina、
    cninfo…）各自 import py_mini_racer，所以正常运行时必然出现并发首次调用。
    实测可复现：不开预热两线程必崩，预热后两线程都正常。
    """
    try:
        from py_mini_racer import MiniRacer
        globals()["_MINI_RACER_WARM"] = MiniRacer()
    except Exception as exc:
        print(f"[warmup] mini-racer 预热失败（不影响主流程）：{exc}", flush=True)


_warmup_mini_racer()

# 声明微信客户端在线（iLink notifystart）。
# **必须在每次服务启动时做**：iLink 侧的「会话」不是持久状态，重启后不重新
# 声明的话，所有出站推送都会 ret=-2 prepare failed —— 表现为「微信通知突然
# 全没了」，但代码里没有任何地方会告诉你原因。抄官方 channel.ts::startAccount。
if _BOOTSTRAP:
    _wx_session_state = notifier.ensure_session()
    if _wx_session_state.get("ok"):
        print("[wx] iLink 会话已声明在线（notifystart ok）", flush=True)
    elif notifier.ilink_creds().get("bot_token"):
        print(f"[wx] notifystart 未成功（{_wx_session_state.get('error')}），"
              f"微信推送可能失败", flush=True)

# ---------------- 交易理由蒸馏（每日自动，2026-12-15 用户裁决「每天定时自动跑」） ----------------
# 输入：每笔实盘交易**人工手写**的理由 + FIFO 配对后的已实现盈亏。
# 输出：sa_trade_lessons 里的交易教训；**只有被采纳（adopted）的才回注到 agent 上下文**。
# 不自动下单、不自动采纳 —— 教训只是建议层，采纳与否由本人决定。


def _trade_distill_conf() -> dict:
    """trade_reason 段（config.yaml 顶层）。缺段/坏值 → 走默认。"""
    c = _conf_section("trade_reason")
    return {"enabled": bool(c.get("enabled", True)),
            "distill_time": str(c.get("distill_time") or "18:10")}


def _trade_distill_loop():
    """每天到点跑一次「人工理由 → 交易教训」蒸馏。

    每 5 分钟醒一次：**到点**且**今天还没蒸馏过**才跑。
    「今天跑过没有」看 sa_trade_lessons 的 lesson_date —— 所以重启容器不会重复跑，
    错过了点（容器当时没开）当天晚些时候会补跑一次。
    """
    while True:
        try:
            conf = _trade_distill_conf()
            if conf.get("enabled"):
                hhmm = _parse_hhmm(conf.get("distill_time"))
                now = datetime.now()
                if hhmm and (now.hour, now.minute) >= hhmm:
                    if not trade_reason.distilled_today():
                        try:
                            res = trade_reason.distil_now()
                            print("[trade-reason] 蒸馏: %s" % res, flush=True)
                            if res.get("ok") and res.get("titles"):
                                notifier.notify(
                                    "交易理由蒸馏完成",
                                    "新提炼 %d 条教训（采纳后才会进 agent 上下文）：\n%s"
                                    % (len(res["titles"]),
                                       "\n".join("- %s" % t for t in res["titles"])),
                                    event="trade_reason")
                        except Exception as exc:  # noqa: BLE001
                            print("[trade-reason] 蒸馏失败: %s: %s"
                                  % (type(exc).__name__, exc), flush=True)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(300)


# 自动新闻抓取后台线程（fetch_interval_minutes=0 时轮内直接跳过）
_start_daemon(_auto_fetch_loop, "sa_auto_fetch")

# B站动态定时抓取后台线程（bili.interval_minutes=0 时轮内直接跳过）
_start_daemon(_bili_auto_loop, "sa_bili")

# 微博博主动态定时抓取后台线程（wb.interval_minutes=0 时轮内直接跳过）
_start_daemon(_wb_auto_loop, "sa_wb")

# 小红书关键词舆情定时抓取后台线程（xhs.interval_minutes=0 时轮内直接跳过）
_start_daemon(_xhs_auto_loop, "sa_xhs")

# 模型发布监控后台线程（GitHub releases + HuggingFace 上传 → sa_news；
# 多主体：zai→02513、minimax→00100；model_watch.interval_minutes=0 时轮内直接跳过）
_start_daemon(_model_watch_loop, "sa_model_watch")

# 交易理由蒸馏后台线程（每天一次，跑到点且今天没跑过才执行）
_start_daemon(_trade_distill_loop, "sa_trade_distill")

# 价格监控后台线程（每 interval_minutes 扫一轮价格监控，命中即推微信；只提醒不下单）
_start_daemon(_price_watch_loop, "sa_price_watch")
# 清仓接回监控（2026-12-27 用户裁决「止损清空后跌到位要提醒我接回去」）
_start_daemon(_reentry_watch_loop, "sa_reentry_watch")

# 每日总资产「盘中最高/最低」落库守护线程（收盘后补算最近 5 个交易日，
# 防腾讯 5 日窗口滚过后那天的极值永久丢失）
_start_daemon(_intraday_range_loop, "sa_intraday_range")

# 止盈策略监控后台线程（交易时段每 60s 扫一次，触发即通知）
_start_daemon(_strategy_loop, "sa_strategy")

# 板块轮动快照后台线程（交易日收盘后自动采集当日板块全量，供轮动分析）
_start_daemon(sector_mod._sector_auto_loop, "sa_sector")

# 港股板块归属采集线程（东财 slist 逐票查归属 -> sa_hk_stock_boards，港股板块分靠它）
_start_daemon(_hk_sector_loop, "sa_hk_sector")

# 板块盘中监控线程（交易时段每 5 分钟采样 + 急拉/涨停骤增预警；config.yaml sector 段可配）
_start_daemon(sector_mod._intraday_loop, "sa_intraday")

# 提款计划检查线程（交易日 15:10 起半小时查达标/临期，里程碑推微信）
_start_daemon(_withdrawal_loop, "sa_withdrawal")

# 财经日历盘前提醒线程（交易日早 8–12 点窗口，今明事件/重要预告推微信）
_start_daemon(_calendar_loop, "sa_calendar")

# CPI 排期同步线程（中/美 CPI 公布时间 → data/econ_sync.json，默认每日一轮）
_start_daemon(_econ_sync_loop, "sa_econ_sync")

# 财报披露前/后避险预案线程（持仓 ∩ 预约披露日窗口：披露前推 if/else 分支，
# 披露后推实际值落在哪一支 + 离场建议）。**只给建议、绝不下单**。
_start_daemon(_event_risk_loop, "sa_event_risk")

# 节假日/交易日历（真源=国务院放假公告，LLM 抽取）。放最后起：它可能触发一次
# 抓公告+LLM 的慢操作，不该排在其它守护线程前面拖慢它们就绪。
_start_daemon(_holiday_loop, "sa_holiday")

# 宏观（美债收益率异动 + 新股排期 + 休市提醒），每半小时一轮
_start_daemon(_macro_loop, "sa_macro")

# 核心宽基 ETF 资金流（早间 09:00~11:00 补净值 + 盘后 16:15 起每 30 分钟
# 拉当日份额，当日最多 8 轮；周末/假日跳过）
_start_daemon(_etf_flows_loop, "sa_etf_flows")

# 自选股事件告警线程（工作日 8:30 后每日一轮：解禁/增发上市新事件推微信）
_start_daemon(_alerts_loop, "sa_alerts")

# 全市场供给冲击 + 海外市场线程（工作日 8:30 后每日一轮：解禁潮达中潮以上、或
# 出现港资抽离信号时才推；两者都是开盘前必须知道的信息，见 _supply_market_loop）
_start_daemon(_supply_market_loop, "sa_supply_market")

# 视频号监控线程（channels.enabled=true 才真正轮询；依赖本机 PC 微信 + wx_channel）
_start_daemon(_channels_loop, "sa_channels")

# 分析技法学习线程（从公众号文章萃取判读规则；默认 12h 一轮，不推通知）
_start_daemon(_analysis_learn_loop, "sa_analysis_learn")

# 盘中大盘量能监控线程（交易时段每 5 分钟采量比，放量/缩量翻转推微信；volume 段可配）
_start_daemon(_market_volume_loop, "sa_market_volume")

# 模拟交易线程（交易日盘中每 interval_minutes 判断一轮 / 16:10 结算复盘；
# paper.enabled=false 轮内跳过）
# replica 的其余副作用（通知抑制 / 模拟盘不跑 / 落库不失效）在下面接线。
if _IS_REPLICA:
    import notifier as _notifier_mod
    import daily_pnl as _daily_pnl_mod
    _notifier_mod.SUPPRESS = True
    _daily_pnl_mod.INHIBIT = True
    print("[instance] role=replica（只读调试实例）：通知已抑制、模拟盘不跑、"
          "落库不失效", flush=True)
else:
    print(f"[instance] role={_INSTANCE_ROLE}", flush=True)

if not _IS_REPLICA:
    _start_daemon(_paper_loop, "sa_paper")
_start_daemon(_paper_strategy_loop, "sa_paper_strategy")

# 实盘做T建议线程（2026-10-11）。**只给建议、只读不写、不下单**，
# 存在的理由：建议原来只在你打开页面时才算一次 —— 盘中价差到门槛的那 10 分钟
# 你没看页面就错过了，而做T本来就是抓瞬时波动。
# 只在「有可执行单」且「与上次通知的集合不同」时推，否则噪音等于没报警。
_start_daemon(_t_advisory_loop, "sa_t_advisory")

# 做T引擎看门狗（2026-12-15）：交易时段内引擎不跑就喊人。
_start_daemon(_t_adv_watchdog, "sa_t_adv_watchdog")

# 上线自检守护线程（2026-12-15）：周期跑全量自检 → 落库 → 有 blocker 推微信。
# 与「启动自检」（_selfcheck_engine_contracts）分工：那个只查跨模块签名、
# 跑一次；这个是**持续**的，能发现「上线时好的、跑一小时后坏了」。
_start_daemon(_selfcheck_loop, "sa_selfcheck")

# 启动自检：跨模块调用签名必须对得上（2026-12-15 事故根因是「半补丁部署」）。
try:
    _problems = _selfcheck_engine_contracts()
    if _problems:
        print("[selfcheck] 跨模块签名不一致: " + " | ".join(_problems), flush=True)
        _notifier_notify_safe(
            "部署版本不一致",
            "以下跨模块调用的参数对不上，相关引擎可能直接报错停摆：\n"
            + "\n".join("· " + p for p in _problems),
            event="t_advisory")
except Exception as exc:
    print(f"[selfcheck] 自检异常: {exc}", flush=True)

# 聚宽策略每日结论线程（2026-10-23）。**只出结论、绝不下单**：按每套策略
# 的前置条件跑最后一个交易日，给出「买/卖哪只、多少股」，汇总后推通知。
# 与前一个线程一样只在有建议时推（每天一条「今日无调仓」= 噪音）。
_start_daemon(_strategy_daily_loop, "sa_strategy_daily")

# 每日报告线程（盘前简报 / 盘后复盘；时间点见 config.yaml schedule 段，网页可改）
_start_daemon(_daily_reports_loop, "sa_daily_reports")

# 国际期货抓取线程（akshare 国际商品；futures.interval_minutes=0 轮内跳过）
_start_daemon(_futures_loop, "sa_futures")

# 汇率抓取线程（新浪外汇；fx.interval_minutes=0 轮内跳过）
_start_daemon(_fx_loop, "sa_fx")

# 市场温度采样（申万月报 + 中证日线；market_temperature.interval_minutes=0 轮内跳过）
_start_daemon(_market_temp_loop, "sa_market_temp")

# 币圈 24h 监控线程（gate.io 股票永续；crypto.interval_minutes=0 轮内跳过）
_start_daemon(_crypto_loop, "sa_crypto")

# 币圈↔股票关联统计线程（crypto.link_refresh_hours 控制重算节奏，与抓价周期解耦）
_start_daemon(_crypto_link_loop, "sa_crypto_link")

# 公众号文章监控线程（wechat_mp.py；mp.interval_minutes=0 轮内跳过）
_start_daemon(_mp_loop, "sa_mp")

# X(Twitter) 指定用户发言监控线程（x_monitor.py；x.interval_minutes=0 或未配账号时跳过）
_start_daemon(_x_loop, "sa_x")
_start_daemon(_discover_loop, "sa_discover")

# 机构信号采集线程（institution_signals.py）：
# 研报评级每天一轮；持仓只在披露季窗口；指数成分快照收盘后 diff。
# 默认关（paper.inst_signals.enabled=false），关着时线程只空转不干活。
_start_daemon(_inst_loop, "sa_inst")

# 微信入站长轮询线程（wx_inbound.py + wx_chat.py）。
# 它同时负责**给 iLink token 保活** —— 没有持续的长轮询，token 几小时内就会失效，
# 所以即使把 wx_chat.enabled 关掉，这个线程也不能停。
#
# 🔴 只有 primary 才轮询（2026-12-06）：两个实例拿同一个 bot_token（凭据在云库
# sa_wx_ilink 共享）同时长轮询，会抢同一条 getupdates 队列、交替推进同一个游标 ——
# 表现就是「微信机器人自动断开 / 消息时有时无」，而且 replica 还会自己回一遍
# 造成重复回复（replica 只抑制了 notifier，wx_inbound.send_text 是直连 iLink 的）。
# replica 的网页与 API 仍全部可用，只是不碰微信通道。
def _wx_outbox_loop():
    """延迟出站队列补发线程（2026-12-26）。

    官方插件是在「用户发来消息」时补发（那时的 context_token 刚刷新，最容易成功）；
    这里再补一个 5 分钟一轮的巡检 —— 万一用户没说话、但服务端那边恢复了出站资格，
    队列里的消息也能自己走掉，不用等用户开口。
    """
    import notifier
    while True:
        try:
            notifier.flush_wx_outbox(limit=20)
        except Exception as exc:  # noqa: BLE001
            print(f"[wx-outbox] 补发异常: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(300)


if not _IS_REPLICA:
    _start_daemon(wx_chat.run_forever, "sa_wx_inbound", args=(_wx_deps(),))
    _start_daemon(_wx_outbox_loop, "sa_wx_outbox")
else:
    print("[instance] replica：不启动微信入站长轮询（避免与 primary 抢 iLink 会话）",
          flush=True)

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8686)
