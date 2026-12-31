"""config.yaml 的完整配置模式（config_schema.py）——「所有配置项都能在网页上改」的实现基础。



## 为什么要有这个文件



之前每个模块的网页设置是**手写**的：新闻页手写 4 个输入框、调度页手写币圈那几个…

漏掉是必然的（`fetch_timeout_minutes`、`alert_notify`、`paper.max_position_pct`、

`alerts.days`、`mp.base_url`…都曾经改不了只能手改 yaml）。



现在改成：模式（schema）里**声明**每个键的类型/范围/默认值/说明/是否敏感，

后端按模式校验并回写，前端按模式**动态生成**表单。好处：



1. 覆盖度由模式保证——加配置项只要在 SCHEMAS 加一行，前端自动出现输入框

2. 类型与范围在后端统一校验，不再散落在各个 PUT 接口里

3. 每个字段都能带 `help`，写清楚「0 是什么意思」这类不看源码就不知道的事

4. 敏感项（api_key / auth_code / mp.auth）统一标 `secret`，接口只回掩码



## 与其它配置写入路径的关系



本模块是**通用入口**（`/api/config/all`），与既有的专用入口并存：

- 通用：`GET/PUT /api/config/all` —— 这里，改任意键

- 专用：`/api/schedule`（时间点）、`/api/llm/config`、`/api/notify/config`、

  `/api/crypto/links` —— 为了那几个页面的顺手操作



两者写的是同一个 config.yaml，都走 conf_util.WRITE_LOCK，不会互相踩。

"""



from typing import Any



import notify_events  # 通知事件登记表（零依赖模块，config_schema 需要它生成字段）



# 字段简写：

#   t=int/float/bool/str/list/time/password/url

#   d=默认值  lo/hi=取值范围（int/float）  req=是否必填

#   secret=True  接口只回掩码，PUT 时留空=不修改

#   adv=True     「高级」项，默认折叠（不常用但要能改）

#   hidden=True  **不出现在通用表单里**，但仍可被 /api/config/all 读写与校验。

#                用来登记那些「在别的页面有专门 UI，在这里只想别报成未覆盖」的键

#                （如 notify.events.*：40 个复选框塞进 ⚙️调度 的通用表单没法看）

#   choices=[..] 枚举



SCHEMAS: dict[str, dict[str, Any]] = {

    # ===================================================================

    # 聚宽社区策略采集（2026-09-30）

    # ===================================================================

    "jq": {

        "label": "🧩 聚宽策略库采集",

        "help": "爬聚宽社区的策略帖入库，供本地 LLM 抽取实现步骤/运行效果/适用场景，"

                "再拿本地回测验证。**防重复爬取**靠 `url_hash` 唯一键（sha1）+ "

                "INSERT ON CONFLICT DO NOTHING —— 命中即跳过，连详情请求都不发。"

                "两个实测出来的坑写在这：① 社区站的「通用参数」就是 **cookie 里的 "

                "token**，匿名访问一律返回「缺失必要的通用参数」（我试过 20 多种"

                "猜法全失败就是没意识到这点）；② 列表接口的 `content` 是**截断摘要**，"

                "完整正文和代码块只在 `detailV2` 里，所以必须逐篇拉详情。",

        "fields": [

            {"key": "token", "t": "str", "d": "", "secret": True,

             "label": "会话 token",

             "help": "**怎么拿**：浏览器登录 joinquant.com → F12 → Network → "

                     "任一请求 → Request Headers → Cookie 里找 `token=xxxxxxxx`"

                     "（不是 PHPSESSID）。或者用 kimi-webbridge 打开社区页抓 cookie。"

                     "token 会过期；没配时端点直接报「没有 token」，不会静默失败。"},

            {"key": "timeout", "t": "int", "d": 25, "lo": 5, "hi": 120,

             "label": "请求超时(秒)", "adv": True},

            {"key": "min_interval", "t": "float", "d": 0.6, "lo": 0, "hi": 10,

             "step": 0.1, "label": "最小请求间隔(秒)", "adv": True,

             "help": "社区站没公开频率上限，但别当它没有。设 0 = 不限速"

                     "（不建议，我实测把东财打挂过两次）。"},

            {"key": "pages_per_run", "t": "int", "d": 1, "lo": 1, "hi": 50,

             "label": "每轮抓几页列表", "adv": True,

             "help": "一页 20 条。策略分类 cate=3。"},

            {"key": "fetch_per_run", "t": "int", "d": 20, "lo": 1, "hi": 200,

             "label": "每轮抓几篇详情", "adv": True,

             "help": "详情比列表重得多（正文 + 可能的评论区）。"

                     "一轮 20 篇大约 1~2 分钟。"},

            # ---- LLM 抽取 ----

            {"key": "extract.enabled", "t": "bool", "d": False,

             "label": "抓完自动用 LLM 抽取",

             "help": "**会花钱**，每篇一次 Claude 调用（长文约 3~6 万 token）。"

                     "默认关。关掉时仍可手动点「抽取」。"

                     "已抽过且内容没变化的不会重复抽。"},

            {"key": "extract.per_run", "t": "int", "d": 2, "lo": 1, "hi": 10,

             "label": "每轮抽几篇", "adv": True,

             "help": "别一次抽太多：抽取是**同步阻塞**的，一篇长文要 30~90 秒，"

                     "一次 10 篇会把 HTTP 请求挂住好几分钟（前端会转圈）。"},

            {"key": "extract.only_runnable", "t": "bool", "d": True,

             "label": "只抽有完整源码的", "adv": True,

             "help": "只抽「有代码块且没被作者用 `...` 省略」的。"

                     "脱敏帖的函数体是空的，抽出来的「实现步骤」价值很低，"

                     "但对判断「值不值得深挖」仍然有用 —— 关掉就会连它一起抽。"},

        ],

    },

    # ===================================================================

    # 聚宽策略每日结论（2026-10-23）

    # ===================================================================

    "strategy_daily": {

        "label": "📤 聚宽策略每日结论",

        "help": "每天收盘后把**契约合规**的聚宽策略各跑一遍，回答「按这套策略，"

                "最后一个交易日实际怎么调仓、折到你的账户是多少股」。"

                "**只出结论、绝不下单** —— 下单决策仍由 LLM 交易员做。"

                "「符合策略契约」是硬门槛：结构/API 白名单/入口函数三层，"

                "不合格的策略会以 contract_failed 记在表里并写明原因，不会静默跳过。"

                "实测一条 486 天窗口的策略跑完约 **384 秒**（建切片 CSV 15MB + "

                "上传 44MB + 容器回测），所以整轮是分钟级、不是秒级。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "每天自动运行（调度页同一个开关）",

             "help": "关掉只是**本线程不自己跑**，手动点「试运行」仍然可用。"

                     "开启时每天 `run_time` 之后跑一轮（当天已跑过就跳过）。"},

            {"key": "min_score", "t": "int", "d": 4, "lo": 0, "hi": 100,

             "label": "策略可移植分门槛",

             "help": "`portable_score` 低于此值的策略不进沙箱（不烧远端资源）。"

                     "实测库里 13 条有源码的策略只有 1 条过契约，"

                     "所以这个门槛目前不是主要限制 —— 主要限制是契约。"},

            {"key": "max_strategies", "t": "int", "d": 20, "lo": 1, "hi": 200,

             "label": "每轮最多跑几个策略", "adv": True,

             "help": "按 portable_score 降序取。每个约 6 分钟，20 个就是一小时出头。"},

            {"key": "max_codes", "t": "int", "d": 1200, "lo": 50, "hi": 6000,

             "label": "切片最多几只股票", "adv": True,

             "help": "全市场切片 CSV 会到几百 MB。1200 只是实测上传 44MB / 建表 "

                     "15 秒的规模；再多会显著拉长 SSH 上传时间。"},

            {"key": "universe_top_n", "t": "int", "d": 600, "lo": 50, "hi": 6000,

             "label": "按成交额取前几只做候选池", "adv": True,

             "help": "策略要「全市场」时（如 `get_all_securities`）沙箱只有这个池子，"

                     "闸门会记 `universe_truncated` 并降级为 reject。"},

            {"key": "universe_sample_days", "t": "int", "d": 12, "lo": 3, "hi": 60,

             "label": "成交额采样天数", "adv": True,

             "help": "用最近 N 个交易日的成交额中位数排序，避免单日异常放量把票顶上来。"},

            {"key": "lookback_days", "t": "int", "d": 730, "lo": 60, "hi": 2000,

             "label": "回放窗口(自然日)", "adv": True,

             "help": "策略从 `initialize` 开始回放这段窗口，最后取**最后一个交易日**"

                     "的调仓作为结论。窗口太短会让依赖长周期均线/财务数据的策略失真。"},

            {"key": "min_bars", "t": "int", "d": 250, "lo": 30, "hi": 2000,

             "label": "最少日K根数", "adv": True,

             "help": "少于这个数的标的直接判 `insufficient_data`，不硬跑。"},

            {"key": "cash", "t": "float", "d": 1000000.0, "lo": 10000, "hi": 100000000,

             "label": "回放初始资金(元)", "adv": True,

             "help": "只影响**回放**的仓位规模与整手取整，"

                     "**不影响**最终折算 —— 结论按实际成交权重折到你的账户。"},

            {"key": "timeout", "t": "int", "d": 600, "lo": 60, "hi": 3600,

             "label": "单策略沙箱超时(秒)", "adv": True,

             "help": "实测 486 天窗口约 384 秒（含上传）。小于 300 会频繁超时。"},

            {"key": "max_stale_days", "t": "int", "d": 45, "lo": 1, "hi": 365,

             "label": "行情滞后上限(天)", "adv": True,

             "help": "切片数据的最后交易日距今超过这个天数就判 `data_stale` 不跑 —— "

                     "在陈旧价上算出来的调仓没有参考价值。"},

            {"key": "run_time", "t": "time", "d": "15:30",

             "label": "每天几点跑",

             "help": "收盘后。当天已跑过会自动跳过；周末不跑。"},

            {"key": "interval_minutes", "t": "int", "d": 1440, "lo": 10, "hi": 10080,

             "label": "线程检查周期(分钟)", "adv": True,

             "help": "**不是**运行周期 —— 真正跑不跑由「到点 + 今天跑过没有」决定。"

                     "这里只决定线程多久醒来看一次。"},

        ],

    },

    # ===================================================================

    # 挖新股：全市场发现（2026-09-29）

    # ===================================================================

    "discover": {

        "label": "🔭 挖新股（全市场发现）",

        "help": "系统的新闻是按自选股关键词抓的，所以**永远发现不了新股票** —— "

                "实测 sa_news 里出现过的代码 100% 都在自选股里。这个模块换一条路："

                "建一份全市场「公司全称→代码」名册（5638 只，东方财富数据中心报表，"

                "12 个请求 15 秒，一天刷一次），再扫公众号/B站/微博/X 的正文，"

                "用**交易所登记的公司全称**做最长匹配，把提到的新公司解析成代码。"

                "全市场只有 1 个两字名，匹配歧义天然极低 —— 这跟之前社媒概念层"

                "手写静态词表（「创新药」误命中蓝色光标）是两回事。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用自动挖掘",

             "help": "关掉后只能手动点「立即挖掘」。名册仍会按下面的间隔刷新。"},

            {"key": "interval_minutes", "t": "int", "d": 60, "lo": 5, "hi": 1440,

             "label": "挖掘周期(分钟)",

             "help": "跑一轮挖掘的间隔。挖掘本身很轻（只读本地表 + 一批行情），"

                     "名册刷新才是重的，而它由下面那个独立间隔控制，不会每次都拉。"},

            {"key": "roster_refresh_hours", "t": "int", "d": 20, "lo": 1, "hi": 240,

             "label": "名册刷新间隔(小时)",

             "help": "名册一天只需刷新一次（新增上市/退市都很慢）。每次刷新 12 个请求，"

                     "不必更频繁 —— 这个接口有风控，实测连续请求会被封。"},

            {"key": "hours", "t": "int", "d": 72, "lo": 6, "hi": 720,

             "label": "回看窗口(小时)",

             "help": "只扫最近多少小时的社媒/正文。社媒热度衰减快，"

                     "拉太长会把旧消息算成新发现。"},

            {"key": "fresh_days", "t": "int", "d": 20, "lo": 0, "hi": 365,

             "label": "新股判定(上市≤N天)",

             "help": "上市不满 N 天的算「新股」，加权最高 —— 新股天然关注度高。"

                     "判定靠名册里的**上市日期**，不是东财那个 N 前缀（后者只标首日）。"},

            {"key": "sub_new_days", "t": "int", "d": 90, "lo": 0, "hi": 720,

             "label": "次新股判定(上市≤N天)",

             "help": "新股之后的宽限窗口。次新股通常已历一轮炒作与回归，是另一类机会。"},

            {"key": "auto_add", "t": "bool", "d": True,

             "label": "高置信自动加自选",

             "help": "满足**全部**门槛的候选自动进自选股。自选股直接进 LLM 决策"

                     "上下文和模拟盘，所以门槛有两条硬条件：分数达标 + **至少 2 个"

                     "独立来源**都提到（单源高分往往只是某个人的观点）。"},

            {"key": "auto_add_score", "t": "float", "d": 12, "lo": 0, "hi": 60,

             "step": 0.5, "label": "自动加自选分数线", "adv": True,

             "help": "候选得分低于此值即使多源交叉也不自动加。手动翻候选池时"

                     "可以先看这条线以上的那批。"},

            {"key": "auto_add_min_sources", "t": "int", "d": 2, "lo": 1, "hi": 6,

             "label": "自动加最少来源数", "adv": True,

             "help": "硬条件，不能用高分覆盖。建议不低于 2 —— 只有 1 个来源时"

                     "无法区分「市场共识」和「某个人的观点」。"},

            {"key": "auto_add_note", "t": "str", "d": "自动挖掘",

             "label": "自动加入的备注", "adv": True,

             "help": "写进自选股 note，方便日后回溯当初为什么加。"},

            {"key": "new_days", "t": "int", "d": 30, "lo": 1, "hi": 365,

             "label": "候选池保留天数", "adv": True,

             "help": "超过这么多天没再被提到的候选不再显示，避免池子越积越脏。"},

            {"key": "only_sources", "t": "str", "d": "",

             "label": "只用这些来源(逗号分隔)", "adv": True,

             "help": "留空=全开。可填 mp,bili,wb,x 限定扫描范围省时间。"},

        ],

    },

    # ---------------- 新闻 ----------------

    "news": {

        "label": "📰 新闻抓取",

        "help": "多渠道免费抓取。每渠道可单独开关并设请求间隔（防反爬）。",

        "fields": [

            {"key": "fetch_interval_minutes", "t": "int", "d": 30, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭自动抓取"},

            {"key": "items_per_query", "t": "int", "d": 10, "lo": 1, "hi": 50,

             "label": "每查询取条数", "help": "每只股票每个渠道取多少条"},

            {"key": "keywords_extra", "t": "list", "d": [],

             "label": "全局追加搜索词", "help": "逗号分隔，对所有自选股生效"},

            {"key": "channels.eastmoney.enabled", "t": "bool", "d": True,

             "label": "东财 启用", "help": "个股公告 + 资讯搜索，最快最稳"},

            {"key": "channels.eastmoney.min_interval", "t": "float", "d": 1.0,

             "lo": 0, "hi": 60, "label": "东财 请求间隔(秒)"},

            {"key": "channels.ak_em.enabled", "t": "bool", "d": True,

             "label": "东财个股新闻(akshare) 启用",

             "help": "唯一带真实发布时间的逐股渠道；首次调用含 akshare import 开销约 9s"},

            {"key": "channels.ak_em.min_interval", "t": "float", "d": 1.5,

             "lo": 0, "hi": 60, "label": "东财个股新闻 请求间隔(秒)"},

            {"key": "channels.baidu.enabled", "t": "bool", "d": True,

             "label": "百度 启用",

             "help": "新闻垂直搜索；代码内强制用 iPhone UA，桌面 UA 会被 WAF 跳验证码"},

            {"key": "channels.baidu.min_interval", "t": "float", "d": 5.0,

             "lo": 0, "hi": 60, "label": "百度 请求间隔(秒)",

             "help": "3s 时实测 36 只票一轮就触发分阶段封禁"},

            {"key": "channels.sina.enabled", "t": "bool", "d": True,

             "label": "新浪 启用"},

            {"key": "channels.sina.min_interval", "t": "float", "d": 2.0,

             "lo": 0, "hi": 60, "label": "新浪 请求间隔(秒)"},

            {"key": "channels.bing.enabled", "t": "bool", "d": False,

             "label": "必应 启用",

             "help": "实测入库全是官网/行情页噪声（230 条无一新闻），默认关闭；"

                     "要重新评估先开启并检查入库内容"},

            {"key": "channels.bing.min_interval", "t": "float", "d": 3.0,

             "lo": 0, "hi": 60, "label": "必应 请求间隔(秒)"},

            {"key": "channels.searxng.enabled", "t": "bool", "d": False,

             "label": "SearXNG 启用", "help": "需同时填 URL；实测唯一能出真新闻的搜索兜底"},

            {"key": "channels.searxng.url", "t": "str", "d": "",

             "label": "SearXNG 地址", "help": "留空=关闭。只绑 127.0.0.1，别暴露公网"},

            {"key": "channels.searxng.min_interval", "t": "float", "d": 2.0,

             "lo": 0, "hi": 60, "label": "SearXNG 请求间隔(秒)"},

            {"key": "channels.searxng.timeout", "t": "int", "d": 25, "lo": 5, "hi": 120,

             "label": "SearXNG 超时(秒)"},

            {"key": "channels.duckduckgo.enabled", "t": "bool", "d": False,

             "label": "DDG 启用",

             "help": "2026-09-23 起本机与 101 均超时，默认关闭；保留仅为将来网络变化"},

            {"key": "channels.duckduckgo.min_interval", "t": "float", "d": 5.0,

             "lo": 0, "hi": 60, "label": "DDG 请求间隔(秒)"},

            {"key": "channels.duckduckgo.timeout", "t": "int", "d": 8, "lo": 5, "hi": 120,

             "label": "DDG 超时(秒)", "help": "原为 30s，死源每只票白等满超时"},

            # 雪球：唯一能拿到「自愿锁仓/解禁」这类只存在于论坛的信息的渠道。

            # 两条路：① 真浏览器桥（拿真实发帖时间）② SearXNG site: 兜底。

            {"key": "channels.xueqiu.enabled", "t": "bool", "d": True,

             "label": "雪球 启用",

             "help": "解禁/锁仓讨论只在雪球上（实测东财/百度/新浪/SearXNG 搜「MiniMax+解禁」全 0 命中）"},

            {"key": "channels.xueqiu.min_interval", "t": "float", "d": 3.0,

             "lo": 0, "hi": 60, "label": "雪球 请求间隔(秒)"},

            {"key": "channels.xueqiu.timeout", "t": "int", "d": 40, "lo": 5, "hi": 120,

             "label": "雪球 超时(秒)", "help": "只作用于 SearXNG 兜底那条路；桥的超时在 bridge.timeout"},

            {"key": "channels.xueqiu.url", "t": "str", "d": "",

             "label": "雪球兜底用的 SearXNG 地址",

             "help": "留空 = 复用 channels.searxng.url；两个都空则该渠道不工作"},

            {"key": "channels.xueqiu.keywords", "t": "str", "d": "解禁 禁售 锁定 锁仓",

             "label": "雪球事件词(空格分隔)",

             "help": "每只票按这些词各问一次；这类帖子描述的是**当前仍生效的约束**，"

                     "所以入库窗口放宽到 180 天（仍必须有真实发布时间，绝不用抓取时间兜底）"},

            {"key": "channels.xueqiu.max_keywords", "t": "int", "d": 2, "lo": 1, "hi": 6,

             "label": "雪球 每票最多问几个词",

             "help": "直接决定请求量 = 风控预算（43 只 × 2 词 = 86 组/轮）"},

            {"key": "channels.xueqiu.time_range", "t": "str", "d": "month",

             "label": "雪球兜底路的 SearXNG 时间窗", "adv": True,

             "help": "⚠️ 不能删：yandex 只有在按时间过滤时才回填 publishedDate，"

                     "留空实测 0/6 有日期，而无发布时间的条目会被入库层全部丢弃（渠道静默 0 产出）"},

            {"key": "channels.xueqiu.bridge.enabled", "t": "bool", "d": True,

             "label": "雪球·浏览器桥 启用", "adv": True,

             "help": "桥 = 真 Chromium 执行 JS，能过雪球的阿里云 WAF（普通 HTTP 只拿到挑战页）。"

                     "关掉则只剩 SearXNG 兜底 = 只有被索引过的帖子"},

            {"key": "channels.xueqiu.bridge.base_url", "t": "str",

             "d": "http://127.0.0.1:10086",

             "label": "雪球桥地址", "adv": True,

             "help": "⚠️ 顺序是**实测**出来的：本机（住宅 IP）实测拿到 6 条真数据含当天帖子；"

                     "101（机房 IP）密集请求后被弹 check.xueqiu.com/captcha，需人工过一次验证页才能恢复。"

                     "本项目**没有也不实现**任何绕过验证码/反检测的逻辑"},

            {"key": "channels.xueqiu.bridge.fallback_url", "t": "str", "d": "",

             "label": "雪球桥备用地址", "adv": True,

             "help": "留空 = 不用备用端点。填 101 的地址要预期它更容易吃风控"},

            {"key": "channels.xueqiu.bridge.pace_ms", "t": "int", "d": 800,

             "lo": 0, "hi": 5000, "label": "雪球桥 每次请求间隔(毫秒)", "adv": True,

             "help": "🔴 这是**风控预算**不是性能参数。250ms 实测当天下午就被弹验证码"},

            {"key": "channels.xueqiu.bridge.cache_ttl", "t": "int", "d": 10800,

             "lo": 300, "hi": 86400, "label": "雪球桥 结果缓存(秒)", "adv": True,

             "help": "同一 (股票, 词) 在 TTL 内只问一次。30 分钟 TTL 实测一天 ~4000 组请求 → 打爆风控"},

            {"key": "health_fail_threshold", "t": "int", "d": 3, "lo": 1, "hi": 20,

             "label": "渠道冷却阈值(次)",

             "help": "连续失败几次后跳过该渠道；0 条结果不算失败"},

            {"key": "health_cooldown_minutes", "t": "int", "d": 30, "lo": 1, "hi": 1440,

             "label": "渠道冷却时长(分钟)"},

        ],

    },

    # ---------------- 社媒抓取 ----------------

    "bili": {

        "label": "📺 B站动态",

        "help": "调 MediaCrawler 抓 UP 主动态+评论。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭"},

            {"key": "fetch_timeout_minutes", "t": "int", "d": 10, "lo": 1, "hi": 120,

             "label": "单轮爬取超时(分钟)", "adv": True,

             "help": "到点会杀掉整棵进程树；盘上已写的数据仍会入库"},

        ],

    },

    "wb": {

        "label": "🔥 微博",

        "help": "调 MediaCrawler 抓博主微博。微博风控较严，周期别设太短。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 60, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭；风控严，建议 ≥60"},

            {"key": "fetch_timeout_minutes", "t": "int", "d": 15, "lo": 1, "hi": 120,

             "label": "单轮爬取超时(分钟)", "adv": True},

        ],

    },

    "xhs": {

        "label": "📕 小红书舆情",

        "help": "基于 xiaohongshu-mcp REST API 抓取关键词（含自选股名）的笔记+评论，"

                "匹配到自选的推进新闻流。需先启动 xiaohongshu-mcp 服务（默认 127.0.0.1:18060）。"

                "小红书风控严，周期别设太短；首次使用先扫码登录。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 120, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭；风控严，建议 ≥120"},

            {"key": "fetch_timeout_minutes", "t": "int", "d": 12, "lo": 1, "hi": 120,

             "label": "单轮爬取超时(分钟)", "adv": True},

            {"key": "max_notes_per_keyword", "t": "int", "d": 40, "lo": 20, "hi": 200,

             "label": "单词条最多笔记数", "adv": True},

            {"key": "max_comments_per_note", "t": "int", "d": 50, "lo": 1, "hi": 200,

             "label": "每篇最多评论数", "adv": True},

            {"key": "load_all_comments", "t": "bool", "d": True, "label": "尽量加载全部评论",

             "help": "开启后 mcp 会翻页/展开更多回复，直到达到 max_comments_per_note"},

            {"key": "use_watchlist", "t": "bool", "d": True, "label": "关键词包含自选股名",

             "help": "开启后每轮把自选股名并入搜索词（单轮关键词上限 12 个）"},

            {"key": "mcp_url", "t": "url", "d": "", "label": "mcp 服务地址",

             "help": "xiaohongshu-mcp REST API 地址（如 http://127.0.0.1:18060）。"

                     "留空则用环境变量 XHS_MCP_URL，默认 http://127.0.0.1:18060"},

            {"key": "keywords", "t": "list", "d": [], "label": "额外抓取词",

             "help": "逗号分隔。与自选股名合并去重后取前 12 个（自定义词在前，自选股名按名称排序补足）"},

        ],

    },

    # ---------------- 公众号 ----------------

    "mp": {

        "label": "📰 公众号（拉 WeRSS 的 RSS）",

        "help": "本项目**不爬**微信，只拉上游 WeRSS 服务的 RSS 产物。服务独立部署，"

                "见仓库 mp-service/ 目录。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 0, "hi": 1440,

             "label": "拉取周期(分钟)", "help": "0 = 关闭"},

            {"key": "notify_new", "t": "bool", "d": True, "label": "新文章推微信"},

            {"key": "base_url", "t": "url", "d": "", "label": "WeRSS 服务地址",

             "help": "远程实例填 http://<服务器IP>:8001。配一次，网页添加订阅源时自动带入"},

            {"key": "auth", "t": "password", "d": "", "secret": True,

             "label": "Authorization 头",

             "help": "远程加了反代鉴权时填，原样放进请求头：Basic <base64> / Bearer <token>。"

                     "**token 在服务器的反代配置里，不在 WeRSS 里**，取法："

                     "ssh 上服务器后 `grep -A3 'location /rss' /etc/nginx/conf.d/werss.conf`，"

                     "把 `Bearer xxxx` 整串粘进来（含前缀和空格）。"

                     "不填的后果很安静：该段所有源全部 401「RSS requires token」，"

                     "而 WeRSS 那边文章照常在产出 —— 看着像源坏了，其实是没带钥匙"},

            {"key": "use_fresh", "t": "bool", "d": False, "label": "走 /fresh 强制上游更新",

             "help": "开启后能让 WeRSS 真正去微信抓一轮，从而拿到文章正文"

                     "（吃缓存时新文章常常只有标题、没正文）。"

                     "已与下面的限频参数解耦：读缓存照常按 interval_minutes 高频跑，"

                     "只有「催微信抓」这一步受 fresh_interval_minutes 限制，"

                     "所以开着也不会高频催。逐个订阅源可覆盖此项"},

            {"key": "fresh_interval_minutes", "t": "int", "d": 180, "lo": 30, "hi": 1440,

             "label": "催抓微信的最小间隔(分)", "adv": True,

             "help": "上一次催 WeRSS 抓微信后，至少隔这么久才允许再催。"

                     "180 = 每天最多 8 次/源。调小换更快的新鲜度，代价是风控风险"

                     "（上游明确提示「添加订阅频率过高容易被封控」）"},

            {"key": "fresh_jitter_minutes", "t": "int", "d": 30, "lo": 0, "hi": 240,

             "label": "催抓抖动(分)", "adv": True,

             "help": "在阈值附近随机浮动，避免固定节奏被识别成机器人。0=关闭"},

            {"key": "fresh_backoff_rounds", "t": "int", "d": 3, "lo": 0, "hi": 20,

             "label": "空闲退避轮数", "adv": True,

             "help": "连续这么多轮没抓到新文章，就把催抓间隔翻倍（上限 8 倍，"

                     "即最长约一天一次）；一旦有新文章立刻恢复原频率。"

                     "这是省配额的关键 —— 没更新就别去催。0=不退避"},

            {"key": "max_items", "t": "int", "d": 50, "lo": 1, "hi": 100,

             "label": "每源每轮取条数", "adv": True},

            {"key": "keep_days", "t": "int", "d": 120, "lo": 1, "hi": 3650,

             "label": "文章保留天数", "adv": True},

            {"key": "timeout", "t": "int", "d": 25, "lo": 3, "hi": 300,

             "label": "HTTP 超时(秒)", "adv": True},

            {"key": "export.recrawl", "t": "bool", "d": True,

             "label": "导出时补抓空正文",

             "help": "勾选的文章若库里没正文，导出前回微信原文页重抓并补存。"

                     "关掉则空正文一律跳过（不跳过整次导出）"},

            {"key": "export.retries", "t": "int", "d": 3, "lo": 1, "hi": 8,

             "label": "单篇最多尝试次数", "adv": True,

             "help": "含首次。失败会退避重试；仍取不到就跳过该篇并在导出说明里列出原因"},

            {"key": "export.workers", "t": "int", "d": 4, "lo": 1, "hi": 8,

             "label": "补抓并发数", "adv": True,

             "help": "别调高：并发越高越容易被微信风控（403/验证页）。"

                     "4 是实测稳定值"},

        ],

    },

    # ---------------- X ----------------

    "x": {

        "label": "🐦 X(Twitter) 指定用户发言",

        "help": "用 twscrape（需 pip install \"twscrape[curl]\"）。Nitter/snscrape/Twint "

                "均已失效。账号 cookie 在「🐦 X」页粘贴。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭；未配 cookie 时本项自动跳过"},

            {"key": "notify_new", "t": "bool", "d": True, "label": "新推文推微信"},

            {"key": "include_retweets", "t": "bool", "d": False, "label": "收录转发",

             "help": "默认关，噪音大"},

            {"key": "max_tweets", "t": "int", "d": 40, "lo": 1, "hi": 200,

             "label": "每人每轮取条数", "adv": True},

            {"key": "keep_days", "t": "int", "d": 90, "lo": 1, "hi": 3650,

             "label": "推文保留天数", "adv": True},

            {"key": "wait_timeout", "t": "int", "d": 25, "lo": 1, "hi": 300,

             "label": "等空闲账号秒数", "adv": True,

             "help": "账号池全被限流时最多等多久"},

            {"key": "max_text", "t": "int", "d": 2000, "lo": 100, "hi": 20000,

             "label": "正文入库截断长度", "adv": True},

        ],

    },

    # ---------------- 模型发布监控（多主体，只抓新模型发布痕迹） ----------------

    "model_watch": {

        "label": "🧠 模型发布监控（全局）",

        "help": "「新模型发布痕迹」→ sa_news：①模型仓新 release ②新仓库上线（前兆）"

                "③HuggingFace 新模型上传（量化变体按 base 去重）。主体在 zai/minimax "

                "两个段里配（org/pattern/code），见 model_watch.py。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 60, "lo": 0, "hi": 1440,

             "label": "轮询周期(分钟)", "help": "0 = 关闭"},

            {"key": "notify_new", "t": "bool", "d": True, "label": "新痕迹推微信",

             "help": "过滤后剩下的都是高信号（新模型发布/前兆），默认推"},

            {"key": "per_source_limit", "t": "int", "d": 8, "lo": 1, "hi": 30,

             "label": "每源单轮取条数", "adv": True},

            {"key": "proxy", "t": "url", "d": "http://127.0.0.1:6478",

             "label": "直连失败时的代理", "adv": True,

             "help": "HF 本机直连超时 → 自动走此代理重试一次；代理不常驻，只做回退"},

            {"key": "github_bridge", "t": "str", "d": "auto", "label": "GitHub 403 救援通道",

             "help": "auto=403 时经 webbridge 用浏览器登录态抓 releases.atom；"

                     "always=全程走桥（不吃 API 配额）；off=不用桥"},

        ],

    },

    "zai": {

        "label": "🤖 主体：智谱（zai-org）",

        "help": "痕迹落到 code 对应的股票决策上下文。pattern 匹配 basename；"

                "exclude 排除工具仓（ZCode 靠 pattern 不匹配已排除）。",

        "fields": [

            {"key": "github_org", "t": "str", "d": "zai-org", "label": "GitHub org",

             "help": "org 仓库发现 + 各模型仓 release（免鉴权 60 次/时）"},

            {"key": "hf_author", "t": "str", "d": "zai-org", "label": "HuggingFace 作者",

             "help": "一次调用覆盖该作者全部模型上传"},

            {"key": "model_name_re", "t": "str", "d": "GLM[-_A-Za-z0-9.]*",

             "label": "模型命名 pattern", "help": "匹配 basename，大小写不敏感；"

             "ZCode 等工具仓不匹配就不收"},

            {"key": "exclude_re", "t": "str", "d": "", "label": "排除 pattern",

             "help": "include 命中但 exclude 也命中 → 排除（MiniMax 主体用它排工具仓）"},

            {"key": "code", "t": "str", "d": "02513", "label": "关联股票代码",

             "help": "新闻落到哪只票的决策上下文（_paper_news_rows 按 code 关联）"},

        ],

    },

    "minimax": {

        "label": "🎲 主体：MiniMax（MiniMax-AI）",

        "help": "痕迹落到 00100 的决策上下文。MiniMax-Code-* 等工具仓靠 exclude 排除。",

        "fields": [

            {"key": "github_org", "t": "str", "d": "MiniMax-AI", "label": "GitHub org"},

            {"key": "hf_author", "t": "str", "d": "MiniMaxAI", "label": "HuggingFace 作者"},

            {"key": "model_name_re", "t": "str", "d": "MiniMax[-_A-Za-z0-9.]*",

             "label": "模型命名 pattern"},

            {"key": "exclude_re", "t": "str", "d": "MiniMax-Code[-_A-Za-z0-9.]*",

             "label": "排除 pattern",

             "help": "MiniMax-Code-* 是 agent 工具仓，release 不算模型发布痕迹"},

            {"key": "code", "t": "str", "d": "00100", "label": "关联股票代码"},

        ],

    },

    # ---------------- 币圈 ----------------

    "crypto": {

        "label": "🪙 币圈 24h（gate.io 股票永续）",

        "help": "欧易 OKX 本机直连不通，此为平替源。白名单在「自选行情」页加。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 15, "lo": 0, "hi": 1440,

             "label": "抓价周期(分钟)", "help": "0 = 关闭"},

            {"key": "alert_threshold_pct", "t": "float", "d": 3, "lo": 0, "hi": 100,

             "label": "24h 异动阈值(%)", "help": "超此值推微信"},

            {"key": "alert_cooldown_hours", "t": "int", "d": 6, "lo": 1, "hi": 720,

             "label": "同向推送冷却(小时)"},

            {"key": "link_enabled", "t": "bool", "d": True,

             "label": "计算「币↔股」关联"},

            {"key": "link_refresh_hours", "t": "int", "d": 6, "lo": 0, "hi": 720,

             "label": "关联重算周期(小时)", "help": "0 = 关闭；与抓价周期解耦"},

            {"key": "link_lookback_days", "t": "int", "d": 45, "lo": 10, "hi": 500,

             "label": "关联回看天数", "adv": True,

             "help": "两侧各取多少根日K。样本受合约上市时长限制，短合约取不满"},

            {"key": "link_min_overlap", "t": "int", "d": 9, "lo": 3, "hi": 200,

             "label": "最少重叠交易日", "adv": True,

             "help": "低于此值不算相关系数（保证收益样本 ≥ 8）"},

            {"key": "link_alert_dev_pct", "t": "float", "d": 5, "lo": 0, "hi": 100,

             "label": "比价偏离告警(%)", "help": "0 = 关闭。偏离中位比价超此值推微信"},

            {"key": "link_alert_cooldown_hours", "t": "int", "d": 12, "lo": 1, "hi": 720,

             "label": "比价告警冷却(小时)", "adv": True},

        ],

    },

    # ---------------- 国际期货 / 汇率 ----------------

    "futures": {

        "label": "🛢 国际期货（金/银/油/气/铜）",

        "help": "akshare 国际商品实时报价（黄金/白银/WTI/布伦特/天然气/铜）。"

                "日盘夜盘连续交易，按固定周期抓取；报价同时注入模拟盘决策上下文。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 15, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭抓取（页面「强制刷新」仍可用）"},

            {"key": "alert_threshold_pct", "t": "float", "d": 3, "lo": 0, "hi": 100,

             "label": "异动阈值(%)", "adv": True,

             "help": "预留项：当前只入库与注入，不推异动告警"},

            {"key": "alert_cooldown_hours", "t": "int", "d": 6, "lo": 1, "hi": 720,

             "label": "同向推送冷却(小时)", "adv": True, "help": "同上，预留"},

        ],

    },

    "fx": {

        "label": "💱 汇率（新浪外汇）",

        "help": "新浪 hq.sinajs.cn 批量报价：在岸/离岸人民币、日元、欧元、港币、英镑。"

                "时间列是真实报价时间；报价同时注入模拟盘决策上下文。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 15, "lo": 0, "hi": 1440,

             "label": "抓取周期(分钟)", "help": "0 = 关闭抓取（页面「强制刷新」仍可用）"},

        ],

    },

    # ---------------- 市场温度 ----------------

    "market_temperature": {

        "label": "🌡 市场温度计（PE 十年分位数）",

        "help": "37 个 A 股 + 7 个港股标的的 PE(TTM) 在近 10 年历史中的分位数 ×100，"

                "等权平均成「市场温度」。采样走申万月报 + 中证日线，落盘在 "

                "data/market_temperature/。它是仓位约束参考，不是点位预测。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 720, "lo": 0, "hi": 10080,

             "label": "采样刷新周期(分钟)",

             "help": "0 = 关闭定时采样（页面「刷新数据」仍可用）"},

            {"key": "max_chars", "t": "int", "d": 1200, "lo": 300, "hi": 4000,

             "label": "注入块字数上限", "adv": True,

             "help": "注入决策上下文时的字符上限，超出截断并标注"},

        ],

    },

    # ---------------- 财报事件避险预案 ----------------

    "event_risk": {

        "label": "📊 财报事件避险预案",

        "help": "持仓股预约披露日前后自动生成条件式预案：披露前冻结市场预期 / "

                "估值隐含利润要求 / 同行对比 / 预告缺口，给出 if / else if / else "

                "分支；披露后拿实际值匹配分支并给离场建议。**只给建议、绝不下单**。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 0, "hi": 1440,

             "label": "检查周期(分钟)",

             "help": "0 = 不走定时（页面「📋 预案」仍可手动生成）"},

            {"key": "pre_days", "t": "int", "d": 7, "lo": 1, "hi": 60,

             "label": "提前多少天开始推预案",

             "help": "预约披露日在这个窗口内就生成并推送披露前预案"},

            {"key": "post_days", "t": "int", "d": 10, "lo": 1, "hi": 60,

             "label": "披露后跟踪多少天",

             "help": "实际值出来后在窗口内持续核对分支（正式报表常晚于预约日）"},

            {"key": "refresh_hours", "t": "int", "d": 12, "lo": 1, "hi": 168,

             "label": "预案重算周期(小时)", "adv": True,

             "help": "预案落盘后超过这个时长才重算（首次冷启动取数实测约 4 分钟，"

                     "不要调太小）"},

        ],

    },

    # ---------------- 板块 ----------------

    "sector": {

        "label": "🔄 板块轮动",

        "help": "东财口径全市场板块（行业+概念+地域）。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "data_service_url", "t": "url", "d": "", "adv": True,

             "label": "板块数据服务地址",

             "help": "板块/异动数据走 101 的 data_service（不是东财直连）。"
                     "留空 = 回落宿主页 8080（**容器内根本不通**）—— "
                     "2026-12-28 实测：回落会让板块页全挂，所以生产必须填对"},

            {"key": "interval_minutes", "t": "int", "d": 5, "lo": 0, "hi": 1440,

             "label": "盘中采样周期(分钟)", "help": "0 = 关闭盘中监控"},

            {"key": "alert_notify", "t": "bool", "d": True,

             "label": "盘中异动推微信",

             "help": "急拉/涨停骤增预警。盘后轮动预警不受此开关控制"},

        ],

    },

    # ---------------- 宏观 / 新股 ----------------

    "macro": {

        "label": "📉 宏观利率 / 新股排期",

        "help": "美债收益率（akshare，一次给中美 2/5/10/30Y + 期限利差）与 "

                "A/H 新股上市日历。两者的数据都是**按交易日/排期**更新，"

                "不是实时行情。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用美债收益率",

             "help": "每个交易日同步一次；10Y 日变动超阈值推微信"},

            {"key": "alert_threshold_bp", "t": "float", "d": 5.0, "lo": 0.5, "hi": 50,

             "label": "10Y异动阈值(bp)",

             "help": "单日变动绝对值超过它就提醒。5bp 已能引起风格切换，"

                     "非农/FOMC 当天会连跳，有 12 小时同向冷却"},

            {"key": "alert_cooldown_hours", "t": "int", "d": 12, "lo": 1, "hi": 72,

             "label": "异动冷却(小时)"},

            {"key": "global_enabled", "t": "bool", "d": True,

             "label": "启用全球利率(FRED)",

             "help": "美/中/日/德/英/韩 10Y + 美债 2Y：美国日频（FRED DGS10/"

                     "DGS2），日德英韩是 OECD 月频（天然滞后约 1 个月，展示与"

                     "注入都带数据日）；中国 10Y 复用上面的中债源，不重复引入"},

            {"key": "ipo_enabled", "t": "bool", "d": True,

             "label": "启用新股排期",

             "help": "每天同步一次 A 股(东财全表)+ 港股(同花顺，覆盖较窄)"},

            {"key": "ipo_alert_lead_days", "t": "int", "d": 1, "lo": 0, "hi": 7,

             "label": "上市提醒提前(天)"},

            {"key": "ipo_quota_alert_enabled", "t": "bool", "d": True,

             "label": "启用打新额度提醒",

             "help": "按 20 个交易日**日均市值**算配号数，"

                     "在「还来得及补仓」的时间点提醒。"

                     "补仓只占窗口 1/20，所以提前量由算法倒推，不是固定天数"},

            {"key": "ipo_quota_lookahead_days", "t": "int", "d": 45, "lo": 10, "hi": 90,

             "label": "打新提醒前瞻(天)",

             "help": "看未来多少天内申购的新股。默认 45 而不是 30 —— "

                     "提前量本身就要 20+ 天，只看 30 天会漏掉"

                     "「该现在通知但申购日在 35 天后」的票"},

        ],

    },



    # ---------------- 核心宽基 ETF 资金流 ----------------

    "cash_baseline": {

        "label": "💰 现金/存款基准（机会成本）",

        "help": "决策的「无风险 baseline」：定存挂牌利率（**手工维护**，没有可靠"

                "在线源——东财那张是央行基准表，2015 年起冻结）+ 货基 7 日年化与 "

                "LPR（101 数据服务 /cash-baseline 自动同步）+ 中美 10Y（复用宏观"

                "利率表）。请按你实际存款银行的挂牌价更新下面的值。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用自动同步",

             "help": "从 101 /cash-baseline 拉货基 7 日年化中位数与 LPR，"

                     "失败沿用旧缓存不清空"},

            {"key": "sync_interval_hours", "t": "int", "d": 168, "lo": 24, "hi": 720,

             "label": "同步间隔(小时)",

             "help": "存款/LPR 是月级慢变量，默认一周一次足够"},

            {"key": "deposit_1y", "t": "float", "d": 0.95, "lo": 0, "hi": 10,

             "label": "1年期定存挂牌(%)",

             "help": "按你实际存款银行填写（默认=2026-11 大行挂牌 0.95%）；"

                     "超过 90 天没更新「更新日期」会在注入文本里提醒核对"},

            {"key": "deposit_3y", "t": "float", "d": 1.25, "lo": 0, "hi": 10,

             "label": "3年期定存挂牌(%)",

             "help": "同上（默认=2026-11 大行挂牌 1.25%）"},

            {"key": "deposit_updated", "t": "string", "d": "2026-11-08",

             "label": "挂牌价更新日期",

             "help": "YYYY-MM-DD；用于计算挂牌价是否过期（>90 天提示核对）"},

        ],

    },

    "etf_flows": {

        "label": "🏦 宽基 ETF 资金流",

        "help": "15 只国家队常买的宽基 ETF（沪深300/上证50/中证500/中证1000/"

                "科创50/创业板/科创创业/A500）的份额与净值。"

                "份额变化×净值 ≈ 净申赎估算（含套利/做市行为，不等于「国家队净买入」）。"

                "沪市按日可取历史；深市只有最新快照（数据日用净值匹配推断，常为 T-1）。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用采集",

             "help": "早间 09:00~11:00 补净值 + 盘后 16:15 起每 30 分钟拉当日份额，"

                     "当日最多 8 轮（份额发布时间不定，幂等回补）"},

            {"key": "backfill_days", "t": "int", "d": 30, "lo": 5, "hi": 120,

             "label": "回补窗口(交易日)", "adv": True,

             "help": "首次启用按日回补这些天的沪市份额；平时只增量拉缺失日期"},

        ],

    },



    # ---------------- 告警 / 日历 / 量能 / 提款 ----------------

    "alerts": {

        "label": "⚠️ 解禁/增发/减持告警",

        "help": "A 股口径（港股不适用），数据源东财",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "days", "t": "int", "d": 14, "lo": 1, "hi": 90,

             "label": "提前天数", "help": "解禁/增发窗口内的新事件推微信，同事件只推一次"},

            {"key": "reduce_enabled", "t": "bool", "d": True, "label": "启用减持提醒",

             "help": "预披露（提前预警）+ 高管实际减持。只看自选股里的 A 股"},

            {"key": "reduce_lookback_days", "t": "int", "d": 5, "lo": 1, "hi": 90,

             "label": "减持回看天数",

             "help": "往前看几天内的减持公告/明细。每天扫一轮，取 5~7 天即可覆盖长假"},

        ],

    },

    "calendar": {

        "label": "📅 财经日历提醒",

        "help": "非农/交割/四巫/LPR/FOMC 本地推算；国内外重大数据（中/美/欧/日白名单）公布时间、持仓及所属板块"

                "A股/美股龙头财报披露时间自动同步（百度经济日历 / 东财预约披露 / Nasdaq）；"

                "FOMC 内置 2026/2027 日程。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "sync_enabled", "t": "bool", "d": True, "label": "自动同步宏观数据排期",

             "help": "每日滚动扫描未来窗口，把国内外重大数据公布时间并入日历（白名单约 30 类；只读展示，不进数据库）"},

            {"key": "sync_days", "t": "int", "d": 60, "lo": 7, "hi": 180,

             "label": "同步窗口(天)", "help": "窗口越大请求越多（每天约等于窗口天数次轻量请求）"},

            {"key": "sync_interval_hours", "t": "int", "d": 24, "lo": 1, "hi": 168,

             "label": "同步间隔(小时)", "help": "宏观数据与财报排期共用这个间隔"},

            {"key": "earn_enabled", "t": "bool", "d": True, "label": "自动同步财报排期",

             "help": "跟踪「持仓 + 所属板块龙头 + 常备龙头清单」的财报披露时间。A股=东财预约披露表；"

                     "美股=Nasdaq 财报日历（约 7~8 周展望）；板块龙头由 LLM 映射并缓存（30 天/持仓变动才重建），常备龙头清单是常量、不依赖持仓"},

            {"key": "earn_days", "t": "int", "d": 60, "lo": 7, "hi": 180,

             "label": "财报窗口(天)", "help": "美股财报日历逐日扫描的前瞻天数；A股按最新报告期快照，不受此窗口影响"},

        ],

    },

    "volume": {

        "label": "📊 盘中大盘量能",

        "help": "三大指数量比（行情 f49）采样监控。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "interval_minutes", "t": "int", "d": 5, "lo": 0, "hi": 1440,

             "label": "采样周期(分钟)", "help": "0 = 关闭"},

            {"key": "notify", "t": "bool", "d": True,

             "label": "放量/缩量翻转推微信",

             "help": "连续两次采样确认才推；每天最多 4 条、同方向 45 分钟冷却"},

        ],

    },

    "withdrawal": {

        "label": "🏧 提款计划检查",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用",

             "help": "达标/临期里程碑推微信"},

        ],

    },

    # ---------------- 交易理由蒸馏（2026-12-15） ----------------

    "trade_reason": {

        "label": "🧠 交易理由蒸馏",

        "help": "把你**手写**的交易理由（微信里补的那些）连同配对后的已实现盈亏"

                "一起蒸馏，产出可复用的交易教训；只有你采纳的教训才会进入 agent "

                "的上下文。默认每天收盘后跑一次。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "每日自动蒸馏",

             "help": "关掉就不再自动跑（仍可在微信里说「蒸馏一下」手动触发）"},

            {"key": "distill_time", "t": "str", "d": "18:10",

             "label": "每天几点跑",

             "help": "HH:MM（收盘后跑，建议 15:57 盘后复盘之后）。"

                     "格式坏了会回落到 18:10。**同一天只跑一次**："

                     "容器重启不会重复跑，错过了点当天会补跑。"},

        ],

    },

    # ---------------- 价格监控 / 定时任务（2026-12-24） ----------------

    "price_watch": {

        "label": "🔔 价格监控（定时任务）",

        "help": "微信里问「能不能买」，机器人给的结论**带价格条件**时，会挂一个"

                "监控：到价了微信提醒你。**只提醒、绝不下单** —— 命中后系统只推一条"

                "提醒，买不买仍然由你决定。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用价格监控",

             "help": "关掉后不再检查条件（已挂的监控保留，但不会提醒）"},

            {"key": "interval_minutes", "t": "int", "d": 5, "lo": 1, "hi": 240,

             "label": "检查间隔(分钟)",

             "help": "每隔多久扫一轮行情。5 分钟足够灵敏，且不会把 101 行情接口打爆"},

            {"key": "expire_days", "t": "int", "d": 30, "lo": 1, "hi": 365,

             "label": "监控默认有效天数",

             "help": "超过这个天数自动作废。30 天足够覆盖绝大多数「等回调再买」"},

            {"key": "max_active", "t": "int", "d": 30, "lo": 1, "hi": 200,

             "label": "最多同时盯几只",

             "help": "防机器人重复挂一堆监控把提醒刷屏"},

            {"key": "max_quote_age_min", "t": "int", "d": 15, "lo": 0, "hi": 120,

             "label": "行情快照最长时间(分钟)",

             "help": "超过这个时间的快照**不拿来判定**（宁可不判，也不用旧价硬判 —— "

                     "误报会让人按不存在的信号下单）"},

        ],

    },

    # ---------------- 清仓接回监控（2026-12-27） ----------------

    "reentry_watch": {

        "label": "🔁 清仓接回监控",

        "help": "止损清空一只票后，系统自动立一条接回监控（**只提醒、绝不下单**）。"

                "触发条件（2026-12-27 用户改口径）：**实盘选股判「可考虑新建仓」**"

                "**且**分时确认止跌 —— 不是「跌到某个价就提醒」。"

                "接回位按**清仓当天的筹码分布**算，只作参考信息。"

                "2026-11 漏过一次：MiniMax 清仓后跌到 90.85 没人提醒，次日就反弹 +17%。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用清仓接回监控",

             "help": "关掉后清仓不再自动立接回监控（已有的保留，但不再检查）"},

            {"key": "auto_create", "t": "bool", "d": True,

             "label": "清仓自动立监控",

             "help": "卖出导致清仓时**立刻**建一条接回监控。"

                     "关掉后只能手动挂"},

            {"key": "interval_minutes", "t": "int", "d": 10, "lo": 1, "hi": 240,

             "label": "检查间隔(分钟)",

             "help": "每隔多久扫一轮。10 分钟：接回提醒是低频事件，不必太密"},

            {"key": "min_loss_cny", "t": "float", "d": 20000, "lo": 0, "hi": 1000000,

             "label": "亏损门槛(元)",

             "help": "已实现亏损达到这个数（人民币，港股按汇率折算）才进监控。"

                     "20000 = 亏 2 万。用户 2026-12-27 裁决（当晚由 5 万改成 2 万）；"

                     "这里改完立刻生效，不用重启。"},

            {"key": "expire_days", "t": "int", "d": 90, "lo": 1, "hi": 730,

             "label": "监控有效天数",

             "help": "清仓后 90 天内有效 —— 一只票从止损到反弹可能很久"},

            {"key": "max_active", "t": "int", "d": 20, "lo": 1, "hi": 100,

             "label": "最多同时盯几只",

             "help": "防提醒刷屏"},

            {"key": "max_quote_age_min", "t": "int", "d": 15, "lo": 0, "hi": 120,

             "label": "行情快照最长时间(分钟)",

             "help": "超过这个时间的快照**不拿来判定**（宁可不判，也不用旧价硬判）"},

            {"key": "cooldown_days", "t": "int", "d": 3, "lo": 0, "hi": 60,

             "label": "命中后冷却天数",

             "help": "提醒过一次后，几天内不再重复提醒同一只票。"

                     "机会会来也会走 —— 一次提醒就作废等于「只响一次」，"

                     "那正是用户抱怨的「错过就再也没人管」。"},            # ---- 超跌三维度（2026-12-27 用户口径）----

            {"key": "oversold_window_days", "t": "int", "d": 20, "lo": 5, "hi": 120,

             "label": "超跌比较窗口(交易日)",

             "help": "拿多少个交易日跟同行比、算回撤。20 = 约一个月"},

            {"key": "oversold_min_peers", "t": "int", "d": 5, "lo": 2, "hi": 50,

             "label": "同行最少样本数",

             "help": "同行样本少于这个数就**判不了**（不硬判）。样本太小没有统计意义"},

            {"key": "oversold_rel_ret", "t": "float", "d": -5.0, "lo": -50.0, "hi": 0.0,

             "label": "比同行多跌几个点算超跌",

             "help": "自己的窗口涨跌幅比同行中位数低这么多个百分点 ⇒ 算「比同行惨」"},

            {"key": "oversold_rank", "t": "float", "d": 25.0, "lo": 0.0, "hi": 100.0,

             "label": "同行跌幅排前百分之几算超跌",

             "help": "在同行横截面里，自己跌幅排进前 25% ⇒ 算「比同行惨」"},

            {"key": "oversold_dd", "t": "float", "d": -30.0, "lo": -90.0, "hi": 0.0,

             "label": "窗口回撤门槛(%)",

             "help": "现价比窗口内最高价低这么多 ⇒ 自身跌幅到位"},

            {"key": "oversold_vs_clear", "t": "float", "d": -15.0, "lo": -90.0, "hi": 0.0,

             "label": "比清仓价低百分之几算超跌",

             "help": "现价比你清仓价低这么多 ⇒ 自身跌幅到位"},

            {"key": "oversold_val_pct", "t": "float", "d": 30.0, "lo": 0.0, "hi": 100.0,

             "label": "估值分位门槛(%)",

             "help": "主估值指标（盈利股用PE、亏损股用PS）在自己历史或同行里"

                     "低于这个分位 ⇒ 算便宜。30 = 比八成历史都便宜"},

            {"key": "oversold_min_hist", "t": "int", "d": 30, "lo": 5, "hi": 500,

             "label": "估值历史至少多少天才算分位",

             "help": "样本太少的分位是噪音 —— 不到这个条数就明说「判不了」"},

            {"key": "oversold_max_stale_days", "t": "int", "d": 7, "lo": 1, "hi": 90,

             "label": "数据过期阈值(天)",

             "help": "价格序列停在这个天数之前 ⇒ 该维度标「判不了」，不当今天的结论"},

            {"key": "oversold_cycle_peak_pct", "t": "float", "d": 85.0,

             "lo": 50.0, "hi": 100.0,

             "label": "周期顶部否决阈值(%)",

             "help": "TTM 净利（A股=市值/PE，港股=EPS×股本）处于自身历史"

                     "这个分位以上 ⇒ 判为周期顶部：低估值是分母撑的，"

                     "同行相对/估值两维都不再算错杀证据 ⇒ 超跌不成立。"},



            # ---- 弱提醒档（2026-12-27 用户定调）----

            {"key": "weak_alert_enabled", "t": "bool", "d": True,

             "label": "启用弱提醒档",

             "help": "系统判「不建议买」，但**超跌 + 政策环境 + 止跌**都成立时，"

                     "也提示一次。文案会写明「系统不看好，这只是跌到位，你自己决定」。"},

            {"key": "policy_env_days", "t": "int", "d": 5, "lo": 1, "hi": 30,

             "label": "政策环境窗口(天)",

             "help": "统计最近多少天里全市场稳市/救市政策原文条数"},

            {"key": "policy_env_min", "t": "int", "d": 50, "lo": 1, "hi": 1000,

             "label": "政策环境条数门槛",

             "help": "近 N 日稳市政策原文到这个条数 ⇒ 算「政策环境成立」。"

                     "实测 2026-11-26 = 87 条、11-16 = 36 条"},

        ],

    },

    # ---------------- 每日总资产盘中极值（2026-12-17） ----------------

    "intraday_range": {

        "label": "📈 每日总资产盘中最高/最低",

        "help": "每天收盘后自动把当月逐日的『盘中最高/最低总资产』算出来落库。"

                "**不用等你去打开面板** —— 腾讯 1 分钟分时只保留最近 5 个交易日，"

                "没人打开的那天，过了窗口就再也算不出来。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "每日自动落库",

             "help": "关掉就只剩『打开面板时才算』，会漏掉没打开过的日子"},

            {"key": "capture_time", "t": "str", "d": "16:15",

             "label": "每天几点跑",

             "help": "HH:MM（港股 16:00 收，16:15 之后当天才是完整日）。"

                     "格式坏了会回落到 16:15。跑的是最近 5 个交易日，"

                     "所以容器某天没开也能补回来。"},

        ],

    },

    # ---------------- 模拟交易 ----------------

    "paper": {

        "label": "🧪 模拟交易",

        "help": "盘中**按固定节奏反复判断**（默认每 30 分钟一轮）→ 免 LLM 止损 → LLM 重新决策 "

                "→ 收盘后 5 交易日结算 → 反思沉淀。**会产生 LLM 费用**：每轮每只票 2 次调用，"

                "频率×自选股数就是每天的调用量。只想看止损就开「仅判持仓」。"

                "模拟成交遵守真实交易规则：A 股 T+1（当天买的当天不能卖）、港股与货币/债券/"

                "黄金/跨境 ETF 为 T+0、科创板买入最少 200 股（主板 100 股整手）。",

        "fields": [

            {"key": "rsi_inject", "t": "bool", "d": True, "label": "RSI 注入决策上下文",

             "help": "Wilder RSI(14) 状态行（超买/超卖仅参考状态）进 LLM 交易员上下文，"

                     "纯提示不下单（2026-11-16 用户要求做到 RSI）"},

            {"key": "enabled", "t": "bool", "d": True, "label": "启用",

             "help": "总开关。关掉后后台线程轮内直接跳过"},

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 1, "hi": 240,

             "label": "盘中判断间隔(分钟)",

             "help": "每隔多久判断一次。30=半点判断一次；5 分钟会很频繁（费用线性上涨），"

                     "且自选股多时单轮可能跑不完上一次"},

            {"key": "start_time", "t": "time", "d": "09:35", "label": "盘中开始判断",

             "help": "早于开盘 5 分钟，避开开盘剧烈波动那几分钟的假信号"},

            {"key": "end_time", "t": "time", "d": "14:40", "label": "盘中最后判断",

             "help": "留 20 分钟尾盘不再开新仓；收盘后的平仓交给结算流程"},

            {"key": "latest_trade_time", "t": "time", "d": "15:55",

             "label": "轮次最后允许成交时刻",

             "help": "粗闸，防止整个判断轮次在傍晚白跑。真正的闸门是**每只票自己的交易"

                     "时段**（A 股 15:00 收市、港股 16:00 收市），这个值只是上限，"

                     "取 15:55 是为了不挡掉港股 15:05~16:00 的正常交易。结算复盘不受此限"},

            {"key": "quote_max_age_min", "t": "int", "d": 0, "lo": 0, "hi": 120,

             "label": "行情快照最长时间(分钟)", "adv": True,

             "help": "0 = 不额外限制。只认「快照时间不是今天就拒绝成交」这条硬规则。"

                     "想更严可以设 15：盘中快照超过 15 分钟没更新也拒绝成交"},

            {"key": "stop_loss_max_pct", "t": "float", "d": 5, "lo": 1, "hi": 30,

             "label": "止损宽度上限(%)",

             "help": "LLM 定的止损线不得比这更宽。取「LLM 值」与「本值」的较小者，"

                     "所以只会把过宽的止损收紧，不会把过窄的放宽。防止它给个 -15% "

                     "这种形同虚设的止损"},

            {"key": "max_chase_pct20", "t": "float", "d": 20, "lo": 0, "hi": 200,

             "label": "禁止追高：20日涨幅上限(%)",

             "help": "近 20 日涨幅超过这个值就禁止新开仓（加仓不受限）。0=关闭。"

                     "高位票赔率差：向上空间被压缩，向下有获利盘兑现。"

                     "实证：溜溜梅 20 日涨 37.7% 时买入，隔夜即止损 8.98%"},

            {"key": "max_high_prox_pct", "t": "float", "d": 10, "lo": 0, "hi": 50,

             "label": "禁止追高：距高点回撤下限(%)",

             "help": "「近20日为涨」且「距20日高点回撤」小于此值时禁止新开仓。"

                     "两个条件缺一不可——只看回撤会把所有横盘股误杀"

                     "（实测第一版没加涨幅条件，14 只票误杀 10 只）。0=关闭"},

            {"key": "atr_stop_k", "t": "float", "d": 1.5, "lo": 0, "hi": 5,

             "label": "波动率止损系数 k",

             "help": "止损宽度 = k × ATR(14)，与「止损宽度上限」取较小者。0=关闭。"

                     "固定百分比止损对高波动个股等同随机数发生器：日均振幅 6% 的票，"

                     "一天内触及 5% 止损的概率约 18%"},

            {"key": "atr_stop_floor_pct", "t": "float", "d": 5, "lo": 0, "hi": 30,

             "label": "波动率止损下限(%)",

             "help": "ATR 止损不得窄于此值。防止低波动期 ATR 很小、止损被压得过窄，"

                     "然后波动率一扩张就必然被打掉"},

            # ---- 社媒信号（公众号 / B站 / 微博 / X）2026-09-29 ----

            # 这些源一直在抓、一直在推微信，但之前一条都没进过决策上下文，等于白抓。

            # 三层：① 直呼本股 ② 命中该股配置的概念词 ③ 全市场热度（主力信号，

            # 交由 LLM 自行判断题材能否映射到本股）。

            {"key": "social.enabled", "t": "bool", "d": True,

             "label": "启用社媒信号",

             "help": "把公众号/B站/微博/X 的近期内容注入 LLM 决策上下文。社媒非权威、"

                     "可被操纵，注入时会明确标注其证据等级低于公告与持牌媒体新闻"},

            {"key": "social.hours", "t": "int", "d": 48, "lo": 6, "hi": 336,

             "label": "社媒时间窗(小时)", "adv": True,

             "help": "只看最近多少小时的内容。社媒热度衰减快，48 小时足够；"

                     "拉太长会把旧消息当成新消息"},

            {"key": "social.hot_top", "t": "int", "d": 12, "lo": 0, "hi": 60,

             "label": "全市场热度条数", "adv": True,

             "help": "按互动量排序的热门内容条数。这是主力信号 —— 社媒讲的是板块"

                     "概念而非公司全名（实测按公司名匹配社媒内容命中率为 0%），"

                     "让 LLM 自己判断题材关联度比任何静态映射表都准"},

            {"key": "social.direct_top", "t": "int", "d": 6, "lo": 0, "hi": 30,

             "label": "直呼本股条数", "adv": True,

             "help": "内容里直接出现公司名或股票代码的条数，高可信"},

            {"key": "social.concept_top", "t": "int", "d": 6, "lo": 0, "hi": 30,

             "label": "概念匹配条数", "adv": True,

             "help": "命中该股 social_keys 的条数。**只在自选股里给该股填了 "

                     "social_keys 才有** —— 系统刻意不提供默认概念表，因为静态映射"

                     "会产生假阳性（「创新药」里的「创新」会匹配到蓝色光标、「涨停」"

                     "会把所有含该词的票都拉进来）"},

            {"key": "social.hot_min_eng", "t": "int", "d": 0, "lo": 0, "hi": 10000,

             "label": "热度榜最低互动量", "adv": True,

             "help": "低于这个互动量的不进入热度榜，0=不限。设 50~100 可滤掉大量冷清内容"},

            {"key": "social.snippet", "t": "int", "d": 160, "lo": 40, "hi": 800,

             "label": "每条正文截断(字)", "adv": True,

             "help": "每条社媒内容注入的正文长度"},

            # ---- 模拟盘策略对照（2026-09-29）----

            # 影子模式：策略触发只记「影子卖出」，不动持仓/现金，好让同一笔买入

            # 并行跑多套策略做对照。判定复用真实持仓的 app._eval_strategy。

            {"key": "strategy.auto_bind", "t": "bool", "d": True,

             "label": "新持仓自动挂策略",

             "help": "每轮扫描时，给还没绑过策略的持仓自动挂上全部策略。"

                     "建议开着——策略探索靠时间攒对照数据，手动点的话"

                     "基准成本永远是空的，对照会一直是「无基准」。"

                     "关掉则只跟踪你手动绑过的票"},

            {"key": "strategy.show_frozen", "t": "bool", "d": True,

             "label": "对照表显示已平仓票",

             "adv": True,

             "help": "模拟仓被 LLM 平掉后，策略会冻结影子仓继续跟踪（这样才能"

                     "对照「LLM 卖早了还是卖晚了」）。关掉则对照表只显示仍在持仓的票"},

            {"key": "strategy.scan_enabled", "t": "bool", "d": True,

             "label": "定时扫描策略",

             "help": "独立守护线程 sa_paper_strategy，每 scan_interval_minutes 扫一轮，"

                     "服务启动时立刻先扫一轮。刻意**不依赖** paper.enabled、交易时段"

                     "和 LLM：策略对照是用来探索的，LLM 挂了或你关掉模拟交易时，"

                     "它都该照常工作（原来挂在交易轮次里，LLM 一抛异常就不扫了）。"},

            {"key": "strategy.scan_interval_minutes", "t": "int", "d": 30,

             "lo": 5, "hi": 720, "label": "扫描间隔(分钟)",

             "help": "每轮约 6 秒（一次批量行情 + 一次库往返）。价格不变时幂等，"

                     "不会重复记影子卖出，也不会重复抬峰值，所以不必压得太短。"},

            # ---- 策略信号注入决策（2026-10-17 用户要求「策略参与决策」）----

            # 默认开（用户裁决）。注入两块：卖出策略对该股的近期触发（影子口径：

            # 策略对照只记录、未实际卖出）+ 该股选股来源（来自哪个聚宽策略、

            # 回测结论）。关掉后决策上下文逐字节还原。

            {"key": "strategy_inject.enabled", "t": "bool", "d": True,

             "label": "策略信号进决策",

             "help": "把两条策略信息注入 LLM 决策上下文：① 卖出策略对该股的近期"

                     "触发（影子口径：策略对照只记录、未实际卖出）② 该股选股来源"

                     "（来自哪个聚宽策略、回测结论）。2026-10-17 定：默认开；"

                     "关掉后决策上下文与改动前逐字节一致。「策略触发即卖出」不做。"},

            {"key": "strategy_inject.days", "t": "int", "d": 14, "lo": 1, "hi": 90,

             "label": "卖出信号回看(天)", "adv": True,

             "help": "只看最近多少天内触发的影子卖出信号"},

            {"key": "strategy_inject.max_items", "t": "int", "d": 3, "lo": 1, "hi": 10,

             "label": "信号最多条数", "adv": True,

             "help": "同一只票最多注入几条触发记录（按日期倒序取最近的）"},

            {"key": "strategy_inject.max_chars", "t": "int", "d": 1200, "lo": 300,

             "hi": 4000, "label": "信号块字数上限", "adv": True,

             "help": "整块注入文本的字符上限，超出截断并标注"},

            # ---- 宏观背景注入决策（2026-10-17）----

            # 默认关：它改的是决策上下文口径（AGENTS.md §0 的边界）。

            {"key": "macro_inject.enabled", "t": "bool", "d": False,

             "label": "宏观背景进决策",

             "help": "把两块背景注入 LLM 决策上下文：① 全球利率（美/中/日/德/英/韩"

                     "10Y，含美债 10Y-2Y 利差，月度序列带数据日与滞后警告）"

                     "② 核心宽基 ETF 资金流（份额变化×净值 ≈ 净申赎估算，"

                     "非「国家队净买入」）。默认关；关掉后上下文逐字节不变。"},

            {"key": "macro_inject.max_chars", "t": "int", "d": 1500, "lo": 300,

             "hi": 4000, "label": "宏观块字数上限", "adv": True,

             "help": "利率段与 ETF 段合并后的字符上限，超出截断并标注"},

            # ---- 国际期货 / 汇率进决策（2026-10-22 用户要求）----

            {"key": "futures_fx_inject.enabled", "t": "bool", "d": True,

             "label": "期货/汇率进决策",

             "help": "把「国际期货（金/银/WTI/布伦特/天然气/铜）」与「汇率"

                     "（在岸/离岸人民币、日元、欧元、港币、英镑）」两块背景注入"

                     "LLM 决策上下文。两块都只作宏观背景（成本/收入/资金面的间接"

                     "传导），不是个股买卖的直接触发条件。关掉后上下文逐字节不变。"},

            {"key": "futures_fx_inject.max_chars", "t": "int", "d": 1200, "lo": 300,

             "hi": 4000, "label": "期货/汇率块字数上限", "adv": True,

             "help": "期货段与汇率段合并后的字符上限，超出截断并标注"},

            {"key": "futures_fx_inject.stale_minutes", "t": "int", "d": 45, "lo": 5,

             "hi": 1440, "label": "期货/汇率滞后告警(分钟)", "adv": True,

             "help": "报价时间比现在旧超过这个分钟数，注入文本里会带「数据已滞后」"

                     "警告，防止模型把陈旧价格当现价"},

            # ---- 市场温度进决策（2026-10-28）----

            # 默认开（2026-10-28 用户要求「默认开启加入决策」）。原来默认关的

            # 理由是「改决策上下文口径要先问」，该理由已失效；页面仍有开关可随时关。

            {"key": "market_temp_inject.enabled", "t": "bool", "d": True,

             "label": "市场温度进决策",

             "help": "把「A股/港股市场温度（PE 十年分位数）+ 高温/低温标的 + 港股替代口径"

                     "警告」注入 LLM 决策上下文，只当总仓位约束参考。默认开；"

                     "关掉后上下文逐字节不变。"},

            {"key": "market_temp_inject.max_chars", "t": "int", "d": 1200, "lo": 300,

             "hi": 4000, "label": "市场温度块字数上限", "adv": True,

             "help": "超出截断并标注；下限 300（决策上下文其余块已占大量预算）"},

            # ---- 现金/存款机会成本基准进决策（2026-11-08 用户要求）----

            # 默认开（用户明确要求「存款 baseline 影响判断」）。纯信息注入，

            # 不加系统侧硬闸（2026-11-08 用户裁决）。

            {"key": "cash_baseline_inject.enabled", "t": "bool", "d": True,

             "label": "现金基准进决策",

             "help": "把「1/3年期定存挂牌利率（主锚，config 手工维护）+ 货基 7 日"

                     "年化中位数 + 中美 10Y 国债 + LPR」注入 LLM 决策上下文，并附"

                     "逐票对照（该股近20日涨幅 vs 无风险基准）。纯信息口径，"

                     "不是交易指令。关掉后上下文逐字节不变。"},

            {"key": "cash_baseline_inject.max_chars", "t": "int", "d": 1200, "lo": 300,

             "hi": 4000, "label": "现金基准块字数上限", "adv": True,

             "help": "超出截断并标注；下限 300（决策上下文其余块已占大量预算）"},

            # ---- 分析师裁决对照 + 同日反向闸门 + 裁决稳定性（2026-10-28）----

            # 都是「可观测性 / 自我打脸防护」，不改任何成交金额与仓位口径。

            {"key": "analyst_track", "t": "bool", "d": True, "adv": True,

             "label": "分析师裁决对照落库",

             "help": "把分析师报告的「⑤裁决」解析出来写进决策记录，与交易员最终动作"

                     "不一致时打 `analyst_conflict` 标记。**只记录，不参与任何闸门**。"

                     "2026-10-28 实测：01888 两轮 ⑤裁决 都是 Hold，实际先买后卖，"

                     "而页面上只看到成交、看不出分歧。"},

            {"key": "no_same_day_reverse", "t": "bool", "d": True,

             "label": "禁止同日反向交易",

             "help": "同一只票当天已经成交过某个方向，本轮相反方向不再执行"

                     "（防「上午买、下午卖」自我打脸）。做T 的成交不受影响；"

                     "止损卖出走独立流程，同样不受影响。确需反向请关掉本项。"},

            {"key": "decision_concurrency", "t": "int", "d": 12, "lo": 1, "hi": 64,

             "label": "逐股决策并发度",

             "help": "模拟盘「逐股决策」这一步的并发数（只影响决策，不影响成交）。"
                     "本机到云库 RTT 中位 1.9 秒，并发只解决 LLM 那一段"},

            {"key": "factor_inject", "t": "bool", "d": False, "adv": True,

             "label": "因子暴露注入",

             "help": "每条决策上下文里带「因子在横截面上的风格位置 + 样本内 IC 方向」。"
                     "只是第二意见：同向佐证、相悖必须说明理由。失败静默跳过"},

            {"key": "paper_debate.enabled", "t": "bool", "d": False, "adv": True,

             "label": "多空辩论",

             "help": "决策链：分析师 → 交易员① → [触发] → Bull→Bear→Judge → 交易员②。"
                     "**每轮辩论 +3 次 LLM 调用**，关闭时成本与原来完全一样"},

            {"key": "paper_debate.max_rounds", "t": "int", "d": 1, "lo": 1, "hi": 3,

             "adv": True, "label": "辩论轮次",

             "help": "1 = Bull→Bear→Judge 一轮；调大 = 再辩一轮，费用线性涨"},

            {"key": "paper_debate.trigger_codes", "t": "str", "d": "", "adv": True,

             "label": "辩论触发代码白名单",

             "help": "逗号分隔的代码；留空 = 对所有票触发"},

            {"key": "paper_debate.trigger_on_buy", "t": "bool", "d": True, "adv": True,

             "label": "buy 决策触发辩论"},

            {"key": "paper_debate.trigger_on_sell", "t": "bool", "d": True, "adv": True,

             "label": "sell 决策触发辩论"},

            {"key": "paper_debate.min_confidence", "t": "int", "d": 5, "lo": 0, "hi": 10,

             "adv": True, "label": "辩论触发·信心下限",

             "help": "交易员 confidence >= 此值才触发辩论（0 = 不限）。hold 不辩"},

            {"key": "paper_debate.risk_critic", "t": "bool", "d": True, "adv": True,

             "label": "风险辩手",

             "help": "只对 ST/*退市/质押等结构性风险票插入风险辩手（+1 次 LLM）"},

            {"key": "paper_debate.risk_critic_always", "t": "bool", "d": False, "adv": True,

             "label": "每只票都跑风险辩手",

             "help": "true = 每只票都跑（每轮辩论 +1 次 LLM 调用），成本明显上升"},

            {"key": "paper_debate.enforce_rating", "t": "bool", "d": False, "adv": True,

             "label": "评级否决",

             "help": "Judge 强看空(Sell/Underweight)时否决 buy→hold，只拦反向新增风险"},

            {"key": "self_evolution.enabled", "t": "bool", "d": False, "adv": True,

             "label": "自进化总闸",

             "help": "三段式 Actor→Verifier→Curriculum。**会改注入 prompt 的内容**，"
                     "属决策口径变更，所以默认关。关掉时决策路径与本模块零交互"},

            {"key": "self_evolution.backfill", "t": "bool", "d": True, "adv": True,

             "label": "结算时回填历史经验",

             "help": "已平仓但从未产生经验的决策，结算时补抽（补齐后学习回路才闭合）"},

            {"key": "self_evolution.curriculum", "t": "bool", "d": False, "adv": True,

             "label": "Curriculum 自动选重点",

             "help": "每次结算后自动决定「下一轮练什么」（要烧 LLM，默认关）"},

            {"key": "self_evolution.max_backfill", "t": "int", "d": 20, "lo": 1, "hi": 200,

             "adv": True, "label": "单次回填条数",

             "help": "单次补多少条，别一次烧爆"},

            {"key": "self_evolution.min_samples_focus", "t": "int", "d": 3, "lo": 1, "hi": 50,

             "adv": True, "label": "选重点·最少样本",

             "help": "样本不足时宁可不调（宁缺毋滥）"},

            {"key": "self_evolution.inject_limit", "t": "int", "d": 6, "lo": 1, "hi": 50,

             "adv": True, "label": "最多注入几条规则"},

            {"key": "self_evolution.rule_supports_to_keep", "t": "int", "d": 2, "lo": 1, "hi": 20,

             "adv": True, "label": "规则留存所需支持数"},

            {"key": "self_evolution.rule_refutes_to_drop", "t": "int", "d": 2, "lo": 1, "hi": 20,

             "adv": True, "label": "规则退役所需反驳数"},

            {"key": "inst_signals.enabled", "t": "bool", "d": False, "adv": True,

             "label": "机构信号采集",

             "help": "研报评级每天一轮；持仓只在披露季窗口；指数成分收盘后 diff。**默认关**（关着时线程只空转不干活）"},

            {"key": "inst_signals.interval_minutes", "t": "int", "d": 0, "lo": 0, "hi": 1440,

             "adv": True, "label": "机构信号采集间隔(分钟)",

             "help": "0 = 不自动采集（仍可手动查）"},

            {"key": "inst_signals.rating_days", "t": "int", "d": 90, "lo": 7, "hi": 365,

             "adv": True, "label": "研报评级回看天数"},

            {"key": "inst_signals.rating_top", "t": "int", "d": 3, "lo": 1, "hi": 20,

             "adv": True, "label": "取前 N 家评级机构"},

            {"key": "inst_signals.holder_top", "t": "int", "d": 3, "lo": 1, "hi": 20,

             "adv": True, "label": "取前 N 大股东"},

            {"key": "inst_signals.hold_season", "t": "bool", "d": True, "adv": True,

             "label": "只在披露季取持仓"},

            {"key": "inst_signals.indices", "t": "list", "d": [], "adv": True,

             "label": "跟踪指数代码"},


            {"key": "paper_debate.stabilize_rating", "t": "bool", "d": True,

             "adv": True, "label": "裁决稳定性约束",

             "help": "把同一标的今日更早一轮的 Judge 评级喂给本轮 Judge，要求"

                     "「默认保持一致」，方向反转必须写出「变更理由：<本轮新出现的"

                     "具体信息>」，否则沿用上一轮评级。针对 2026-10-28 实测的"

                     "两轮新闻块逐条相同、评级却 Overweight→Sell 的翻面。"},

            {"key": "judge_holdings_only", "t": "bool", "d": False,

             "label": "每轮只判已持仓",

             "help": "开启后每轮只重新判断持仓股（最省，止损+止盈照常）；"

                     "关闭则每轮把全部自选股重判一遍（会发现新买点，但费用高）"},

            {"key": "tplus0_extra", "t": "str", "d": "", "label": "强制 T+0（覆盖）",

             "help": "逗号分隔，匹配代码或名称子串。自动判定：港股=T+0；"

                     "货币/债券/黄金/商品/跨境(QDII) ETF 与 LOF=T+0；其余 A 股=T+1。"

                     "判错了在这里强制纠正。例：518880,511880"},

{"key": "tplus1_extra", "t": "str", "d": "", "label": "强制 T+1（覆盖）",

              "help": "同上，优先级低于 T+0 覆盖。例：某只跨境 ETF 想按 T+1 处理"},

            {"key": "slippage_bps", "t": "float", "d": 0, "lo": 0, "hi": 100,

             "label": "滑点(单边bp)", "adv": True,

             "help": "成交价相对行情价的偏移，1bp=0.01%。0=不建模滑点。"

                     "做T必须调（默认 5bp 走 paper.t_trading.slippage_bps），"

                     "否则模拟盘会系统性高估可实现收益 —— 越高频做越乐观"},

            # ---- 做 T（2026-10-11）----

            {"key": "t_trading.enabled", "t": "bool", "d": False,

             "label": "做T引擎（模拟盘成交）", "adv": True,

             "help": "**只管模拟盘做T成交**（在模拟盘轮次里真的下单）。默认关 —— 它改的是"

                     "交易口径，不该默认生效。开启前建议先 POST /api/paper/t-scan"

                     "（只看不做）看几天判据。"

                     "⚠️ 实盘做T/趋势建议是另一个开关：`⚙️ 调度` 页的「实盘做T建议」"

                     "（顶层 t_adv.enabled），那条链路只读、绝不下单，与本项无关"},

            {"key": "t_trading.t_ratio", "t": "int", "d": 30, "lo": 5, "hi": 80,

             "label": "机动仓占比%", "adv": True,

             "help": "只有这部分仓位允许日内买卖，其余是底仓（永不动）。"

                     "调大收益弹性更高，但单边下跌时缓冲更小。建议 20~30"},

            {"key": "t_trading.min_edge_pct", "t": "float", "d": 0.45, "lo": 0.1,

             "hi": 5, "step": 0.05, "label": "做T最小幅度%", "adv": True,

             "help": "单次触发幅度下限。0.45% = 3 倍往返成本 + 滑点。"

                     "**别调小**：A 股 1 万元往返实测 0.252%（含最低佣金 5 元），"

                     "小额账户实际费率更高；港股同额 0.857%，所以引擎会自动"

                     "按真实成本抬高门槛，而不是用这个固定值"},

            {"key": "t_trading.slippage_bps", "t": "float", "d": 5, "lo": 0, "hi": 100,

             "label": "做T滑点(单边bp)", "adv": True,

             "help": "做T专用滑点，默认 5bp（双边 0.1%）。进出都算"},

            {"key": "t_trading.max_t_per_day", "t": "int", "d": 4, "lo": 1, "hi": 20,

             "label": "单日做T次数上限", "adv": True,

             "help": "单票单日做T次数上限。防止震荡市里被反复割上甘蔗 —— "

                     "每次往返都在付费，次数越多风险越大"},

            {"key": "t_trading.refill_max_per_day", "t": "int", "d": 1, "lo": 0, "hi": 10,

             "label": "单日补回次数上限", "adv": True,

             "help": "高抛后买回（接回机动仓）的次数上限。默认 1 就是"

                     "**防「越跌越买」**：高抛出去后一天只接一次，"

                     "接回就把机动仓变回持仓，不再裸奔"},

            {"key": "t_trading.max_refill_bearish", "t": "float", "d": 2, "lo": 1, "hi": 10,

             "label": "熊市门槛倍数", "adv": True,

             "help": "均线空头排列时，买回门槛乘以这个数。"

                     "对应「觉得还会跌就先不补」—— 不是禁止接回，而是"

                     "要求跌得更深才接"},

            {"key": "t_trading.stab_min_span_minutes", "t": "int", "d": 30, "lo": 5, "hi": 240,

             "label": "止跌确认窗口(分钟)", "adv": True,

             "help": "下行方向接回前，止跌确认至少要覆盖多少**交易分钟**（午休不算）。"
                     "旧口径只要 7 根 1 分钟 bar（≈开盘 6 分钟），2026-12-30 09:35 "
                     "就放行了 02513 的接回，当天它一路杀到 378"},

            {"key": "t_trading.bear_deep_edge_pct", "t": "float", "d": 8, "lo": 0, "hi": 50,

             "step": 0.5, "label": "深跌保护阈值(%)", "adv": True,

             "help": "相对锚价（你上次高抛价）跌幅超过这个百分比就算深跌 —— 接回要"
                     "额外满足：近 15 根分时不创新低 + 自低点反弹 ≥1%"},

            {"key": "t_trading.bear_deep_rebound_pct", "t": "float", "d": 1, "lo": 0, "hi": 10,

             "step": 0.1, "label": "深跌时最低反弹幅度(%)", "adv": True,

             "help": "深跌状态下接回，现价相对窗口最低收盘至少要反弹这么多 —— "
                     "贴地反弹不算企稳"},

            {"key": "holding_days", "t": "int", "d": 5, "lo": 1, "hi": 60,

             "label": "默认持有交易日", "adv": True,

             "help": "**默认**值，作用范围只是「LLM 没给 hold_days 时」。"

                     "每笔交易现在按 LLM 自己声明的 hold_days（1-20）到期复核 —— "

                     "博短线的填 2~3，趋势票填 10~20。到期时若论点未破"

                     "（仍浮盈、未破止损、未大幅回吐）会**延长一个持有期继续拿**"},

            {"key": "t_exempt_codes", "t": "str", "d": "", "adv": True,

             "label": "做T票豁免到期强平",

             "help": "逗号分隔代码。已做过T的票（有 `[做T]` 台账）**自动豁免**，"

                     "这里用于「还没做过第一次T」的预先标记。原因：到期平仓是"

                     "**全部清仓**，而做T的前提是底仓不动 —— 不豁免的话"

                     "做到一半被强平，做T 等于白做"},

            {"key": "t_trading.safety_mult", "t": "float", "d": 2, "lo": 1, "hi": 5,

             "step": 0.5, "label": "做T安全倍数", "adv": True,

             "help": "门槛 = 往返成本 × 这个倍数。**1 会让你做净收益为零的T**"

                     "（实测 00136 港股：门槛 0.848% 时走一遍净收益 +0.00 元）。"

                     "2 是最低可接受值：次数少一点，但每笔真有利润"},

            {"key": "t_trading.min_net_profit", "t": "int", "d": 200, "lo": 0,

             "hi": 100000, "label": "做T最低净收益(元)", "adv": True,

             "help": "**净赚低于这个金额就不提醒做T**（动作降级为「不做」，"

                     "why 里写清差多少，绝不静默拦）。百分比门槛只保证「不亏」、"

                     "不保证「值得做」：小额仓位门槛过了也可能只赚几十块"

                     "（实测 2026-12-28：002009 15.8 卖 200 股，净赚仅 44.41 元）。"

                     "0 = 不设下限（保持旧口径）。"

                     "⚠️ 只拦做T类动作 —— 止损/趋势减仓/异常拉升/卖飞提醒不受影响"},

            {"key": "t_trading.max_codes", "t": "int", "d": 0, "lo": 0, "hi": 200,

             "label": "每轮最多做T标的数", "adv": True,

             "help": "0=不限制。持仓多时限制一下，"

                     "每只要打 2 个接口（分钟K+分时），别把行情源打满"},

            {"key": "t_trading.log_enabled", "t": "bool", "d": True,

             "label": "做T判断落库", "adv": True,

             "help": "每轮实盘做T建议把**全部持仓的判断**（含不做/被拦的）写入"

                     " sa_t_advisory_log。纯观测不改交易；关掉后页面「判断记录」"

                     "只显示历史存量，不再新增"},

            # ---- 趋势减仓 / 提前抛（2026-10-22）----

            {"key": "t_trading.trend_reduce.enabled", "t": "bool", "d": False,

             "label": "趋势减仓/提前抛", "adv": True,

             "help": "做T是「持仓不变的份额置换」，趋势一路走坏时它帮不上忙 —— "

                     "这条补的是「先减一部分仓位」。**只给建议，绝不自动下单**，"

                     "实际卖出仍由你手动执行。默认关（它会建议真实减仓）。"

                     "开启后每轮会额外拉 180 天日K回放，判据见下几项"},

            {"key": "t_trading.trend_reduce.confirm_days", "t": "int", "d": 2,

             "lo": 1, "hi": 20, "label": "趋势减仓·确认天数", "adv": True,

             "help": "连续多少个交易日满足「收盘 < MA20 且 MA20 < MA60」才出信号。"

                     "1 = 单日破位就提示（震荡市噪音大）；2 = 多一层趋势确认"},

            {"key": "t_trading.trend_reduce.reduce_pct", "t": "int", "d": 33,

             "lo": 1, "hi": 100, "label": "趋势减仓·每次减%", "adv": True,

             "help": "建议减掉**当前持仓**的百分比，按申报单位向下取整"

                     "（A股 100 股、科创板 1 股），且至少保留 1 个申报单位"},

            {"key": "t_trading.trend_reduce.cooldown_days", "t": "int", "d": 10,

             "lo": 0, "hi": 250, "label": "趋势减仓·冷却(交易日)", "adv": True,

             "help": "两次减仓建议之间至少隔多少个交易日。防「一路下跌每天催你卖」"},

            {"key": "t_trading.trend_reduce.rearm_days", "t": "int", "d": 5,

             "lo": 1, "hi": 60, "label": "趋势减仓·重新武装天数", "adv": True,

             "help": "触发过一次后，要连续收盘站回 MA20 多少天才重新具备触发资格。"

                     "一段下跌只提示一次，不会每轮重复"},

            {"key": "t_trading.trend_reduce.max_reductions", "t": "int", "d": 2,

             "lo": 0, "hi": 20, "label": "趋势减仓·最多几次", "adv": True,

             "help": "同一段下跌最多建议减几次（0 = 永不触发）。默认 2 次 ≈ 减仓"

                     "到原来的 45%，不会一次把人清空"},

            {"key": "t_trading.trend_reduce.fresh_days", "t": "int", "d": 2,

             "lo": 1, "hi": 30, "label": "趋势减仓·信号有效期(交易日)",

             "adv": True,

             "help": "信号只在触发当天及之后这么多个交易日内有效。过期就不再提示"

                     "（避免「上周的信号今天才看到就照着卖」）"},

            {"key": "t_trading.trend_reduce.hard_stop_pct", "t": "float", "d": 10,

             "lo": 1, "hi": 90, "label": "硬止损·距成本%", "adv": True,

             "help": "**新近**跌破成本 × (1-x%) 时给止损建议（一路在水下不算）。"

                     "优先级高于趋势减仓与做T。这是建议不是自动卖出，"

                     "且仍受 T+1 可卖数限制"},

            {"key": "t_trading.trend_reduce.deep_dd_pct", "t": "float", "d": 25,

             "lo": 0, "hi": 100, "label": "深亏只提示%", "adv": True,

             "help": "浮亏超过这个幅度时，趋势信号只作提示（trend_wait），"

                     "不催你卖 —— 一路阴跌 40% 后再叫人割肉，多半割在阶段低点"},

            {"key": "t_trading.trend_reduce.lookback_days", "t": "int", "d": 180,

             "lo": 80, "hi": 800, "label": "趋势回放窗口(交易日)", "adv": True,

             "help": "从**建仓日**起逐日回放用的日K根数（至少需要 60 根才能算 MA60）。"

                     "调大更准但每轮多拉数据"},

            # ---- 大跌降低成本（2026-11-05）----

            {"key": "t_trading.big_drop.enabled", "t": "bool", "d": True,

             "label": "大跌降本提示", "adv": True,

             "help": "浮亏 ≥ 15% 时，给出降低成本的建议（先卖后买做T回补 + "

                     "分档加仓摊薄）。**只给建议、不下单**，加仓由你手动执行。"

                     "ST/*退市 不推加仓。关掉后大跌时不再提示"},

            {"key": "t_trading.big_drop.min_dd_pct", "t": "float", "d": 15.0,

             "lo": 5, "hi": 50, "step": 2.5, "label": "大跌提示·浮亏线%", "adv": True,

             "help": "浮亏达到这个幅度才给建议。15%=智谱(−48%)/MINIMAX(−25%)这类重仓亏损股都能触发"},

            {"key": "t_trading.big_drop.cap_add_pct", "t": "float", "d": 30,

             "lo": 5, "hi": 60, "step": 5, "label": "大跌降本·累计加仓上限%", "adv": True,

             "help": "所有档位合计加仓不超过当前持仓的这个比例（默认 30%）。"

                     "**别调大**：越跌越买仓位会失控，30% 已经是给重仓亏损股的下限"},

            {"key": "t_trading.big_drop.skip_star", "t": "bool", "d": True,

             "label": "大跌降本·ST不加仓", "adv": True,

             "help": "*ST/*退市 只写风险提示，不推加仓（越跌越买会接刀）"},

            # ---- 卖飞提醒（2026-12-11）----

            {"key": "t_trading.t_fly.enabled", "t": "bool", "d": True,

             "label": "卖飞提醒", "adv": True,

             "help": "做T卖出后股价反而涨上去时，推一句「你卖飞了 X%、追回价 Y」。"

                     "**只提示不下单**，追不追你定。关掉后不再提醒"},

            {"key": "t_trading.t_fly.min_pct", "t": "float", "d": 3.0,

             "lo": 0.5, "hi": 20, "step": 0.5, "label": "卖飞提醒·涨幅线%", "adv": True,

             "help": "现价高于你的卖出价多少才提醒（默认 3%）。调低会更频繁"},

            # ---- 异常波动减持（2026-11-08）----

            {"key": "t_trading.spike.enabled", "t": "bool", "d": True,

             "label": "异常拉升减持提示",

             "help": "空头排列里突然单日暴涨（实测智谱两周内两次 +9%，随后一周"

                     "-12%~-23%），建议减持底仓一部分。判据纯量价；「是否有实质"

                     "利好」AI 不代判，建议文案会要求你自行核对当日公告/新闻。"

                     "只给建议绝不自动下单。多头排列里的暴涨不劝减（那是趋势本身）"},

            {"key": "t_trading.spike.spike_pct", "t": "float", "d": 8.0,

             "lo": 3, "hi": 20, "step": 0.5, "label": "异常拉升·单日涨幅%",

             "adv": True,

             "help": "相对前收盘的单日涨幅阈值。港股无涨跌停建议 8；A股可放宽到 6"},

            {"key": "t_trading.spike.vol_mult", "t": "float", "d": 1.2,

             "lo": 0, "hi": 5, "step": 0.1, "label": "异常拉升·量比下限",

             "adv": True,

             "help": "当日成交量 / 前 5 日均量 ≥ 此值才算「异常」（排除缩量假拉）"

                     "。实测智谱两次 1.24/1.48，默认 1.2 别挡真信号；0 = 不看量"},

            {"key": "t_trading.spike.trend_gate", "t": "bool", "d": True,

             "label": "仅空头排列触发", "adv": True,

             "help": "只在收盘<MA20<MA60 时触发。多头排列里的暴涨是趋势本身，"

                     "劝减会让你踏空"},

            {"key": "t_trading.spike.reduce_pct", "t": "int", "d": 20,

             "lo": 5, "hi": 50, "label": "每次减持底仓%",

             "adv": True, "help": "按整手向下取整且至少保留 1 手"},

            {"key": "t_trading.spike.max_reductions", "t": "int", "d": 2,

             "lo": 1, "hi": 10, "label": "一段趋势最多提示几次", "adv": True,

             "help": "均线排列转多后计数重置；防止反复催卖"},

            {"key": "t_trading.spike.fresh_days", "t": "int", "d": 2,

             "lo": 1, "hi": 10, "label": "信号有效期(交易日)", "adv": True,

             "help": "触发后 N 个交易日内有效，过期不再催（避免拿旧信号劝人卖）"},

            {"key": "t_trading.spike.verify_min_confidence", "t": "int", "d": 6,

             "lo": 1, "hi": 10, "label": "利好核查·置信下限", "adv": True,

             "help": "AI 全面搜证（新闻/事件/公众号语义/联网/社媒）后判定利好有无："

                     "只有 verdict=none 且置信 ≥ 此值才保留减持建议；疑似利好/拿不准/"

                     "搜证失败一律**撤回建议**——宁可错过出货，不把真反转卖飞。"

                     "同一事件只搜证一次（缓存）"},

            # ---- 提前抛 / 反T（2026-12-17 用户授权新增）----

            {"key": "t_trading.early.enabled", "t": "bool", "d": False,

             "label": "提前抛（反T）", "adv": True,

             "help": "「预测继续跌 -> 提前卖机动仓 -> 跌到位接回来」。"

                     "**只给建议，绝不自动下单**。与「趋势减仓」的区别："

                     "趋势减仓是单向永久减仓、不接回；提前抛只动机动仓，"

                     "并同时给出**接回价 + 接回条件（须止跌确认）+ 到期日**。"

                     "默认关（它会改减仓口径）"},

            {"key": "t_trading.early.refill_pct", "t": "float", "d": 0.0,

             "lo": 0.0, "hi": 20.0, "step": 0.1,

             "label": "接回幅度%(0=自动)", "adv": True,

             "help": "0 = 自动 = 往返成本 × 做T安全倍数（推荐）。"

                     "手动指定时仍会被安全倍数兜底 —— 接回幅度覆盖不了费用"

                     "就等于白折腾"},

            {"key": "t_trading.early.min_refill_pct", "t": "float", "d": 1.2,

             "lo": 0.0, "hi": 20.0, "step": 0.1,

             "label": "接回幅度下限%", "adv": True,

             "help": "接回幅度不得低于此值（再低接回来等于白折腾）"},

            {"key": "t_trading.early.deadline_days", "t": "int", "d": 3,

             "lo": 1, "hi": 20, "label": "提前抛·期限(交易日)", "adv": True,

             "help": "建议日之后第 N 个交易日还没跌到位 -> 到期提示"

                     "「追回 或 认作减仓」，避免机动仓永久空转"},

            {"key": "t_trading.early.max_per_day", "t": "int", "d": 1,

             "lo": 1, "hi": 5, "label": "单票单日提前抛次数上限", "adv": True,

             "help": "防止同一只票一天里反复抛"},

            {"key": "t_trading.early.deep_dd_pct", "t": "float", "d": 25.0,

             "lo": 0.0, "hi": 90.0, "step": 1.0,

             "label": "深亏阈值%(超过只提示)", "adv": True,

             "help": "浮亏超过此值不催卖 —— 一路阴跌后再叫人割肉多半割在坑里"},

            {"key": "t_trading.early.fly_pct", "t": "float", "d": 3.0,

             "lo": 0.5, "hi": 20.0, "step": 0.5,

             "label": "卖飞提醒阈值%", "adv": True,

             "help": "现价高于卖出价多少就提醒「等回调接回的前提不成立了」"},

            {"key": "t_trading.early.require_stabilize", "t": "bool", "d": True,

             "label": "接回必须确认止跌", "adv": True,

             "help": "到接回价 **且** 确认止跌才买回（两道锁）。"

                     "关掉 = 允许在下跌途中接回 = 越跌越买"},

            {"key": "t_trading.early.fresh_low_days", "t": "int", "d": 5,

             "lo": 2, "hi": 30, "label": "趋势恶化判据·新低窗口(日)", "adv": True,

             "help": "收盘创近 N 日新低才算「趋势仍在走坏」。"

                     "已止跌的票不提前抛 —— 那种情况该走普通高抛"},

            # ---- 个股锚定模式（2026-11-07，paper_anchor.py）----

            {"key": "anchor.enabled", "t": "bool", "d": False,

             "label": "锚定模式总开关",

             "help": "锚定一只票做下去：锚定是**独立轨道、优先级最高** —— 其他"

                     "自选照常决策不受影响，锚定票永远进候选且成交排最前（空仓"

                     "回补不被持仓上限卡死，止损照常全持仓生效）。目标是在这只票"

                     "上赚钱：可以做T降成本、空仓躲暴跌，但空仓后**必须择机买回**"

                     "（注入回补预案 + 超期告警，超期不由代码自动下单）。"

                     "默认关：改的是决策口径"},

            {"key": "anchor.code", "t": "str", "d": "",

             "label": "锚定股票代码",

             "help": "要锚定的代码，如 02513（港股）或 600519。留空 = 未锚定"},

            {"key": "anchor.seed_mode", "t": "str", "d": "mirror",

             "label": "初始建仓方式",

             "help": "mirror=镜像实盘（按实盘仓位占比 × 模拟盘总资产建仓，成本价"

                     "取实盘 avg_cost，一次性幂等）；keep=沿用模拟盘现有持仓；"

                     "fresh=空仓起步由策略自建仓。实盘无该票记录时自动降级 fresh"},

            {"key": "anchor.max_refill_wait_days", "t": "int", "d": 5,

             "lo": 1, "hi": 30, "label": "回补超期上限(交易日)",

             "help": "空仓超过 N 个交易日未回补就推送告警（每交易日最多一条）。"

                     "只告警不自动下单 —— 回补时机由决策结合预案判断"},

            {"key": "anchor.inject.max_chars", "t": "int", "d": 1600,

             "lo": 400, "hi": 4000, "label": "锚定注入块长度上限", "adv": True,

             "help": "锚定使命块（使命/进度/回补预案）的最大字符数，超长截断留痕"},

            {"key": "fees.a_commission_rate", "t": "float", "d": 0.00025,

             "lo": 0, "hi": 0.01, "step": 0.00005, "label": "佣金费率", "adv": True,

             "help": "A 股/场内基金佣金费率，万2.5 = 0.00025。双向收取"},

            {"key": "fees.a_commission_min", "t": "float", "d": 5, "lo": 0, "hi": 50,

             "label": "佣金最低(元)", "adv": True,

             "help": "单笔最低佣金。这条对小额高频影响最大：5 元对 2000 元的单子"

                     "就是 0.25% 成本，相当于凭空多赚 0.25%"},

            {"key": "fees.a_stamp_duty", "t": "float", "d": 0.0005, "lo": 0, "hi": 0.01,

             "step": 0.0001, "label": "印花税费率", "adv": True,

             "help": "A 股印花税 0.05%，**仅卖出**收（ETF/LOF 免）"},

            {"key": "fees.transfer_fee", "t": "float", "d": 0.00001, "lo": 0, "hi": 0.001,

             "step": 0.00001, "label": "过户费率", "adv": True, "help": "0.001%，双向"},

            {"key": "fees.hk_commission_rate", "t": "float", "d": 0.0025, "lo": 0, "hi": 0.02,

             "step": 0.0005, "label": "港股佣金费率", "adv": True, "help": "默认万2.5"},

            {"key": "fees.hk_commission_min", "t": "float", "d": 5, "lo": 0, "hi": 100,

             "label": "港股佣金最低(元)", "adv": True},

            {"key": "fees.hk_stamp_duty", "t": "float", "d": 0.001, "lo": 0, "hi": 0.01,

             "step": 0.0005, "label": "港股印花税", "adv": True,

             "help": "0.1%，**买卖双向都收**（与 A 股只收卖出不同）"},

            {"key": "fees.hk_levy", "t": "float", "d": 0.000027, "lo": 0, "hi": 0.001,

             "step": 0.000001, "label": "港股交易征费", "adv": True},

            {"key": "fees.hk_tx_fee", "t": "float", "d": 0.0000565, "lo": 0, "hi": 0.001,

             "step": 0.000005, "label": "港股交易费", "adv": True},

            {"key": "fees.hk_ccass", "t": "float", "d": 0.00002, "lo": 0, "hi": 0.001,

             "step": 0.00001, "label": "港股结算费率", "adv": True},

            {"key": "fees.hk_settle_min", "t": "float", "d": 2, "lo": 0, "hi": 50,

             "label": "港股结算费最低(元)", "adv": True},

            {"key": "fees.hk_settle_max", "t": "float", "d": 100, "lo": 0, "hi": 500,

             "label": "港股结算费最高(元)", "adv": True},

            {"key": "initial_cash", "t": "float", "d": 100000, "lo": 1000, "hi": 1e9,

             "label": "初始虚拟资金(元)"},

            {"key": "max_position_pct", "t": "float", "d": 25, "lo": 1, "hi": 100,

             "label": "单票市值上限(%)", "help": "占总资产比例"},

            {"key": "max_positions", "t": "int", "d": 0, "lo": 0, "hi": 50,

             "label": "同时持仓只数上限",

             "help": "0 = 不限。设成 N 后，**持仓股票数不会超过 N 只**：满了就不再开新仓"

                     "（新标的直接不给 LLM 判，省调用费），但卖出不受限制 —— "

                     "所以要先卖出一只才能买入新的。加仓已持仓的票不算新名额"},

            {"key": "sleep_seconds", "t": "int", "d": 3, "lo": 0, "hi": 60,

             "label": "逐股决策间隔(秒)", "adv": True, "help": "防 LLM 网关限流"},

        ],

    },

    # ---------------- 实盘风控硬规则（2026-12-13） ----------------

    # 规则本体在 risk_rules.py（纯计算，不 import app），闸门接在 t_trading 的

    # 实盘做T建议上：**默认开启**。要改口径改这里，别去改代码。

    # ⚠️ 主题清单（themes）不在这里 —— 它是「代码 → 主题」的映射表，改动会

    # 牵动历史复盘口径，所以放在 risk_rules.py 的 RISK_DEFAULTS 里。

    "risk": {

        "label": "🛡 实盘风控硬规则（R1~R6）",

        "help": "把 2026 全年实盘流水的复盘结论固化成闸门：R1 集中度（禁加仓）、"

                "R2 浮亏禁加仓、R3 暴跌日禁卖、R4 亏损单超期复核（只提示）、"

                "R5 月交易笔数上限（只提示）、R6 减仓不清仓。"

                "**只拦建议、绝不自动下单** —— 命中的建议会被降级成「不做」，"

                "并在理由里写明是哪条规则拦的。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用风控闸门",

             "help": "总开关。关掉后 R1~R6 全部不生效（不建议关）"},

            {"key": "max_position_pct", "t": "float", "d": 15.0, "lo": 1, "hi": 100,

             "label": "R1 单票市值上限(%)",

             "help": "单票占「持仓市值合计」的比例上限，达到即禁止再给加仓建议。"

                     "分母是持仓市值合计（实时市值折人民币、不含现金），与页面徽标同口径"},

            {"key": "max_theme_pct", "t": "float", "d": 30.0, "lo": 1, "hi": 100,

             "label": "R1 同主题合计上限(%)",

             "help": "同一主题（如 AI/算力）合计占比上限，超了只提示"

                     "（主题清单在 risk_rules.py，不在这里）"},

            {"key": "no_add_dd_pct", "t": "float", "d": 15.0, "lo": 0, "hi": 100,

             "label": "R2 浮亏禁加仓线(%)",

             "help": "浮亏达到这个幅度就禁止任何加仓建议（只可减、不可摊平）。"

                     "复盘里 45% 的买入资金砸在已深跌的标的上"},

            {"key": "crash_day_pct", "t": "float", "d": -5.0, "lo": -50, "hi": 0,

             "label": "R3 暴跌日线(%)",

             "help": "单日跌幅 ≤ 这个值算暴跌日；暴跌日不给卖出类建议"

                     "（地板上批量割肉是复盘里最大的单笔伤害）"},

            {"key": "stale_review_days", "t": "int", "d": 30, "lo": 1, "hi": 365,

             "label": "R4 亏损单超期复核(自然日)",

             "help": "浮亏且持有超过这么多自然日就必须复核（**只提示，不拦截**）"},

            {"key": "max_trades_per_month", "t": "int", "d": 8, "lo": 0, "hi": 100,

             "label": "R5 每月交易笔数上限",

             "help": "买卖合计超过就提示降换手（**只提示，不拦截**）"},

            {"key": "min_keep_pct", "t": "float", "d": 20.0, "lo": 0, "hi": 100,

             "label": "R6 减仓后至少保留(%)",

             "help": "减仓建议的股数会被夹到「至少保留当前持仓的这个比例」，防卖飞"

                     "（12/07→12/08 智谱 500 股实亏 1.39 万）"},

        ],

    },

    # ---------------- 上线自检（2026-12-15） ----------------

    "selfcheck": {

        "label": "🩺 上线自检",

        "help": "周期跑一遍全量自检（跨模块签名 / 守护线程 / 做T引擎新鲜度 / "

                "模拟盘周期 / 微信出站会话 / 数据依赖 / 磁盘 / 关键开关 / 接口），"

                "结果落库 sa_selfcheck_runs，**有 blocker 推微信**（只推不重启）。"

                "部署门禁（deploy_gate.py）上线那一刻还会再跑一次，有 blocker 自动回滚。",

        "fields": [

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 5, "hi": 1440,

             "label": "自检周期(分钟)"},

        ],

    },

    # ---------------- LLM ----------------

    "llm": {

        "label": "🤖 Claude API",

        "help": "用于 AI 提款建议、每日报告、模拟交易决策。留空则读环境变量 "

                "ANTHROPIC_API_KEY。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "protocol", "t": "str", "d": "anthropic", "adv": True,

             "label": "接口协议",

             "help": "anthropic = 官方 Anthropic 协议；openai = OpenAI 兼容"
                     "（/v1/chat/completions）。换协议要连 base_url 一起换，"
                     "否则调用直接 404"},

            {"key": "api_key", "t": "password", "d": "", "secret": True,

             "label": "API key", "help": "sk-ant-… 存本机 config.yaml，注意保管"},

            {"key": "base_url", "t": "url", "d": "", "label": "base_url",

             "help": "留空 = Anthropic 官方端点；用代理/网关在此填"},

            {"key": "model", "t": "model", "d": "", "label": "模型名",

             "help": "点 🔄 从上游 /v1/models 拉取；模型 id 写错会在调用时 404。"

                     "留空 = 沿用 config.yaml"},

            {"key": "timeout", "t": "int", "d": 420, "lo": 10, "hi": 3600,

             "label": "客户端超时(秒)", "adv": True,

             "help": "网关高峰单次会退化到 46~360 秒；写死过短会导致"

                     "决策成片 APITimeoutError（决策失败 = 这只票这轮没有决策）"},

            {"key": "tiers.fast", "t": "model", "d": "MiniMax-M3.1-Flash", "label": "档位 · fast",

             "help": "情绪判定/新闻过滤/技法判定。2026-12-13 起三档统一 MiniMax-M3.1-Flash；留空 = 沿用上面的默认模型"},

            {"key": "tiers.standard", "t": "model", "d": "MiniMax-M3.1-Flash", "label": "档位 · standard",

             "adv": True,

             "help": "交易员/提款建议/相关性判定/风控仲裁。统一 MiniMax-M3.1-Flash；留空 = 沿用默认模型"},

            {"key": "tiers.deep", "t": "model", "d": "MiniMax-M3.1-Flash", "label": "档位 · deep",

             "adv": True,

             "help": "分析师报告/多空辩论/复盘/日报。统一 MiniMax-M3.1-Flash；留空 = 沿用默认模型。"

                     "**留空 ≠ 自动找替代**（避免静默降级到弱模型）"},

            {"key": "max_tokens", "t": "int", "d": 8000, "lo": 500, "hi": 128000,

             "label": "输出上限 max_tokens",

             "help": "**全局唯一**，模拟盘报告/交易员/辩论/日报/提款建议都读它。"

                     "这是上限不是消耗：调大不会让短输出变长变贵，只让该写完的长文"

                     "写完。调小则可能把报告腰斩（页面会标「被截断」）。"

                     "日报在不合格重试时会自动翻倍重跑。"},

            {"key": "auto_advice", "t": "bool", "d": True,

             "label": "盘后自动补一条提款建议",

             "help": "每日每计划至多一次"},

            {"key": "fallback_base_url", "t": "url", "d": "", "adv": True,

             "label": "兜底端点 base_url",

             "help": "第二端点（自建 New API 网关，如 http://101.43.25.101:3000/v1）。"

                     "**主端点调用失败时自动切过去重试一次**；留空 = 不启用兜底"},

            {"key": "fallback_model", "t": "str", "d": "", "adv": True,

             "label": "兜底端点模型名",

             "help": "必须是兜底网关 /v1/models 里**实测可用**的名字"

                     "（网关里大量 NIM 部署已 404，列出来 ≠ 能用）"},

            {"key": "fallback_api_key", "t": "password", "d": "", "secret": True, "adv": True,

             "label": "兜底端点 API key",

             "help": "New API 网关的令牌；留空 = 复用主端点的 key"},

        ],

    },

    # ---------------- 通知 ----------------

    "notify": {

        "label": "🔔 通知渠道",

        "help": "微信走腾讯官方 iLink Bot（凭据存云库，不在 yaml 里）。"

                "**events 段是「事件 → 渠道」开关矩阵**，共 %d 个事件；"

                "实际发送条件 = 渠道总开关 AND 该事件的该渠道开关（两级与）。"

                "**这一段建议去 🔔通知 页用表格勾选**，那里有说明文案和"

                "「只推微信 / 全部渠道」这类批量操作。" % len(notify_events.EVENTS),

        "fields": [

            {"key": "wx.enabled", "t": "bool", "d": True, "label": "微信 启用"},

            {"key": "wx.outbox_max_age_min", "t": "int", "d": 15, "lo": 0, "hi": 1440,

             "label": "历史积压丢弃(分)",

             "help": "延迟队列里超过这么分钟的历史消息**直接丢弃、不再补发**。"

                     "微信出站额度约 10 条/次用户消息：通道一断积压几十条，"

                     "恢复后一次性补发会把额度吃光 ⇒ 当下最该收的新消息反而发不出去。"

                     "0 = 不丢弃（保持旧行为）。"},

            {"key": "email.enabled", "t": "bool", "d": False, "label": "邮件 启用"},

            {"key": "email.smtp_host", "t": "str", "d": "",

             "label": "SMTP 服务器", "help": "留空按发件邮箱后缀自动推断"

                                                "（qq→smtp.qq.com:465、163→smtp.163.com:465）"},

            {"key": "email.smtp_port", "t": "int", "d": 0, "lo": 0, "hi": 65535,

             "label": "SMTP 端口", "help": "0 = 用预设"},

            {"key": "email.from_addr", "t": "str", "d": "", "label": "发件邮箱"},

            {"key": "email.to_addr", "t": "str", "d": "", "label": "接收邮箱"},

            {"key": "email.auth_code", "t": "password", "d": "", "secret": True,

             "label": "邮箱授权码",

             "help": "QQ/163 需在邮箱设置里开 SMTP 后生成，**不是登录密码**"},

        ] + [

            # 事件矩阵逐项注册，_unknown_keys 才不会把它们报成「未纳入页面管理」；

            # hidden 让它们不出现在 ⚙️调度 的通用表单里（那里 40 个复选框没法看），

            # 主入口是 🔔通知 页的矩阵表格。

            {"key": f"events.{ev}.{ch}", "t": "bool",

             "d": bool((meta.get("default") or {}).get(ch, True)),

             "label": f"{meta['label']} → {'微信' if ch == 'wx' else '邮件'}",

             "adv": True, "hidden": True}

            for ev, meta in notify_events.EVENTS.items()

            for ch in notify_events.CHANNELS

        ],

    },

    # ---------------- 微信入站 / 对话 ----------------

    "wx_chat": {

        "label": "💬 微信对话",

        "help": "在微信里给 bot 发消息，服务会读到并回你。闲聊走本机 nanobot agent"

                "（能查持仓/行情/新闻等只读数据），它不可用时回退到单轮 LLM；"

                "打「持仓/复盘」这类指令仍走原来的快路径。"

                "**入站长轮询不能关**（它同时给 iLink token 保活，关久了 token 会失效，"

                "出站推送也会跟着挂）。关掉「自动回复」只是不再回话，仍然会收、"

                "并且照常缓存 context_token。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用入站监听",

             "help": "关掉后不再长轮询。**除非你在排查问题，否则别关** —— "

                     "token 保活依赖它"},

            {"key": "reply", "t": "bool", "d": True,

             "label": "自动回复",

             "help": "关掉则只收不回（消息仍会出现在对话记录里，便于排查）。"

                     "闲聊优先走 agent；agent 未启用时才回退到 llm 段（需已配 api_key）"},

            {"key": "merge_seconds", "t": "int", "d": 60, "lo": 0, "hi": 300,

             "label": "消息合并窗口(秒)",

             "help": "这个窗口内的多条消息合并成一次 LLM 调用再回一条。"

                     "人在微信里打字常分三条发，逐条调既慢又贵。0=不合并"},

            {"key": "cooldown_seconds", "t": "int", "d": 20, "lo": 0, "hi": 600,

             "label": "回复最小间隔(秒)", "adv": True, "help": "防刷屏"},

            {"key": "history_turns", "t": "int", "d": 6, "lo": 0, "hi": 30,

             "label": "带最近几轮历史",

             "help": "仅回退路径（单轮 LLM）用；agent 自己按 session 存对话，不再重复拼历史"},

            {"key": "max_chars", "t": "int", "d": 2000, "lo": 100, "hi": 20000,

             "label": "单条消息截断(字)", "adv": True},

            {"key": "max_reply_chars", "t": "int", "d": 1200, "lo": 100, "hi": 8000,

             "label": "回复截断(字)", "adv": True,

             "help": "微信不渲染 Markdown，长表格会变成乱码，回复本来就该短"},

            {"key": "agent_enabled", "t": "bool", "d": True,

             "label": "闲聊走 agent（nanobot）",

             "help": "开启后用本机 nanobot 回复闲聊，它能调只读工具查真实数据"

                     "（持仓/行情/新闻/做T记录/机构信号/事件预案/温度等）。"

                     "agent 不可用（未启动/超时/报错）时自动回退到单轮 LLM。"

                     "指令（持仓/复盘…）始终走原快路径，不受此开关影响"},

            {"key": "agent_url", "t": "str", "d": "http://127.0.0.1:8900",

             "label": "agent 地址", "adv": True,

             "help": "nanobot serve 的 OpenAI 兼容接口地址（不带 /v1）"},

            {"key": "agent_model", "t": "str", "d": "",

             "label": "agent 模型名", "adv": True,

             "help": "留空 = 自动问 {agent_url}/v1/models（nanobot 只认它配置里那一个名字）"},

            {"key": "agent_timeout", "t": "int", "d": 180, "lo": 10, "hi": 900,

             "label": "agent 超时(秒)", "adv": True,

             "help": "agent 一轮含多次工具调用，比单轮 LLM 慢；超时即回退单轮 LLM"},

        ],

    },

    # ---------------- 网页对话（ChatGPT 风格 tab） ----------------

    "web_chat": {

        "label": "💬 网页对话",

        "help": "网页「对话」tab（ChatGPT 风格：多会话 + 图片上传）。与微信侧"

                "**只共用 agent 与数据**：走同一个本机 nanobot（能查持仓/行情/"

                "新闻等只读数据），但会话完全隔离（网页会话 id = `web:` 前缀，"

                "互不干扰）。历史存 `sa_chat_messages` 只用于页面回看，"

                "不塞进 agent 请求（agent 自己按 session 存对话）。"

                "图片走网关视觉模型转写成文字再交给 agent，识别失败会如实说明。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用对话 tab",

             "help": "关掉后 /api/chat/* 端点返回可读原因，前端提示「功能未开启」。"},

            {"key": "max_reply_chars", "t": "int", "d": 8000, "lo": 100, "hi": 20000,

             "label": "回复截断(字)",

             "help": "网页可长回答（与微信 1200 的口径不同：网页渲染 Markdown 表格没问题）。"},

            {"key": "history_limit", "t": "int", "d": 200, "lo": 10, "hi": 1000,

             "label": "每会话最多拉几条历史", "adv": True,

             "help": "仅用于页面渲染历史，不影响 agent 记忆。"},

            {"key": "max_upload_mb", "t": "int", "d": 10, "lo": 1, "hi": 50,

             "label": "单张图片上限(MB)", "adv": True},

            {"key": "vision_models", "t": "str",

             "d": "MiniMax-M3.1-Flash",

             "label": "视觉模型（逗号分隔）", "adv": True,

             "help": "留空 = 不看图（上传仍可，agent 提示里会写「无法自动识别」）。\n"

                     "2026-12-13 实测 MiniMax 订阅端点：只有 M3.1-Flash 能读图"

                     "（M4 返回空、M2.7 只吐思考文本；VL-01 已下线）。\n"

                     "注意：图片走 OpenAI 兼容根 https://api.minimax.cn，"

                     "不是 base_url（那里是 Anthropic 文本端点）。"},

            {"key": "img_note_chars", "t": "int", "d": 1200, "lo": 100, "hi": 8000,

             "label": "图片描述截断(字)", "adv": True},

        ],

    },

    # ---------------- 定时任务时间点 ----------------

    "schedule": {

        "label": "⏰ 定时任务时间点",

        "help": "本机时间，周一~周五（节假日不判）。改完 1 分钟内生效，无需重启。",

        "fields": [

            {"key": "premarket_report.enabled", "t": "bool", "d": True, "label": "盘前简报 启用"},

            {"key": "premarket_report.time", "t": "time", "d": "08:23", "label": "盘前简报 时间"},

            {"key": "postmarket_report.enabled", "t": "bool", "d": True, "label": "盘后复盘 启用"},

            {"key": "postmarket_report.time", "t": "time", "d": "15:57", "label": "盘后复盘 时间"},

            {"key": "withdrawal.check_time", "t": "time", "d": "15:10", "label": "提款检查"},

            {"key": "paper.decide_time", "t": "time", "d": "15:35", "label": "模拟·兜底补跑",

             "help": "盘中轮次（频率在「🧪 模拟交易」里配）之外的保险：过了这个点若当天一轮都"

                     "没跑过，补判一次，避免服务中途才启动导致整天被跳过"},

            {"key": "paper.settle_time", "t": "time", "d": "16:10", "label": "模拟·结算",

             "help": "收盘后结算+复盘。错开盘中轮次，给当日日K落库留时间"},

            {"key": "sector.snapshot_time", "t": "time", "d": "15:10", "label": "板块快照"},

            {"key": "alerts.check_time", "t": "time", "d": "08:30", "label": "事件告警扫描"},

            {"key": "calendar.start_time", "t": "time", "d": "08:00", "label": "日历提醒 窗口起"},

            {"key": "calendar.end_time", "t": "time", "d": "12:00", "label": "日历提醒 窗口止"},

        ],

    },

    # ===================================================================

    # 实盘风控硬规则（2026-12-13）

    # ===================================================================

    "risk": {

        "label": "🛡️ 实盘风控硬规则",

        "help": "把 2026 全年实盘流水的复盘结论固化成规则（脚本 `stock-advisor/_loss_attribution.py` 可复跑）。复盘：全年亏约 60 万，其中 **74% 是操作造成的**、26% 才是行情；45% 的买入资金砸在「已跌 45% 以上」的标的上；盈利单平均拿 12 天、亏损单平均扛 93 天；11 月暴跌日批量割肉比「不动」少赚 19.5 万。这里的 R1/R2/R3/R6 会**真正拦截**做 T 与减仓建议（动作降级为「不做」并写明原因）；R4/R5 只在持仓页提示。**只给建议、绝不自动下单**。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用风控硬规则",

             "help": "关掉后所有闸门失效（建议恢复成原来的口径）。**建议一直开着** —— 这套规则就是从你自己的亏损里总结出来的。"},

            # ---- R1 集中度 ----

            {"key": "max_position_pct", "t": "float", "d": 15, "lo": 1, "hi": 100, "step": 1,

             "label": "R1 单票上限(%总资产)",

             "help": "单票市值占总资产超过这个比例 → **该票禁止加仓**（卖出不受限）。复盘时 600737 占 25.3%、00136 占 23.3%，前 5 大合计 80.7%。"},

            {"key": "max_theme_pct", "t": "float", "d": 30, "lo": 1, "hi": 100, "step": 1,

             "label": "R1 主题合计上限(%总资产)",

             "help": "同一主题（默认「ai」）合计占比上限。复盘时 AI/算力主题占市值一度 **96.8%**（11-13），等于单赛道满仓扛杀估值。"},

            {"key": "themes.ai", "t": "str", "d": "02513,00100,09696,01024,00136,688795,688825,301308,300058,603366,600478,000158,00992,01888",

             "label": "主题名单「ai」(逗号分隔)", "adv": True,

             "help": "哪些票算同一个主题。**这是人工归类**，不是系统自动打标 —— 要改就改这里。留空则该主题不检查。"},

            # ---- R2 禁止下跌中加仓 ----

            {"key": "no_add_dd_pct", "t": "float", "d": 15, "lo": 0, "hi": 90, "step": 1,

             "label": "R2 浮亏禁加仓线(%)",

             "help": "浮亏达到这个幅度就**禁止任何加仓建议**（接回、分档加仓都算）。复盘里 45% 的资金买在「已跌 45% 以上」的标的上，四类买点**全部**亏损。**这是最贵的一条**。"},

            # ---- R3 暴跌日禁卖 ----

            {"key": "crash_day_pct", "t": "float", "d": -5, "lo": -20, "hi": 0, "step": 1,

             "label": "R3 暴跌日阈值(单日跌幅%)",

             "help": "单日跌幅 ≤ 这个值（负数）= 暴跌日 → **不给出卖出类建议**。复盘里最伤的三笔卖出（11-09 智谱 -5.5万、11-10 -4.5万、11-18 -2.8万 HKD）全在暴跌当天/次日。"},

            # ---- R4 亏损单限时复核 ----

            {"key": "stale_review_days", "t": "int", "d": 30, "lo": 5, "hi": 365,

             "label": "R4 亏损单复核期限(自然日)", "adv": True,

             "help": "浮亏且持有超过这么多自然日（30 天 ≈ 20 个交易日）→ 持仓页标记「必须复核」。**只提示不拦截**。复盘：盈利批次平均拿 12 天，亏损批次平均扛 93 天。"},

            # ---- R5 降换手 ----

            {"key": "max_trades_per_month", "t": "int", "d": 8, "lo": 1, "hi": 100,

             "label": "R5 每月交易笔数上限", "adv": True,

             "help": "当月实盘交易笔数超过它 → 持仓页提示降频。复盘：月均 27.5 笔、年化双边换手 17 倍。**只提示不拦截**。"},

            # ---- R6 减仓不清仓 ----

            {"key": "min_keep_pct", "t": "int", "d": 20, "lo": 0, "hi": 100,

             "label": "R6 减仓后至少保留(%)", "adv": True,

             "help": "减仓建议的股数会被夹住，保证减完至少还剩这么多持仓（防一刀切清仓）。复盘：12/07 买 12/08 就全卖的 500 股智谱，少赚 1.39 万 CNY。"},

            # ---- agent 仲裁（2026-12-13）：命中时让 agent 参与裁决 ----

            {"key": "arbitration.enabled", "t": "bool", "d": True,

             "label": "命中时交 agent 仲裁",

             "help": "规则命中后，让 agent 逐条裁决「维持拦截 / 放行」。**只在命中时才调 LLM**（实盘建议每 15 分钟一轮、约 32 只票，每轮都问 = 每天几千次调用）。失败（没配 key / 超时 / 输出解析不了 / 理由写不出）一律**按原判定维持**。"},

            {"key": "arbitration.allow_override", "t": "bool", "d": True,

             "label": "允许 agent 放行规则",

             "help": "打开 = agent 可以解除任何一条已命中的拦截（必须写得出具体理由，且每次放行都留痕落库）。关掉 = agent 只能发表意见，规则照旧执行。"},

            {"key": "arbitration.cache_seconds", "t": "int", "d": 7200, "lo": 0, "hi": 86400, "step": 600,

             "adv": True, "label": "仲裁结果缓存(秒)",

             "help": "同一只票、同一条规则、同一命中理由，在这段时间内不重复问模型。默认 2 小时。"},

            {"key": "arbitration.max_hits_per_call", "t": "int", "d": 20, "lo": 1, "hi": 100, "step": 1,

             "adv": True, "label": "单次仲裁最多处理几条命中",

             "help": "超出的命中按原判定维持（不放行），避免一轮几百条把 token 烧穿。"},

            {"key": "arbitration.task", "t": "str", "d": "", "adv": True,

             "label": "仲裁用模型档位",

             "help": "fast / standard / deep。**留空 = 沿用 llm.model 指定的模型**（推荐）。\n"

             "填档位名会用该档位覆盖 llm.model —— 现在三档都是 MiniMax-M3.1-Flash，\n"

             "填不填结果一样；填错名字对着 api.minimax.cn 会 400（实测）。"},

        ],

    },

    # ===================================================================

    # 选股打分机制（2026-12-15）

    # ===================================================================

    "stock_picker": {

        "label": "🎯 选股打分机制",

        "help": "把「净值/胜率证据、政策面、前景/基本面、板块轮动、技术面」合成一个分数，给出「可考虑买入 / 观望 / 不建议买」。**只给建议，绝不自动下单**。三条口径纪律：① 「高胜率」只能是回测出来的数字，样本不足 30 笔（strategy_gate 同口径）时只写「样本不足」，不给数字；② 缺数据标 missing，不拿 50 分充数；③ 数据过期（板块/因子）会显式降级并写明过期天数。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用选股机制",

             "help": "关掉后 /api/stock-picker/scan 直接返回 disabled。"},

            {"key": "weights.evidence", "t": "float", "d": 30, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：净值/胜率证据", "adv": True,

             "help": "来自**真实成交样本**（卖出笔数口径）与因子合成方向。样本不足 30 笔时该项标 missing（不占权重）。"},

            {"key": "weights.policy", "t": "float", "d": 25, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：政策面", "adv": True,

             "help": "新闻/候选池原文/研报评级里的**文本证据**。一条证据都没有时标 missing（没有证据 ≠ 没有政策）。"},

            {"key": "weights.sector", "t": "float", "d": 20, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：板块轮动", "adv": True,

             "help": "用 sector 的官方评分口径（涨幅40+资金30+涨停20+动量10）。板块数据过期会按 degraded_factor 折算并写明过期天数。"},

            {"key": "weights.fundamental", "t": "float", "d": 15, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：前景/基本面", "adv": True,

             "help": "盈利状态 + 同比 + PE/PB + 股息率。**亏损票直接 0 分**（复盘里四类买点全亏在亏损标的上）。"},

            {"key": "weights.technical", "t": "float", "d": 10, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：技术面", "adv": True,

             "help": "均线排列 + 现价位置 + 量比。"},

            {"key": "top_n", "t": "int", "d": 10, "lo": 1, "hi": 100,

             "label": "候选池条数"},

            {"key": "buy_score", "t": "float", "d": 65, "lo": 0, "hi": 100,

             "label": "买入线（总分≥）",

             "help": "总分到这个数、且没过风控闸门，才会给「可考虑买入」。"},

            {"key": "watch_score", "t": "float", "d": 45, "lo": 0, "hi": 100,

             "label": "观望线（总分≥）",

             "help": "低于这条 -> 「不建议买」。"},

            {"key": "stale_days", "t": "int", "d": 3, "lo": 0, "hi": 60,

             "label": "数据过期天数", "adv": True,

             "help": "板块/因子等数据超过这个天数没更新 -> 该分项降级（打折 + 页面写明过期）。"},

            {"key": "degraded_factor", "t": "float", "d": 0.5, "lo": 0, "hi": 1, "step": 0.05,

             "label": "过期分项折扣", "adv": True,

             "help": "过期分项乘这个系数（0.5 = 减半）。"},

            {"key": "min_trades_for_rate", "t": "int", "d": 30, "lo": 1, "hi": 500,

             "label": "谈胜率的最小样本(笔)",

             "help": "与 strategy_gate 的「交易数 <30 样本不足以谈胜率」同口径。不到这个数**不给胜率数字**。"},

            {"key": "hold_days", "t": "int", "d": 10, "lo": 1, "hi": 120,

             "label": "回测持有天数", "adv": True},

            {"key": "cost_bps", "t": "float", "d": 30, "lo": 0, "hi": 200, "step": 5,

             "label": "回测双边成本(bps)", "adv": True,

             "help": "30 bps = 0.3%（回测净收益已扣双边）。"},

            {"key": "news_window_days", "t": "int", "d": 14, "lo": 1, "hi": 90,

             "label": "政策证据窗口(天)", "adv": True},

            {"key": "min_confidence", "t": "float", "d": 0.4, "lo": 0, "hi": 1, "step": 0.05,

             "label": "给「买」建议的最低置信度", "adv": True,

             "help": "置信度 = 有真实数据的权重占比（再按降级/系统性缺失打折）。低于这条线时，「买」会降级成「观望」。"},

            {"key": "buy_max_missing_weight", "t": "float", "d": 20, "lo": 0, "hi": 100, "step": 1,

             "label": "给「买」允许的最大缺失权重", "adv": True,

             "help": "缺失的分项不参与归一（分母只算有分的项），缺项的票会被小分母放大。缺失权重合计 ≥ 这个数时不给「买」（降成观望）。默认 20 = 缺一整个分项就不给买；0 = 关掉这道闸门。"},

            {"key": "systemic_penalty", "t": "float", "d": 0.8, "lo": 0, "hi": 1, "step": 0.05,

             "label": "系统性缺失折扣", "adv": True,

             "help": "某个分项对**所有**票都不可用（数据源挂了/过期）时，把它从置信度分母剔除，但整体置信度乘这个系数。"},

            {"key": "market_rule_gate", "t": "bool", "d": True, "adv": True,

             "label": "市场规则闸门",

             "help": "某市场这条选股规则**实测**胜率低于门槛时，不给「买」建议（降成观望）。港股没有历史估值只能纯动量选股，2026-12-15 实测胜率 34.55%（55 笔、均笔 -2.88%）—— 比抛硬币还差。**没有证据不拦**（样本不足只是待验证）。"},

            {"key": "market_rule_min_win_rate", "t": "float", "d": 50, "lo": 0, "hi": 100, "step": 1,

             "label": "市场规则胜率门槛(%)", "adv": True,

             "help": "低于这个胜率的市场不给「买」建议（按各市场自己的回测数字判定）。"},

            {"key": "backtest_top_n", "t": "int", "d": 5, "lo": 1, "hi": 30,

             "label": "回测每期选几只", "adv": True},

            {"key": "momentum_days", "t": "int", "d": 60, "lo": 5, "hi": 250,

             "label": "回测动量窗口(交易日)", "adv": True},

            {"key": "backtest_start", "t": "str", "d": "", "adv": True,

             "label": "回测起始日",

             "help": "留空 = 用**最近 730 天**（代码实际行为；截面日历要够密，z 分才稳）。"

                     "填日期可改窗口。输出里会写明实际数据区间（A 股日线当前只到 2026-09-30）。"},

            {"key": "policy_keywords", "t": "str",

             "d": "政策,补贴,国产替代,专项,规划,试点,关税,出口管制,招标,订单,批复,立项", "adv": True,

             "label": "政策关键词(逗号分隔)",

             "help": "命中标题即算政策线索。**没命中不代表没政策**，只代表没有文本证据。"},

        ],

    },

    # ===================================================================

    # 选股建议留痕与事后评估（2026-12-28）

    # ===================================================================

    # ===================================================================

    # 实盘做T建议调度（2026-12-28 补：这段之前在 schema 之外 ⇒ 微信改不了）

    # ===================================================================

    "t_adv": {

        "label": "🔁 实盘做T建议",

        "help": "实盘做T**建议线程**的调度（只给建议、绝不下单）。与 paper.t_trading.enabled 无关：那个管的是**模拟盘**做T成交。默认开（2026-10-27 用户要求：只读建议不花钱不成交）。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用实盘做T建议",

             "help": "关掉后盘中不再产出做T建议（页面「⚙ 调度」是同一个复选框）"},

            {"key": "interval_minutes", "t": "int", "d": 15, "lo": 1, "hi": 240,

             "label": "做T建议间隔(分钟)",

             "help": "每轮间隔。非交易时段退避固定 5 分钟"},

        ],

    },

    # ===================================================================

    # 实例角色 / 微信通用参数 / 公众号语义检索（2026-12-28 补）

    # ===================================================================

    "instance": {

        "label": "🧭 实例角色",

        "help": "primary = 完整实例（推送/模拟盘/落库都跑）；replica = 只读调试实例（不发通知、不跑模拟盘、不失效落库）。用于「101 常驻主力 + 本机调试」双跑，避免重复推送与落库互踩。",

        "fields": [

            {"key": "role", "t": "str", "d": "primary",

             "label": "角色(primary/replica)",

             "help": "改成 replica 前先确认本机不会顶替 101 的推送职责"},

        ],

    },

    "wx": {

        "label": "💬 微信（通用参数）",

        "help": "微信通道的通用参数。对话行为的细项在「微信对话」段（wx_chat）。",

        "fields": [

            {"key": "agent_timeout", "t": "int", "d": 420, "lo": 30, "hi": 1800,

             "label": "微信 agent 超时(秒)",

             "help": "等 nanobot agent 回话的上限。调大 = 慢问题能等久一点，但微信侧本身也有 5 分钟超时"},

        ],

    },

    "mp_retrieval": {

        "label": "🔎 公众号语义检索",

        "help": "Milvus 稠密(bge-m3) + 服务端 BM25 混合检索，块级召回原文段落。**顶层段**（不是 paper.mp_retrieval）—— mp_retrieval.load_conf 读的就是顶层。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": False,

             "label": "启用语义检索",

             "help": "注入决策 = 改决策口径，默认关"},

            {"key": "milvus_uri", "t": "url", "d": "", "adv": True,

             "label": "Milvus 地址"},

            {"key": "collection", "t": "str", "d": "sa_mp_chunks", "adv": True,

             "label": "集合名"},

            {"key": "embed_model", "t": "str", "d": "bge-m3", "adv": True,

             "label": "向量模型",

             "help": "101 网关 /v1/embeddings 实测只有 bge-m3(1024 维)可用。"
                     "换成 1536 维 = 重建集合 + 重算全部向量"},

            {"key": "embed_base_url", "t": "url", "d": "", "adv": True,

             "label": "向量服务地址",

             "help": "101 网关（new-api）。留空 = 沿用 llm.base_url"},

            {"key": "embed_api_key", "t": "password", "d": "", "secret": True, "adv": True,

             "label": "向量服务 API key",

             "help": "网关 token（sk-…）。留空 = 沿用 llm.api_key"},

            {"key": "topk", "t": "int", "d": 6, "lo": 1, "hi": 30, "adv": True,

             "label": "召回条数"},

            {"key": "days", "t": "int", "d": 14, "lo": 1, "hi": 365, "adv": True,

             "label": "检索时间窗(天)"},

            {"key": "embed_batch", "t": "int", "d": 16, "lo": 1, "hi": 64, "adv": True,

             "label": "embedding 批大小",

             "help": "别调大：32 条 x 6 并发实测打出 519 次 WinError10065"},

            {"key": "embed_workers", "t": "int", "d": 3, "lo": 1, "hi": 16, "adv": True,

             "label": "embedding 并发",

             "help": "别再加，10065 就是加出来的"},

        ],

    },

    # ===================================================================

    # 港股供给冲击 / PC 微信渠道 / 技法学习 / 因子库（2026-12-28 补）

    # 这四段代码都在读，但之前**不在 schema 清单里** ⇒ 微信/页面都改不了。

    # ===================================================================

    "hk_supply": {

        "label": "🇭🇰 港股供给冲击",

        "help": "港股禁售/锁定条款扫描（HKEXnews + MinerU 解析 + LLM 抽取）。**只读、只提醒，绝不下单**。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "max_docs", "t": "int", "d": 0, "lo": 0, "hi": 50,

             "label": "每只票最多解析公告数",

             "help": "0 = 每只票全部候选都解析（不截到 3 份）"},

            {"key": "mineru_token", "t": "password", "d": "", "secret": True,

             "label": "MinerU token", "help": "解析 PDF 用；留空 = 不解析正文"},

        ],

    },

    "channels": {

        "label": "📺 PC 微信渠道采集",

        "help": "依赖本机装 PC 微信并已登录（还要注入 WeChatAppEx.exe）。**默认关** —— 没装 PC 微信就别开。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": False, "label": "启用"},

            {"key": "api_base", "t": "url", "d": "http://127.0.0.1:2026",

             "label": "采集服务地址"},

            {"key": "api_token", "t": "password", "d": "", "secret": True,

             "label": "采集服务 token"},

            {"key": "interval_minutes", "t": "int", "d": 30, "lo": 1, "hi": 1440,

             "label": "采集周期(分钟)"},

            {"key": "comments", "t": "bool", "d": True, "label": "抓评论"},

            {"key": "comment_pages", "t": "int", "d": 1, "lo": 1, "hi": 20,

             "label": "评论页数"},

            {"key": "max_new_per_sub", "t": "int", "d": 5, "lo": 1, "hi": 100,

             "label": "每个订阅最多取几条"},

            {"key": "subscriptions", "t": "list", "d": [], "label": "订阅列表"},

            {"key": "asr.enabled", "t": "bool", "d": False, "label": "语音转写"},

            {"key": "asr.provider", "t": "str", "d": "auto", "label": "ASR 服务商"},

            {"key": "asr.app_id", "t": "str", "d": "", "label": "ASR app_id"},

            {"key": "asr.api_secret", "t": "password", "d": "", "secret": True,

             "label": "ASR api_secret"},

            {"key": "asr.xfyun_base_url", "t": "url", "d": "", "label": "讯飞 base_url"},

            {"key": "asr.pd", "t": "str", "d": "finance", "label": "ASR 领域(热词)"},

            {"key": "asr.hot_words", "t": "list", "d": [], "label": "ASR 热词"},

            {"key": "asr.poll_seconds", "t": "int", "d": 15, "lo": 1, "hi": 300,

             "label": "ASR 轮询间隔(秒)"},

            {"key": "asr.max_wait", "t": "int", "d": 900, "lo": 60, "hi": 7200,

             "label": "ASR 最长等待(秒)"},

            {"key": "asr.target_rate", "t": "int", "d": 16000, "lo": 4000, "hi": 64000,

             "label": "ASR 采样率"},

            {"key": "asr.model", "t": "model", "d": "Qwen/Qwen3-Omni-30B-A3B-Instruct",

             "label": "ASR 模型"},

            {"key": "asr.api_key", "t": "password", "d": "", "secret": True,

             "label": "ASR api_key"},

            {"key": "asr.base_url", "t": "url", "d": "https://api.siliconflow.cn/v1",

             "label": "ASR base_url"},

            {"key": "asr.timeout", "t": "int", "d": 300, "lo": 30, "hi": 1800,

             "label": "ASR 超时(秒)"},

        ],

    },

    "analysis_learn": {

        "label": "🧠 分析技法学习",

        "help": "从公众号文章里 LLM 萃取「分析技法」，攒够样本后注入决策上下文。**会改 prompt 内容**（属决策口径），每轮要烧 LLM。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用"},

            {"key": "mode", "t": "str", "d": "ai", "label": "模式(ai/manual)",

             "help": "ai = 抽取后够分直接生效；manual = 只入库待人工审核"},

            {"key": "activate_score", "t": "float", "d": 7.0, "lo": 1, "hi": 10,

             "label": "生效分数线"},

            {"key": "limit", "t": "int", "d": 12, "lo": 1, "hi": 100, "label": "单轮篇数"},

            {"key": "max_chars", "t": "int", "d": 2600, "lo": 200, "hi": 20000,

             "label": "注入块字数上限"},

            {"key": "min_chars", "t": "int", "d": 1500, "lo": 200, "hi": 20000,

             "label": "文章最短字数", "help": "太短的���章抽不出技法"},

            {"key": "auto_loop", "t": "bool", "d": True, "label": "自动循环抽取"},

            {"key": "loop_interval_minutes", "t": "int", "d": 720, "lo": 30, "hi": 10080,

             "label": "自动循环间隔(分钟)"},

        ],

    },

    "factor": {

        "label": "🧮 因子库",

        "help": "横截面因子暴露（因子在同一天各票上的风格位置 + 样本内 IC 方向）。注入决策只是**第二意见**，不直接触发买卖。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True, "label": "启用因子注入"},

            {"key": "universe", "t": "str", "d": "equity_cn", "label": "股票池"},

            {"key": "pool_size", "t": "int", "d": 600, "lo": 50, "hi": 3000,

             "label": "股票池大小"},

            {"key": "lookback_days", "t": "int", "d": 460, "lo": 120, "hi": 1200,

             "label": "回看窗口(交易日)"},

            {"key": "min_bars", "t": "int", "d": 200, "lo": 60, "hi": 1000,

             "label": "最少K线根数"},

            {"key": "ic_horizon", "t": "int", "d": 1, "lo": 1, "hi": 20,

             "label": "IC 前瞻天数"},

            {"key": "ic_min_days", "t": "int", "d": 120, "lo": 30, "hi": 600,

             "label": "IC 最少样本天数"},

            {"key": "ic_min_abs", "t": "float", "d": 0.015, "lo": 0.0, "hi": 0.5,

             "label": "IC 绝对值下限"},

            {"key": "ic_min_ir", "t": "float", "d": 0.15, "lo": 0.0, "hi": 3.0,

             "label": "IC 信息比下限"},

            {"key": "z_clip", "t": "float", "d": 3.0, "lo": 1.0, "hi": 10.0,

             "label": "暴露 Z 截断"},

            {"key": "align_threshold", "t": "float", "d": 0.25, "lo": 0.0, "hi": 1.0,

             "label": "同向判定阈值"},

            {"key": "timeout", "t": "int", "d": 900, "lo": 60, "hi": 7200,

             "label": "计算超时(秒)"},

            {"key": "cache_minutes", "t": "int", "d": 30, "lo": 1, "hi": 1440,

             "label": "快照缓存(分钟)"},

            {"key": "keep_days", "t": "int", "d": 90, "lo": 7, "hi": 3650,

             "label": "快照保留天数"},

            {"key": "worker_python", "t": "str", "d": "", "label": "worker 解释器路径"},

            {"key": "hk_enabled", "t": "bool", "d": True, "label": "港股因子"},

            {"key": "hk_pool_size", "t": "int", "d": 100, "lo": 20, "hi": 1000,

             "label": "港股股票池大小"},

            {"key": "hk_lookback_days", "t": "int", "d": 365, "lo": 120, "hi": 1200,

             "label": "港股回看窗口(交易日)"},

            {"key": "hk_min_bars", "t": "int", "d": 120, "lo": 60, "hi": 1000,

             "label": "港股最少K线根数"},

            {"key": "hk_sync_minutes", "t": "int", "d": 30, "lo": 1, "hi": 1440,

             "label": "港股同步周期(分钟)"},

            {"key": "hk_strong_ratio", "t": "float", "d": 0.2, "lo": 0.0, "hi": 1.0,

             "label": "港股强信号占比"},

            {"key": "hk_medium_ratio", "t": "float", "d": 0.1, "lo": 0.0, "hi": 1.0,

             "label": "港股中信号占比"},

        ],

    },

    "picker_advice": {

        "label": "📝 建议留痕与复盘胜率",

        "help": "把每天的 buy/watch/avoid 判定**落库**，事后按 T+N 算含费收益与 alpha，回答「这套建议到底准不准」「哪个分项真的有用」。**不自动改权重** —— 报告只给人看，权重仍由你手动调。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用建议留痕"},

            {"key": "horizons", "t": "str", "d": "5,10,20",

             "label": "评估持有期(交易日,逗号分隔)",

             "help": "每条建议在这些交易日数上各算一次结果。港股按港股交易日计。"},

            {"key": "cost_bps.a.buy", "t": "float", "d": 3, "lo": 0, "hi": 100, "step": 0.5, "adv": True,

             "label": "A股买入成本(bps)",

             "help": "佣金+过户费的**估算值**，不是券商真实费率；最低佣金（5 元）未建模。"},

            {"key": "cost_bps.a.sell", "t": "float", "d": 8, "lo": 0, "hi": 100, "step": 0.5, "adv": True,

             "label": "A股卖出成本(bps)",

             "help": "佣金+过户费+印花税的估算值。"},

            {"key": "cost_bps.hk.buy", "t": "float", "d": 13, "lo": 0, "hi": 100, "step": 0.5, "adv": True,

             "label": "港股买入成本(bps)",

             "help": "港股印花税**买卖双边**都收，所以买入也不便宜。估算值。"},

            {"key": "cost_bps.hk.sell", "t": "float", "d": 13, "lo": 0, "hi": 100, "step": 0.5, "adv": True,

             "label": "港股卖出成本(bps)"},

            {"key": "min_samples", "t": "int", "d": 30, "lo": 1, "hi": 500,

             "label": "报告的最小样本(笔)",

             "help": "不足时仍给 Wilson 区间，但会标注「区间很宽，别当结论」。"},

            {"key": "max_eval", "t": "int", "d": 2000, "lo": 1, "hi": 20000, "adv": True,

             "label": "单次评估上限"}

        ],

    },

    # ===================================================================

    # 港股板块评分（2026-12-15）

    # ===================================================================

    "hk_sector": {

        "label": "🇭🇰 港股板块评分",

        "help": "港股**没有现成板块口径**：data_service 只有 A 股板块，东财也没有港股板块指数行情（只有「个股 -> 板块归属」）。所以港股板块分是**自算**的：拿我们自己的 sa_hk_kline 按板块成分等权合成板块指数，再算涨幅/量能/动量。**涨停家数不计**（港股无涨跌停），按可用权重归一 —— 与 A 股板块分**不是同一把尺子**，页面分开标注。",

        "fields": [

            {"key": "enabled", "t": "bool", "d": True,

             "label": "启用港股板块评分",

             "help": "关掉后港股不参与板块轮动分项（该项会标 missing，不是中性分）。"},

            {"key": "weights.ret", "t": "float", "d": 40, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：涨幅", "adv": True,

             "help": "板块等权指数近 N 日收益的横截面分位。"},

            {"key": "weights.amount", "t": "float", "d": 30, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：量能", "adv": True,

             "help": "板块成交额 / 近 20 日均额（**是量能，不是主力资金** —— 港股资金流拿不到）。"},

            {"key": "weights.limit_up", "t": "float", "d": 20, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：涨停家数(不参与计算)", "adv": True,

             "help": "**港股无涨跌停，这一项永远不参与计算**。保留字段只是为了和 A 股口径对照。"},

            {"key": "weights.trend", "t": "float", "d": 10, "lo": 0, "hi": 100, "step": 1,

             "label": "权重：动量", "adv": True,

             "help": "板块指数 MA20/MA60 排列（多头排列=100）。"},

            {"key": "min_members", "t": "int", "d": 3, "lo": 1, "hi": 50,

             "label": "板块最少成分股数",

             "help": "成分太少的板块**不给分**（等权指数没意义），该票的板块项标 missing。"},

            {"key": "ret_short_days", "t": "int", "d": 5, "lo": 1, "hi": 60,

             "label": "短周期涨幅(交易日)", "adv": True},

            {"key": "ret_long_days", "t": "int", "d": 20, "lo": 5, "hi": 120,

             "label": "中周期涨幅(交易日)", "adv": True},

            {"key": "ma_short", "t": "int", "d": 20, "lo": 5, "hi": 120,

             "label": "短期均线", "adv": True},

            {"key": "ma_long", "t": "int", "d": 60, "lo": 20, "hi": 250,

             "label": "长期均线", "adv": True},

            {"key": "amount_window", "t": "int", "d": 20, "lo": 5, "hi": 120,

             "label": "量能对比窗口(交易日)", "adv": True},

            {"key": "stale_days", "t": "int", "d": 3, "lo": 0, "hi": 60,

             "label": "数据过期天数", "adv": True,

             "help": "港股日线停更超过这个天数 -> 板块分降级并写明过期天数。"},

            {"key": "refresh_hours", "t": "int", "d": 24, "lo": 1, "hi": 168,

             "label": "板块归属刷新间隔(小时)", "adv": True,

             "help": "东财 WAF 对高频请求会封（sector.py 里 576 请求/日被封的教训），默认一天一轮。"},

            {"key": "max_codes", "t": "int", "d": 120, "lo": 10, "hi": 500,

             "label": "一轮最多刷多少只港股", "adv": True},

        ],

    },

}





def field_index() -> dict[tuple[str, str], dict]:

    """(段, 键) -> 字段定义。校验时用。"""

    return {(sec, f["key"]): f

            for sec, meta in SCHEMAS.items() for f in meta["fields"]}





def defaults() -> dict:

    """模式给出的默认值（与各模块 DEFAULT_* 一起构成回退链的第一环）。"""

    out: dict = {}

    for sec, meta in SCHEMAS.items():

        d: dict = {}

        for f in meta["fields"]:

            cur = d

            parts = f["key"].split(".")

            for p in parts[:-1]:

                cur = cur.setdefault(p, {})

            cur[parts[-1]] = f["d"]

        out[sec] = d

    return out





def coerce(sec: str, key: str, raw, field: dict):

    """按字段定义把页面传来的值转成正确类型；不合法抛 ValueError（→ API 400）。



    secret 字段传空串/None = **不修改**（避免前端把掩码当新值写回去，把真值弄丢）。

    返回 (value, skip) —— skip=True 表示这一项不用写。

    """

    t = field.get("t", "str")

    if field.get("secret") and (raw is None or str(raw).strip() == ""

                                or str(raw).strip().startswith("••")):

        return None, True

    if t == "bool":

        if isinstance(raw, bool):

            return raw, False

        return str(raw).strip().lower() in ("1", "true", "yes", "on"), False

    if t in ("int", "float"):

        try:

            val = int(raw) if t == "int" else float(raw)

        except (TypeError, ValueError):

            raise ValueError(f"{sec}.{key} 需要{'整数' if t == 'int' else '数字'}，"

                             f"收到 {raw!r}")

        lo, hi = field.get("lo"), field.get("hi")

        if lo is not None and val < lo:

            raise ValueError(f"{sec}.{key} 不能小于 {lo}")

        if hi is not None and val > hi:

            raise ValueError(f"{sec}.{key} 不能大于 {hi}")

        return val, False

    if t == "list":

        if isinstance(raw, list):

            items = [str(x).strip() for x in raw if str(x).strip()]

        else:

            items = [x.strip() for x in str(raw).split(",") if x.strip()]

        return items, False

    return ("" if raw is None else str(raw)), False





def schema_json() -> list[dict]:

    """给前端的模式（去掉内部字段与 hidden 字段）。"""

    out = []

    for sec, meta in SCHEMAS.items():

        out.append({

            "section": sec,

            "label": meta.get("label", sec),

            "help": meta.get("help", ""),

            "fields": [{

                "key": f["key"], "type": f.get("t", "str"),

                "label": f.get("label", f["key"]),

                "help": f.get("help", ""),

                "default": f.get("d"), "min": f.get("lo"), "max": f.get("hi"),

                "secret": bool(f.get("secret")), "adv": bool(f.get("adv")),

            } for f in meta["fields"] if not f.get("hidden")],

        })

    return out

