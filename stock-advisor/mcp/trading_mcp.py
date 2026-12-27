"""trading MCP server（stdio）—— nanobot 对话 agent 的交易查询工具。

红线：只读为主。写操作只有这几处，都由用户裁决放开：
  - watchlist_add  写 sa_watchlist 自选表（2026-11-21 放开）
  - trade_add      写 sa_trades 实盘流水（2026-12-13 用户裁决「机器人就是要实现记账」）
  - trade_delete   删 sa_trades 的一行（撤销刚记错的那笔）
  - trade_amend    **改** sa_trades 已有那一行（2026-12-13 用户裁决「除了记账还要
                   包含矫正」：agent 从截图读出的成交时刻常差几十秒，要能**改**，
                   而不是删了重记 —— 删了会把这笔挂着的截图存证一起删掉）
  - trade_set_reason 给 sa_trades 已有那一行补「人工交易理由」（2026-12-15 用户裁决
                   「每条交易记录多加一条人工交易理由，我可以通过跟微信机器人对话
                   更新这个理由」）—— **只写 reason 一列**，不改成交事实
  - price_watch_add    写 sa_price_watch 价格监控表（2026-12-24 用户裁决「机器人回答
                   能不能买时，把价格条件挂成定时任务」）—— **只挂监控**，不产生成交
  - price_watch_cancel 取消一条价格监控（同一张表，同一个裁决）
  - reentry_watch_list/cancel 清仓接回监控（2026-12-27 用户裁决「止损清空后要提醒
                   我接回去」，当天又改成「系统判断有机会就提醒」）—— 读
                   sa_reentry_watch，**只读+取消，不建不成交**
  **仍然不下单**（不碰券商）、不改配置、不 import app，其余工具全只读。
  - position_size   风险预算仓位计算（固定比例 / ATR / Kelly），算法 vendor 自
                    tradermonty/claude-trading-skills（MIT），见同目录 position_sizer.py。
                    纯计算，不联网。**输出是参考不是指令**。
  - stock_positions GET {SA_BASE}/api/holdings   真实持仓（代码/名称/股数/成本/现价/盈亏）
  - stock_watchlist GET {SA_BASE}/api/watchlist?with_quotes=1  自选+行情
  - market_quotes GET {SA_BASE}/api/quotes?codes=  实时行情（个股 + 大盘指数）
  - sector_rank    GET /api/sector/digest+status       板块轮动排名（主线候选行业）
  - stock_screen   GET /api/watchlist-ma+fundamental   自选股多因子客观筛选
  - stock_candidates GET /api/discover/candidates      挖掘候选池 + 新股（带证据）
  - trade_review   GET /api/trade-review               拟执行买卖的只读评审
  - inst_signals   GET /api/inst/signals/{code}         研报评级 + 机构/社保持仓
  - trade_set_reason PATCH /api/trades/{id}/reason      给某笔写人工交易理由
  - trade_reason_list GET /api/trade-reasons            查有理由的交易（蒸馏原料）
  - trade_lessons  GET /api/trade-lessons               查蒸馏出的交易教训
  - trade_distill  POST /api/trade-lessons/distill      立刻跑一次理由蒸馏
  - price_watch_add POST /api/price-watch                挂价格监控（定时任务）
  - price_watch_list GET /api/price-watch                查价格监控
  - price_watch_cancel DELETE /api/price-watch/{id}      取消价格监控
  - reentry_watch_list GET /api/reentry-watch              查清仓接回监控
  - reentry_watch_cancel DELETE /api/reentry-watch/{id}    取消清仓接回监控
  - market_context GET /api/market-temperature+macro   市场温度（PE 分位）+ 利率
  - chip_distribution GET /api/chip-distribution?code=  筹码/成本分布（获利比例/成本区间/筹码峰）
  - chip_pressure   GET /api/chip-pressure?code=&low=&high=
                   **区间抛压**：某个价位区间压着多少筹码（占比/股数/市值），
                   用来回答「涨到 X 元会遇到多少卖盘」
  - crypto_movers   GET /api/crypto/quotes          gate.io 股票永续 24h 异动（币圈行情）
  - crypto_links    GET /api/crypto/links           币股比价（合约 vs 关联股票的当前差距）
  - oversold_check  GET /api/oversold?code=          超跌三维度 + 周期顶部否决
                   （回答「XX 算不算超跌/跌到位没有」必须用它）
  - data_freshness  GET /api/data-freshness             数据新鲜度巡检（四张表落后几个交易日）

数据只经本机 8686（主应用），再往上是 101 —— 符合「不要直连数据源」的硬规矩。

⚠ 时间预算：nanobot 的 toolTimeout=30s。组合多个端点的工具必须自己算预算
（_Budget），不能让总时长撞上 30s，否则 agent 只看到"工具超时"。

运行：venv python（mcp 包在 nanobot venv 里），由 nanobot serve 以 stdio 拉起：
    tools.mcpServers.trading = {command: <venv>python.exe, args: [本文件]}
"""

import json
import sys
import threading
import time
from pathlib import Path

import requests
from mcp.server.fastmcp import FastMCP

SA_BASE = "http://127.0.0.1:8686"
# 2026-12-09：8 → 20。实测 /api/watchlist?with_quotes=1 在 101 上稳定 10.4~10.6s，
# 8s 超时会让 stock_watchlist 工具**每次都失败**（agent 因此看不到自选行情）。
# 上限仍低于 nanobot 的 toolTimeout=30s（~/.nanobot/config.json）。
_TIMEOUT = 20
# 2026-11-29：模型换成 MiniMax-M3.1-Flash（百万上下文），原来的 6000 字符
# 上限把「自选 54 行 + 行情」截掉大半，**美股指数行恰好在尾部被砍**——agent
# 因此误判"拿不到实时行情"并让用户截图。放宽到 40 万字符（≈10 万 token，
# 百万上下文的 1/5 以内），真截断时仍显式标注（不静默丢）。
_MAX_CHARS = 400000

# position_sizer.py 与本文件同目录（vendor 自 claude-trading-skills，纯标准库）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from position_sizer import SizingParameters, calculate_position, validate_parameters  # noqa: E402

# trade_recorder.py 同目录（记账的纯逻辑：归一/校验/查重，可离线单测）
from trade_recorder import build_payload, describe, find_duplicate  # noqa: E402
import trade_recorder  # noqa: E402

mcp = FastMCP("trading")


def _get(path: str, timeout: float | None = None) -> dict | list:
    r = requests.get(SA_BASE + path, timeout=timeout or _TIMEOUT,
                     proxies={"http": None, "https": None})
    r.raise_for_status()
    return r.json()


def _post(path: str, payload: dict) -> dict | list:
    r = requests.post(SA_BASE + path, json=payload, timeout=_TIMEOUT,
                      proxies={"http": None, "https": None})
    r.raise_for_status()
    return r.json()


def _patch(path: str, payload: dict) -> dict | list:
    r = requests.patch(SA_BASE + path, json=payload, timeout=_TIMEOUT,
                       proxies={"http": None, "https": None})
    r.raise_for_status()
    return r.json()


def _delete(path: str) -> dict | list:
    r = requests.delete(SA_BASE + path, timeout=_TIMEOUT,
                        proxies={"http": None, "https": None})
    r.raise_for_status()
    return r.json()


def _cap(obj, limit: int = _MAX_CHARS) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    if len(s) <= limit:
        return s
    return s[:limit] + f'…[截断，原 {len(s)} 字符]'


# ---------------- 同一轮重复调用去重（2026-12-13） ----------------
# 真机实测（101，21:31 那轮）：agent 问一句「全部钱买建滔积层板能不能回本」，
# 42 秒内调了 12 次工具 —— trade_review 4 次（reason 只是把用户那句话换着说法
# 重写）、holdings 6 次、account-anchors 5 次、quotes 3 次（还夹着两个畸形代码
# 00012 / 1882）。每次工具调用之后模型都要再接一轮，整轮累计超 agent_timeout
# （420s）→ 客户端先放弃 → 回退单轮 LLM → 页面显示「agent 不可用」
# （**误导**：不是服务挂了，是这一轮没在时限内收敛）。
# 这里按（工具, 参数）做短 TTL 复用：同一轮里的重复调用直接拿上次结果。
# TTL 分档：行情类 5~15s（要新），评审/持仓/账户这类 30~120s
# （trade_review 一次要取 240 根日K + 行情 + 持仓，最贵）。
_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = {
    "trade_review": 120,
    "stock_positions": 15,
    "account_summary": 15,
    "market_quotes": 5,
    "stock_watchlist": 30,
    "paper_status": 10,
    "paper_anchor": 10,
    "t_log": 30,
    "t_engine_status": 15,
    "trade_summary": 30,
    "market_context": 30,
    "chip_distribution": 120,
    "crypto_quotes": 30,
    "crypto_links": 60,
    # 超跌判定**故意不缓存**（TTL 0 ⇒ 每次现算，判定要跟最新价一致）
    "oversold_check": 0,
    "data_freshness": 30,
}


def _cached_call(kind: str, key: str, fn):
    """同参短 TTL 复用。fn 抛异常就**不缓存**（错误不该被缓存住）。"""
    ttl = _CACHE_TTL.get(kind, 0)
    if ttl <= 0:
        return fn()
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get((kind, key))
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    out = fn()
    with _CACHE_LOCK:
        _CACHE[(kind, key)] = (now, out)
        if len(_CACHE) > 256:
            for k in [k for k, (ts, _v) in list(_CACHE.items()) if now - ts > 600]:
                _CACHE.pop(k, None)
    return out


def _cached_get(kind: str, key: str, path: str, timeout: float | None = None):
    """同参短 TTL 复用（只缓存成功结果；HTTP 错误会抛出去，由调用方处理）。"""
    return _cached_call(kind, key, lambda: _get(path, timeout))


@mcp.tool()
def position_size(
    mode: str,
    account_size: float,
    entry_price: float = None,
    stop_price: float = None,
    risk_pct: float = None,
    atr: float = None,
    atr_multiplier: float = 2.0,
    win_rate: float = None,
    avg_win: float = None,
    avg_loss: float = None,
    max_position_pct: float = None,
) -> str:
    """按风险预算计算建议股数（只算数字，不是下单指令）。

    mode 三选一：
      - "fixed_fractional"：需要 entry_price + stop_price；risk_pct 默认 1（单笔风险占账户 %）。
      - "atr"：需要 entry_price + atr（ATR 波动值）；atr_multiplier 默认 2.0，止损距 = ATR×倍数。
      - "kelly"：需要 win_rate(0-1) / avg_win / avg_loss（历史胜率与盈亏比）。
    account_size = 总权益（¥）。max_position_pct 可选单票仓位上限 %。
    返回 JSON：建议股数 / 仓位金额 / 实际风险金额与占比 / 约束说明。
    """
    try:
        params = SizingParameters(
            account_size=account_size, entry_price=entry_price, stop_price=stop_price,
            risk_pct=risk_pct, atr=atr, atr_multiplier=atr_multiplier,
            win_rate=win_rate, avg_win=avg_win, avg_loss=avg_loss,
            max_position_pct=max_position_pct,
        )
        validate_parameters(params)
        result = calculate_position(params)
    except Exception as exc:  # 参数校验失败原样透传给模型
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
    result["note"] = "这是风险预算参考，不是下单指令；币种与 account_size 一致（¥）。"
    return _cap(result)


# ---------------- 工具结果瘦身（MiniMax Code 的 ToolResultArchiver 等效物） ----------------
# 实测：/api/holdings 返回 **55,668 字节**（57 行 × ~1.3KB，每行塞了整块 quote 明细），
# 原样进上下文 ≈ 18.5k token；/api/watchlist?with_quotes=1 29,538 字节 ≈ 9.8k。
# 工具结果**每轮都重发**（nanobot 把整段历史带上），一次多轮的工具循环就能把
# prompt 顶到 12 万 token → 越聊越慢、越聊越贵，最后撞 agent_timeout。
# MiniMax Code 的做法是：工具输出过大就归档/裁剪，只留模型真正要用的字段。
# 这里按工具做**字段级瘦身**（只动给模型看的那一份，网页持仓页不受影响）。
_POS_KEEP = ("code", "name", "net_shares", "avg_cost", "price", "currency",
             "market_value", "pnl", "pnl_pct", "market_value_cny", "pnl_cny",
             "breakeven_price", "recover_pct")


def _slim_positions(data):
    """持仓瘦身：每行只留模型真会引用的十几个字段 + 一个总计。"""
    rows_in = data if isinstance(data, list) else (data.get("rows") or [])
    rows = []
    mv_cny = pnl_cny = 0.0
    for r in rows_in:
        if not isinstance(r, dict):
            continue
        row = {k: r.get(k) for k in _POS_KEEP}
        q = r.get("quote") or {}
        if isinstance(q, dict):
            row["change_pct"] = q.get("change_pct")
        rows.append(row)
        v = row.get("market_value_cny")
        if isinstance(v, (int, float)):
            mv_cny += v
        v = row.get("pnl_cny")
        if isinstance(v, (int, float)):
            pnl_cny += v
    return {"summary": {"count": len(rows),
                        "market_value_cny": round(mv_cny, 2),
                        "pnl_cny": round(pnl_cny, 2)},
            "rows": rows,
            "note": "字段已精简（不含逐笔盈亏/策略明细）；要明细用网页持仓页。"}


def _slim_watchlist(data):
    """自选瘦身：每行只留 代码/名称/现价/涨跌幅（原来每行还带整块 quote）。"""
    rows_in = (data if isinstance(data, list)
               else (data.get("items") or data.get("rows") or []))
    rows = []
    for r in rows_in:
        if not isinstance(r, dict):
            continue
        q = r.get("quote") or {}
        rows.append({"code": r.get("code"), "name": r.get("name"),
                     "price": q.get("price") if isinstance(q, dict) else r.get("price"),
                     "change_pct": q.get("change_pct") if isinstance(q, dict) else None})
    return {"count": len(rows), "rows": rows}


@mcp.tool()
def stock_positions() -> str:
    """查询真实持仓（只读）：代码/名称/股数/成本/现价/盈亏。用于回答「我亏得最多的是哪只」
    或为 position_size 提供 account_size（持仓页的总资产口径）。"""
    try:
        data = _cached_get("stock_positions", "", "/api/holdings")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}: {exc}"},
                          ensure_ascii=False)
    return _cap(_slim_positions(data))


@mcp.tool()
def market_quotes(codes: str = "") -> str:
    """实时行情快照（A股/港股/美股个股 + 主要大盘指数）。

    codes 逗号分隔：A股6位(600519)、港股4-5位(02513)、美股 usXXX(usAAPL)；
    **不传 codes 时只返回大盘指数**：纳斯达克 / 标普500 / 道琼斯 / 纳斯达克100 /
    上证 / 深证 / 创业板 / 恒生 / 恒生科技。

    回答「美股行情怎么样」「明天A股大概怎么走」「某只票现在多少钱/涨多少」
    这类问题时**先调这个工具拿实时数据**，不要让用户截图或说拿不到行情。
    字段：代码 / 名称 / 现价 / 涨跌幅% / 更新时间。
    """
    try:
        data = _cached_get("market_quotes", codes.strip(),
                           f"/api/quotes?codes={codes.strip()}")
    except Exception as exc:               # noqa: BLE001
        return f"行情查询失败：{type(exc).__name__}: {exc}"
    return _cap(data)




@mcp.tool()
def oversold_check(code: str = "") -> str:
    """超跌三维度判定 + 周期顶部否决（只读）。

    code=A股6位(600839) 或 港股4-5位(00100)。回答「XX 算不算超跌」「是不是跌到位」
    「是不是被错杀」这类问题时**先调这个工具拿真实判定**，不许凭印象答。

    返回：三个维度（自身跌幅 / 同行相对 / 自身估值）各自成立与否 + 理由，
    以及**周期顶部否决**（TTM 净利在自身历史 ≥85% 分位 ⇒ 低估值是分母撑的，
    「比同行惨」与「估值便宜」都不再算错杀证据 ⇒ 超跌不成立）。

    🔴 **成立规则（照抄，别自己重算）**：超跌成立 = 自身跌幅成立 **且**
       （同行相对成立 **或** 自身估值成立）；周期顶部否决触发 ⇒ 直接不成立。
       **ok=true 就是成立、ok=false 就是不成立** —— 某个维度「不成立」不等于
       整体「不成立」（2026-12-28 实测：600839 估值维度不成立，但整体成立 75 分；
       agent 却答「不成立」⇒ 与工具自相矛盾）。
    ⚠ 口径提醒：行业字段有 48% 为空 ⇒「同行相对」对多数票是「比宽基指数跌得多」，
    不是同行业比较，转述时要带上这个限定。
    """
    code = (code or "").strip()
    if not code:
        return json.dumps({"error": "要给出代码，例如 600839（A股）或 00100（港股）"},
                          ensure_ascii=False)
    try:
        data = _cached_get("oversold_check", code, f"/api/oversold?code={code}")
    except Exception as exc:               # noqa: BLE001
        return json.dumps({"error": "超跌判定失败：%s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def data_freshness() -> str:
    """数据新鲜度巡检（只读）：A 股日K/估值 + 港股日K/估值 × 买过的票。

    回答「数据停了吗」「行情更新了没」「数据新不新鲜」这类问题时**先调这个工具**。
    返回每个市场的最近交易日、每张表的「齐全 / 停留 / 口径不适用」三档。

    ⚠ 口径：基金/ETF 没有 PE/PB/PS ⇒ 估值维度标「口径不适用」，**不是数据停留**。
    """
    try:
        data = _cached_get("data_freshness", "", "/api/data-freshness")
    except Exception as exc:               # noqa: BLE001
        return json.dumps({"error": "新鲜度查询失败：%s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def chip_distribution(code: str, days: int = 250) -> str:
    """筹码分布 / 成本分布（只读）：这只票的筹码价格分布区间。

    code=A股6位(600519) 或 港股4-5位(02513)；days=回溯交易日数，默认 250（约1年）。
    **回答时按这个顺序给结论**（前 6 项有指导意义，后面的宽区间只是参考）：
    1) shape            一句话结论（获利盘主导/套牢盘主导、平均成本与现价偏离、
                        上方第一压力区、下方最近支撑区、筹码集中度）
    2) profit_ratio     获利比例(%)
    3) avg_cost / price_vs_avg_pct   平均成本与现价偏离（负=多数人亏着）
    4) cost_core        **有效成本中枢**：覆盖 60% 筹码的**最窄连续**价格段
    5) trapped_zones / profit_zones   现价上方的套牢密集区 / 下方的获利密集区（带占比）
    6) nearest_resistance / nearest_support   上方第一压力 / 下方最近支撑
    ⚠ cost_90 / cost_70 是**分位**口径，长区间票上会被稀疏尾部拉宽到没有指导意义
    （用户 2026-12-26 原话：「90% 成本区间 5.75~9.19 这个不是说了等于白说」）——
    **不要拿它们当主要结论**；要区间就用 cost_core 与密集区分档。
    回答「XX 的筹码分布怎么样 / 获利比例多少 / 成本区间在哪 / 套牢盘在哪」
    这类问题时**先调这个工具拿真实数字**，不许凭印象答。
    要问「某个价位区间压着多少筹码 / 涨到 X 会有多少卖盘」→ 用 chip_pressure。
    ⚠ 口径：三角分布+换手率衰减的**模型估算**（前复权价），不是交易所真实持仓成本。
    """
    code = str(code or "").strip()
    if not code:
        return json.dumps({"error": "code 必填（A 股 6 位 / 港股 4-5 位）"},
                          ensure_ascii=False)
    try:
        days = max(30, min(int(days or 250), 1200))
    except (TypeError, ValueError):
        days = 250
    try:
        data = _cached_get("chip_distribution", "%s:%s" % (code, days),
                           "/api/chip-distribution?code=%s&days=%s" % (code, days),
                           timeout=50)
    except Exception as exc:           # noqa: BLE001
        # 把后端的拒绝原因原文带上（如「换手率缺失 30/40 根，拒绝计算」），
        # 否则 agent 只会看到「查询失败」四个字，没法转告用户真实原因。
        detail = ""
        resp = getattr(exc, "response", None)
        if resp is not None:
            try:
                detail = str(getattr(resp, "text", "") or "")[:160]
            except Exception:          # noqa: BLE001
                detail = ""
        return json.dumps({"error": "筹码分布查询失败：%s%s"
                          % (exc, ("（后端：%s）" % detail) if detail else "")},
                          ensure_ascii=False)
    if isinstance(data, dict):
        # curve/grid 是给前端画分布图用的（grid 上千点），别塞进模型上下文
        data = {k: v for k, v in data.items() if k not in ("curve", "grid")}
    return _cap(data)


@mcp.tool()
def chip_pattern_backtest(code: str, days: int = 750,
                           max_profit_ratio: float = 10.0,
                           drop_pct: float = 15.0,
                           horizons: str = "") -> str:
    """历史相似形态回测（只读）：历史上出现同样形态后，接下来怎么走。

    回答「这只票回本几率大不大 / 历史上这种破位跌下去后来都涨回来了吗」
    时调它 —— 用**历史形态统计**，不靠模型推演。
    形态 = 收盘破 MA5 且破 MA20 + 当时筹码获利盘 < max_profit_ratio（%）
           + 距近 lookback_high 日高点回撤 > drop_pct（%）。
    horizons = "20,60,120"（默认，看 N 个交易日后）。
    返回：命中样本数、各 horizon 的收益率分位数/最大回撤中位数/
    触及目标涨幅的概率、每个样本的日期与数值（可复现）。
    ⚠ 样本不足时后端会明确说样本不够、**不给结论**（不给不可信的百分比）——
    见到「样本不足」就如实转告用户，不要自己编一个概率。
    """
    code = str(code or "").strip()
    if not code:
        return json.dumps({"error": "code 必填（A 股 6 位 / 港股 4-5 位）"},
                          ensure_ascii=False)
    try:
        days = max(120, min(int(days or 750), 2000))
    except (TypeError, ValueError):
        days = 750
    qs = "code=%s&days=%d" % (requests.utils.quote(code), days)
    qs += "&max_profit_ratio=%s&drop_pct=%s" % (float(max_profit_ratio),
                                                 float(drop_pct))
    if horizons.strip():
        qs += "&horizons=" + requests.utils.quote(str(horizons)[:40])
    try:
        data = _cached_get("chip_pattern_backtest", "%s:%d" % (code, days),
                           "/api/chip-pattern-backtest?" + qs, timeout=200)
    except Exception as exc:           # noqa: BLE001
        detail = ""
        resp = getattr(exc, "response", None)
        if resp is not None:
            try:
                detail = str(getattr(resp, "text", "") or "")[:160]
            except Exception:          # noqa: BLE001
                detail = ""
        return json.dumps({"error": "形态回测失败：%s%s"
                           % (exc, ("（后端：%s）" % detail) if detail else "")},
                          ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def share_capital(code: str, target_mcap: float = 0.0) -> str:
    """股本与市值口径（只读）：登记总股本 / 流通股本 / 总市值。

    回答「XX 总股本多少 / 总市值多少 / 按这个目标市值该给多少股价」时调它。
    target_mcap 单位**元（原币）**，给了就同时返回按总股本口径反推的股价。
    ⚠ 口径：默认用**总股本**（含未流通老股）反推股价。用流通股本反推会系统性
    偏高（智谱实测同一目标市值：总股本口径 510.0、流通口径 945.3，高 85%）——
    这正是「目标价偏乐观」的来源，**别用流通口径当目标价**。
    """
    code = str(code or "").strip()
    if not code:
        return json.dumps({"error": "code 必填（A 股 6 位 / 港股 4-5 位）"},
                          ensure_ascii=False)
    qs = "code=" + requests.utils.quote(code)
    try:
        if target_mcap:
            qs += "&target_mcap=%s" % float(target_mcap)
    except (TypeError, ValueError):
        pass
    try:
        data = _cached_get("share_capital", "%s:%s" % (code, target_mcap),
                           "/api/share-capital?" + qs, timeout=60)
    except Exception as exc:           # noqa: BLE001
        return json.dumps({"error": "股本口径查询失败：%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def valuation_anchor(code: str, ps_low: float = 0.0, ps_high: float = 0.0,
                     revenue: float = 0.0, target_mcap: float = 0.0,
                     peer_code: str = "", peer_mcap: float = 0.0,
                     peer_revenue: float = 0.0) -> str:
    """收入 / PS 锚定（只读）：按 PS 区间反推合理市值 → 对应股价。

    典型用法：拿对标（如 Anthropic）的市值与收入算出它的 PS，再用这个 PS
    给目标公司锚定合理市值与股价 —— peer_mcap/peer_revenue 填对标数据。
    ps_low/ps_high = PS 区间；revenue = 直接给定的收入口径（原币）；
    target_mcap = 目标市值（原币），给了就返回按总股本口径反推的股价。
    返回：收入口径与来源、当前 PS、PS 区间对应的合理市值与股价区间、对标锚定结果。
    ⚠ 没有收入口径时后端会明确说「只能做市值比例→股价换算，给不出应该值多少亿」，
    见到这句就如实转告，**不要自己编一个收入或 PS**。
    """
    code = str(code or "").strip()
    if not code:
        return json.dumps({"error": "code 必填（A 股 6 位 / 港股 4-5 位）"},
                          ensure_ascii=False)
    qs = "code=" + requests.utils.quote(code)
    for k, v in (("ps_low", ps_low), ("ps_high", ps_high), ("revenue", revenue),
                 ("target_mcap", target_mcap), ("peer_mcap", peer_mcap),
                 ("peer_revenue", peer_revenue)):
        try:
            if v:
                qs += "&%s=%s" % (k, float(v))
        except (TypeError, ValueError):
            pass
    if peer_code:
        qs += "&peer_code=" + requests.utils.quote(str(peer_code)[:16])
    try:
        data = _cached_get("valuation_anchor", qs, "/api/valuation-anchor?" + qs,
                           timeout=60)
    except Exception as exc:           # noqa: BLE001
        return json.dumps({"error": "估值锚定查询失败：%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    return _cap(data)
@mcp.tool()
def chip_pressure(code: str, low: float, high: float, days: int = 250) -> str:
    """区间抛压 / 套牢盘查询（只读）：某个价位区间里压着多少筹码。

    回答「12.6 到 13.0 这段压着多少筹码 / 涨到 13 块会遇到多少卖盘 /
    这段套牢盘值多少钱 / 上方压力位在哪」这类问题时**先调这个工具**，
    不要凭印象估，也不要拿获利比例代替（那是全量口径，不是这个区间）。
    low/high 是**价格**（不是涨跌幅；涨跌幅要用上面那张抛压阶梯表）。
    返回：区间筹码占比(%)、区间均价、套牢股数、套牢市值、流通盘、
    该区间在现价上方还是下方（上方=套牢盘/解套卖压，下方=获利盘/了结压力）。
    ⚠ 口径：三角分布+换手率衰减的**模型估算**；股数由「成交量/换手率」反推
    流通盘后换算，不是交易所登记口径。
    """
    code = str(code or "").strip()
    if not code:
        return json.dumps({"error": "code 必填（A 股 6 位 / 港股 4-5 位）"},
                          ensure_ascii=False)
    try:
        lo = float(low)
        hi = float(high)
    except (TypeError, ValueError):
        return json.dumps({"error": "low/high 必须是数字（价格）"}, ensure_ascii=False)
    if not (lo > 0 and hi > 0):
        return json.dumps({"error": "low/high 都必须大于 0"}, ensure_ascii=False)
    try:
        days = max(30, min(int(days or 250), 1200))
    except (TypeError, ValueError):
        days = 250
    url = ("/api/chip-pressure?code=%s&low=%s&high=%s&days=%s"
           % (code, lo, hi, days))
    try:
        data = _cached_get("chip_pressure", "%s:%s:%s:%s" % (code, lo, hi, days),
                            url, timeout=50)
    except Exception as exc:           # noqa: BLE001
        detail = ""
        resp = getattr(exc, "response", None)
        if resp is not None:
            try:
                detail = str(getattr(resp, "text", "") or "")[:160]
            except Exception:          # noqa: BLE001
                detail = ""
        return json.dumps({"error": "区间抛压查询失败：%s%s"
                           % (exc, ("（后端：%s）" % detail) if detail else "")},
                          ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def stock_watchlist() -> str:
    """查询自选股列表与实时行情（只读），含现价/涨跌幅。用于取现价给 position_size。"""
    try:
        # 专用 28s：/api/watchlist?with_quotes=1 实测 10.5s（54 行全量行情），
        # agent 并发调工具时 app（单 worker）会排队，默认 20s 偶尔被截断。
        data = _cached_get("stock_watchlist", "",
                           "/api/watchlist?with_quotes=1", timeout=28)
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}: {exc}"},
                          ensure_ascii=False)
    return _cap(_slim_watchlist(data))


@mcp.tool()
def watchlist_add(code: str, note: str = "", keywords: str = "",
                  keywords_pos: str = "", keywords_neg: str = "") -> str:
    """把股票加入自选（本工具集唯一的写操作，只写 sa_watchlist 自选表）。
    代码格式：A股 6 位数字（300676）；港股 4-5 位数字（00700 或 700，自动补齐）。
    代码无效会返回 404 错误，把原文转告用户，不要编造股票名。
    注意：同代码已存在时不会建重复行，但**会用本次传入的备注/关键词覆盖旧值
    （传空字符串 = 清空）**——覆盖已有内容前先跟用户确认。
    keywords 是中性新闻搜索词、keywords_pos/keywords_neg 是利好/利空词
    （逗号分隔），会真实影响新闻监控抓取；用户没明说就全部留空。
    返回加入后的自选项（带实时行情），向用户复述代码+名称+现价即完成确认。"""
    payload = {"code": (code or "").strip(), "note": (note or "").strip(),
               "keywords": (keywords or "").strip(),
               "keywords_pos": (keywords_pos or "").strip(),
               "keywords_neg": (keywords_neg or "").strip()}
    if not payload["code"]:
        return json.dumps({"error": "code 不能为空"}, ensure_ascii=False)
    try:
        data = _post("/api/watchlist", payload)
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"error": detail or f"HTTP {getattr(exc.response, 'status_code', '?')}",
                           "code": payload["code"]}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}: {exc}"},
                          ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def trade_add(code: str, side: str, shares: int, price: float,
              trade_date: str = "", note: str = "", wx_img: str = "") -> str:
    """把一笔成交记进实盘流水（写 sa_trades）。

    用户裁决（2026-12-13）：**机器人要能自己记账**，不要只让他去网页点。
    code=股票代码（A股 6 位 / 港股 4-5 位数字，HK. 前缀会自动去掉）；
    side=buy（买入）或 sell（卖出）；shares=股数；price=成交价；
    trade_date=成交日期 YYYY-MM-DD（**截图上有成交时间就带 HH:MM:SS**，别丢时刻；
    留空=今天）；note=备注（建议写来源，如「微信发图录入（成交明细截图）」）；
    wx_img=微信发来的那张截图的文件名（图片块里给的那串），记账时顺手挂成存证，
    留空就不挂。

    **重复的不会记第二遍**：同日 + 同方向 + 同股数 + 同价已存在时，直接返回
    「已存在」和那笔的 id —— 告诉用户别重复录，不要硬写。
    字段看不清/缺了就报错（error 里写了缺什么），**别猜**。

    记完返回这笔的 id 与内容。把「代码/方向/股数/价/日期 + 截图已挂存证」复述给
    用户就算完成；记错了用 trade_delete 撤。
    """
    payload, err = trade_recorder.build_payload(code, side, shares, price,
                                                trade_date, note)
    if err:
        return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
    # 查重：已记过的那笔别再记一遍（那会让持仓/盈亏算错）
    try:
        rows = _get("/api/trades?code=%s&limit=100" % payload["code"])
    except Exception as exc:      # noqa: BLE001
        return json.dumps({"ok": False, "error": "查重失败：%s" % exc},
                          ensure_ascii=False)
    if isinstance(rows, dict):
        rows = rows.get("items") or []
    dup = trade_recorder.find_duplicate(rows, payload)
    if dup:
        return json.dumps({"ok": False, "skipped": True,
                           "reason": "系统里已经有这一笔了，别重复录",
                           "id": dup.get("id"),
                           "trade": trade_recorder.describe(payload)},
                          ensure_ascii=False)
    # 截图挂存证：把微信入站那张复制进存证目录（app 那边统一管目录与校验）
    if wx_img:
        try:
            ad = _post("/api/trades/evidence/adopt",
                       {"name": wx_img, "source": "wx"})
            payload["img_name"] = ad.get("name") or ""
        except requests.HTTPError as exc:
            detail = ""
            if exc.response is not None:
                try:
                    detail = exc.response.json().get("detail", "")
                except Exception:
                    detail = (exc.response.text or "")[:200]
            return json.dumps({"ok": False, "error": "截图挂存证失败：%s"
                               % (detail or getattr(exc.response, "status_code", "?")),
                               "note": "截图没挂上，这笔没记；可以先不带图记账"},
                              ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": "截图挂存证失败：%s" % exc,
                               "note": "截图没挂上，这笔没记；可以先不带图记账"},
                              ensure_ascii=False)
    try:
        data = _post("/api/trades", payload)
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(exc.response, "status_code", "?")),
                           "trade": trade_recorder.describe(payload)},
                          ensure_ascii=False)
    except Exception as exc:      # noqa: BLE001
        return json.dumps({"ok": False, "error": "主应用 8686 不可达：%s" % exc},
                          ensure_ascii=False)
    out = {"ok": True, "trade": trade_recorder.describe(payload),
           "id": data.get("id") if isinstance(data, dict) else None,
           "img_attached": bool(payload.get("img_name"))}
    if isinstance(data, dict):
        out["detail"] = data
    return _cap(out)


@mcp.tool()
def trade_delete(trade_id: int) -> str:
    """撤销刚记错的那一笔（删 sa_trades 的一行）。

    只在用户明确说「撤销/删掉刚才那笔」时调用，trade_id 用你自己刚记下的那个 id
    （trade_add 的返回值里有）。删掉的如果是带截图的记录，截图文件也会一并清掉。
    返回删除结果；id 不存在会返回 error，如实转告。
    """
    try:
        r = requests.delete(SA_BASE + "/api/trades/%d" % int(trade_id),
                            timeout=_TIMEOUT,
                            proxies={"http": None, "https": None})
        r.raise_for_status()
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "撤销失败：%s" % exc},
                          ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def trade_list(code: str = "", limit: int = 20) -> str:
    """查最近的实盘交易流水（只读），用来找到要**矫正**或撤销的那一笔 id。

    code 可留空（留空=所有股票）；limit 默认 20 笔，最多 200。
    按成交时间**新→旧**排。返回每笔的 id / 代码 / 方向 / 股数 / 价 / 成交时刻 /
    备注 / 有没有挂截图存证。
    **要改哪一笔，先查 id**，别凭印象填 trade_id。
    """
    try:
        q = "/api/trades?limit=%d" % max(1, min(int(limit or 20), 200))
        if str(code or "").strip():
            q += "&code=" + str(code).strip()
        data = _get(q)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "查交易流水失败：%s" % exc}, ensure_ascii=False)
    rows = data.get("items") if isinstance(data, dict) else data
    out = []
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        out.append({"id": r.get("id"), "code": r.get("code"),
                    "side": r.get("side"), "shares": r.get("shares"),
                    "price": r.get("price"), "trade_date": r.get("trade_date"),
                    "note": (r.get("note") or "")[:60],
                    "has_evidence": bool(r.get("img_name"))})
    return _cap(out)


@mcp.tool()
def trade_amend(trade_id: int, trade_date: str = "", delta_seconds: int = 0,
                price: float = None, shares: int = None, side: str = None,
                note: str = None, reason: str = "") -> str:
    """**矫正**已经记下的那一笔（改成交时刻/价/股数/方向/备注）——改，不是删了重记。

    什么时候用：他说「时间记错了，应该是 13:05:25」「价看错了，是 215.3 不是 215」
    「股数是 30 不是 20」「方向记反了」。
    **不要用 trade_delete 撤了再记**：删了会把这笔挂着的成交截图存证一起删掉，
    还会打乱已经报给他的 id。trade_amend 只改字段，**截图存证原样保留**。

    trade_id = 要改的那笔 id（刚记完的话就在你上一条 trade_add 的返回里；
    记不清就用 trade_list 按代码查最近几笔，别凭印象填）。
    trade_date = 新的成交时刻，四种写法都行：
        "2026-12-11 13:05:25"（整串）／"2026-12-11"（只换日期，时刻沿用原来的）
        ／"13:05:25"（只换时刻，日期沿用原来的）／"13:05"（同上）。
    delta_seconds = 相对原时刻偏移的秒数（正=往后，负=往前；与 trade_date 二选一）。
    price / shares / side / note = 要改的字段，**不改就别传**。
    reason = 改的理由（会写进留痕 data/trade_amends.jsonl）。

    系统替你把关：改完账本不合法（比如改成卖出但没那么多持股）、或和另一笔撞成
    重复（同日同向同股数同价）→ **改不动**，会把原因如实返回 —— 这时候别硬改、
    别自己编，把原因念给用户听。
    改完返回「原来 → 现在」的对照和一句中文摘要，念给用户确认。
    """
    payload = {}
    if trade_date:
        payload["trade_date"] = str(trade_date).strip()
    if delta_seconds:
        payload["delta_seconds"] = int(delta_seconds)
    if price is not None:
        payload["price"] = float(price)
    if shares is not None:
        payload["shares"] = int(shares)
    if side:
        sd = trade_recorder.norm_side(side)
        if not sd:
            return json.dumps({"ok": False,
                               "error": "方向不对：buy（买入）或 sell（卖出）"},
                              ensure_ascii=False)
        payload["side"] = sd
    if note is not None:
        payload["note"] = str(note)
    if reason:
        payload["reason"] = str(reason).strip()
    payload["source"] = "agent"
    if not any(k in payload for k in ("trade_date", "delta_seconds", "price",
                                      "shares", "side", "note")):
        return json.dumps({"ok": False,
                           "error": "没说要改什么：trade_date / delta_seconds / price / "
                                    "shares / side / note 至少给一个"},
                          ensure_ascii=False)
    try:
        data = _patch("/api/trades/%d" % int(trade_id), payload)
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(exc.response, "status_code", "?")),
                           "trade_id": trade_id},
                          ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "矫正失败：%s" % exc,
                           "trade_id": trade_id}, ensure_ascii=False)
    return _cap({"ok": True, "trade_id": trade_id,
                 "summary": data.get("summary") if isinstance(data, dict) else None,
                 "before": data.get("before") if isinstance(data, dict) else None,
                 "after": data.get("after") if isinstance(data, dict) else None,
                 "evidence_kept": bool(data.get("img_name")) if isinstance(data, dict) else False})


# ---------------- 数据查询类工具（全部只读 GET 8686） ----------------

def _news_items(rows: list, limit: int) -> str:
    """把 /api/news 行裁剪成 LLM 友好的精简列表（去 url 长串，保标题/来源/时间）。"""
    out = []
    for n in (rows or [])[:limit]:
        out.append({"code": n.get("code"), "title": (n.get("title") or "")[:90],
                    "source": n.get("source"), "media": n.get("media"),
                    "publish_time": str(n.get("publish_time") or "")[:16],
                    "sentiment": n.get("sentiment") or ""})
    return _cap(out)


@mcp.tool()
def stock_news(q: str = "", code: str = "", limit: int = 10) -> str:
    """查系统新闻库（只读）。支持关键词 q（如「降息」「智谱」「解禁」）、按持仓代码
    code 过滤（如 02513 / 00100，5 位=港股 6 位=A股）。返回标题/来源/发布时间/情绪标记。
    注意：只覆盖系统已抓取的新闻（财经媒体+公众号+模型发布动态），不是全网实时搜索。"""
    limit = max(1, min(int(limit or 10), 20))
    qs = []
    if q.strip():
        qs.append("q=" + requests.utils.quote(q.strip()))
    if code.strip():
        qs.append("code=" + code.strip())
    qs.append(f"limit={limit}")
    try:
        rows = _get("/api/news?" + "&".join(qs))
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    if isinstance(rows, dict):
        return _cap(rows)
    return _news_items(rows, limit)


@mcp.tool()
def mp_articles(q: str = "", limit: int = 8) -> str:
    """检索公众号文章库（只读）：关键词扫标题/正文/公众号名。适合查深度策略文、
    公司分析长文（比新闻更厚）。返回标题/摘要片段/公众号/发布时间。"""
    limit = max(1, min(int(limit or 8), 15))
    qs = []
    if q.strip():
        qs.append("q=" + requests.utils.quote(q.strip()))
    qs.append(f"limit={limit}")
    try:
        rows = _get("/api/mp/articles?" + "&".join(qs))
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    out = []
    for a in (rows if isinstance(rows, list) else [])[:limit]:
        out.append({"title": (a.get("title") or "")[:80],
                    "account": a.get("author") or a.get("account"),
                    "publish_time": str(a.get("publish_time") or "")[:16],
                    "digest": (a.get("summary") or a.get("digest") or "")[:150]})
    return _cap(out)


@mcp.tool()
def t_log(days: int = 1) -> str:
    """查模拟盘做 T 执行日志（只读历史）：高抛/买回/减仓等操作的成交、盈亏与原因。
    days 取 1~7（近 N 天）。这是「建议引擎执行了什么」的事实记录，不含未来建议。"""
    days = max(1, min(int(days or 1), 7))
    try:
        data = _cached_get("t_log", str(days), f"/api/t/log?days={days}")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def t_engine_status(code: str = "") -> str:
    """查实盘做T引擎状态（只读、亚秒返回）：引擎在不在跑、最近一轮判了什么、
    某票最近一次判定与原因。**判断引擎死活优先用它**，别拿 t_log 试。
    """
    code = (code or "").strip()
    try:
        data = _cached_get("t_engine_status", code,
                            "/api/t/status?code=%s&timeline=12" % code, timeout=12)
    except Exception as exc:
        return json.dumps({
            "error": "主应用 8686 不可达: %s" % type(exc).__name__,
            "hint": "读不到状态**不等于**引擎没跑；只能如实说查不到，"
                    "不许据此断言引擎没有产出建议",
        }, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def account_summary() -> str:
    """查账户真实锚点（只读）：真实现金、总参考收益、系统已录入累计盈亏与缺口。
    这是「账号实际值」口径（用户手工锚定），与系统按流水推算的值不同。"""
    try:
        data = _cached_get("account_summary", "", "/api/account-anchors")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def trade_summary() -> str:
    """查实盘操作胜率统计（只读）：择时胜率（对手盘=不动）、已实现胜率、按月分布。
    口径：买入 n×(现价−买价)、卖出 n×(卖价−现价)，>0 赢。不含投资建议。"""
    try:
        data = _cached_get("trade_summary", "", "/api/trade-snapshots/summary")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    # 胜率总览 + 最近 3 笔，防止全量 trades 撑爆上下文
    slim = {k: v for k, v in (data or {}).items() if k != "trades"}
    slim["recent_trades"] = (data.get("trades") or [])[:3]
    return _cap(slim)


@mcp.tool()
def paper_status() -> str:
    """查模拟盘运行状态（只读）：是否在跑/当前时段/下一轮/交易日判定/锚定策略状态。"""
    def _fetch():
        data = _cached_get("paper_status", "", "/api/paper/status")
        anchor = None
        try:
            anchor = _cached_get("paper_anchor", "", "/api/paper/anchor")
        except Exception:
            pass
        if isinstance(data, dict) and anchor:
            data["anchor"] = anchor
        return _cap(data)
    try:
        return _cached_call("paper_status", "", _fetch)
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)



# ---------------- 选股 / 行业 / 评审（全部只读 GET 8686） ----------------
# 2026-12-09：微信里问「最近有什么行业值得投资」「有没有值得买的股」时，agent
# 只会说"查不了" —— 因为 MCP 里根本没有这些工具，而 app.py 早就有对应端点
# （sector / discover / trade-review / inst / market-temperature）。这里把它们接出来。
#
# 红线照旧：只读、不下单、不 import app、数据只经 8686。


class _Budget:
    """一次工具调用的总时间预算（秒）—— 多端点组合时防止撞上 toolTimeout=30。"""

    def __init__(self, seconds: float):
        self.end = time.time() + float(seconds)

    def left(self) -> float:
        return max(0.5, self.end - time.time())


@mcp.tool()
def sector_rank(hours: int = 24) -> str:
    """板块轮动排名（只读）：当日主线候选行业 + 领涨/领跌板块 + 快照日期。

    回答「最近有什么行业值得投资」「哪些板块强」「资金往哪走」**必须先调它**。
    口径：score = 当日涨幅分(0-40) + 主力资金分(0-30) + 板块涨停家数分(0-20) +
    5日动量分(0-10)，是**当日横截面排序**，**不是未来涨跌预测**。
    hours=24/48/72（默认 24）：数据是收盘后采集的，盘中可能偏旧。
    返回：digest 摘要 + 快照日期 + 是否过期 + 评分口径。"""
    hours = max(1, min(int(hours or 24), 168))
    try:
        d = _get("/api/sector/digest?hours=%d" % hours, timeout=20) or {}
    except Exception as exc:
        return json.dumps({"error": "板块数据取不到: %s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    out: dict = {"digest": d.get("digest") or ""}
    try:
        st = _get("/api/sector/status", timeout=8) or {}
        health = st.get("health") or {}
        out["snapshot_date"] = health.get("latest_snap_date")
        out["stale"] = bool(health.get("stale"))
        out["stale_days"] = health.get("stale_days")
    except Exception:
        out["snapshot_date"] = None
        out["stale"] = None
    out["score_formula"] = ("涨幅分0-40 + 主力资金分0-30 + 涨停家数分0-20 + "
                            "5日动量分0-10（当日横截面排序，不是预测）")
    out["note"] = "digest 里的 ## 与表格是给模型看的，转述给用户时用自己的话说。"
    return json.dumps(out, ensure_ascii=False)


@mcp.tool()
def stock_candidates(limit: int = 8, days: int = 30) -> str:
    """系统挖掘出来的候选池 + 最近新股（只读）：每只带来源与原文证据。

    回答「最近有什么票值得看」「有没有新发现的机会」时调它。
    候选来自系统已抓取的公众号/新闻内容（**不是全网实时荐股**）；
    score 是按来源数×权重算的**关注度**，**不是上涨概率**。
    limit=1~30（默认 8）；days=最近 N 天上市（1~90）。"""
    limit = max(1, min(int(limit or 8), 30))
    days = max(1, min(int(days or 30), 90))
    try:
        rows = _get("/api/discover/candidates?status=new&limit=%d" % limit,
                    timeout=12) or {}
    except Exception as exc:
        return json.dumps({"error": "候选池取不到: %s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    items = []
    for it in ((rows.get("items") or [])[:limit]):
        ev = (it.get("evidence") or [{}])[0]
        items.append({
            "code": it.get("code"), "name": it.get("name"),
            "industry": (it.get("industry") or "")[:24],
            "score": it.get("score"), "n_sources": it.get("n_sources"),
            "sources": it.get("sources"),
            "listed_days": it.get("listed_days"), "list_date": it.get("list_date"),
            "is_new": it.get("is_new"), "is_sub_new": it.get("is_sub_new"),
            "evidence": {"title": (ev.get("title") or "")[:80],
                         "source": ev.get("source"),
                         "snippet": (ev.get("snippet") or "")[:110]},
        })
    out: dict = {"items": items, "n": len(items),
                 "note": ("score=系统关注度（来源数×权重），不是上涨概率；"
                          "候选来自系统已抓内容，不是实时荐股")}
    rt = rows.get("runtime") or {}
    out["last_run"] = rt.get("last_run")
    if rt.get("last_error"):
        out["last_error"] = str(rt.get("last_error"))[:120]
    try:
        nl = _get("/api/discover/new-listings?days=%d&limit=10" % days,
                  timeout=8) or {}
        out["new_listings"] = [
            {"code": w.get("code"), "name": w.get("name"),
             "list_date": w.get("list_date"), "listed_days": w.get("listed_days"),
             "industry": (w.get("industry") or "")[:24]}
            for w in ((nl.get("items") or [])[:10])
        ]
    except Exception:
        out["new_listings"] = []
    return json.dumps(out, ensure_ascii=False)


@mcp.tool()
def stock_screen(ma_bull: bool = False, profit_ok: bool = False,
                 growth_positive: bool = False, below_bv: bool = False,
                 div_yield_min: float = 0.0, limit: int = 8) -> str:
    """从**自选股**里按客观条件筛（只读）：均线 / 盈利 / 增长 / 破净 / 股息 / 距高点。

    回答「我的自选里有没有值得买的」「哪只站上均线了」这类问题时调它。
    条件之间是「与」的关系（同时满足）：
      ma_bull=True        要求 ma5>ma10>ma20>ma60（多头排列）
      profit_ok=True      要求 TTM 盈利
      growth_positive=True 要求 营收同比>0 且 归母净利同比>0
      below_bv=True       要求 PB<1（破净）
      div_yield_min=3.0   要求股息率 ≥ 3%
    一个条件都不传 = 返回自选全部的关键指标快照（最多 limit 条）。
    返回里每个指标都是**原值**（现价/涨跌幅/PE/均线/距高点…），照原值转述，
    **不要自己编数字，也不要编目标价或涨跌幅预测**。"""
    limit = max(1, min(int(limit or 8), 60))
    budget = _Budget(25)
    gaps: list = []

    names: dict = {}
    try:
        wl = _get("/api/watchlist?with_quotes=0", timeout=budget.left()) or []
        names = {str(w.get("code")): w.get("name") or "" for w in wl}
    except Exception as exc:
        gaps.append("自选名单取不到(%s)" % type(exc).__name__)

    try:
        ma = ((_get("/api/watchlist-ma", timeout=budget.left()) or {}).get("ma") or {})
    except Exception as exc:
        return json.dumps({"error": "均线数据取不到: %s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    try:
        fund = ((_get("/api/watchlist-fundamental", timeout=budget.left()) or {})
                .get("fund") or {})
    except Exception as exc:
        fund = {}
        gaps.append("基本面取不到(%s)" % type(exc).__name__)

    codes = sorted(set(ma) | set(fund) | set(names))
    quotes: dict = {}
    try:
        q = _get("/api/quotes?codes=" + ",".join(codes), timeout=budget.left()) or {}
        for row in (q.get("quotes") or []):
            quotes[str(row.get("code"))] = row
    except Exception as exc:
        gaps.append("行情取不到(%s)" % type(exc).__name__)

    perf: dict = {}
    if budget.left() > 6:
        try:
            p = _get("/api/watchlist-perf", timeout=budget.left()) or {}
            perf = p.get("perf") or {}
        except Exception as exc:
            gaps.append("区间表现取不到(%s)" % type(exc).__name__)

    def _bull(m: dict) -> bool:
        vals = [m.get("ma5"), m.get("ma10"), m.get("ma20"), m.get("ma60")]
        if any(v is None for v in vals):
            return False
        return vals[0] > vals[1] > vals[2] > vals[3]

    rows = []
    for code in codes:
        m = ma.get(code) or {}
        f = fund.get(code) or {}
        q = quotes.get(code) or {}
        p = perf.get(code) or {}
        rows.append({
            "code": code,
            "name": names.get(code) or q.get("name") or "",
            "price": q.get("price"), "change_pct": q.get("change_pct"),
            "ma5": m.get("ma5"), "ma20": m.get("ma20"), "ma60": m.get("ma60"),
            "ma_bull": _bull(m),
            "pe": f.get("pe"), "pb": f.get("pb"), "profit": f.get("profit"),
            "profit_ok": f.get("profit_ok"), "div_yield": f.get("div_yield"),
            "rev_yoy": f.get("rev_yoy"), "np_yoy": f.get("np_yoy"),
            "below_bv": f.get("below_bv"),
            "gap_from_high": p.get("gap"), "yoy_price": p.get("yoy"),
            "since_jan1": p.get("chg1"), "dca_ret": p.get("dca_ret"),
        })

    conds = []
    if ma_bull:
        conds.append(("ma_bull", lambda r: bool(r["ma_bull"])))
    if profit_ok:
        conds.append(("profit_ok", lambda r: bool(r.get("profit_ok"))))
    if growth_positive:
        conds.append(("growth_positive",
                      lambda r: (r.get("rev_yoy") or 0) > 0 and (r.get("np_yoy") or 0) > 0))
    if below_bv:
        conds.append(("below_bv", lambda r: bool(r.get("below_bv"))))
    dy = float(div_yield_min or 0)
    if dy > 0:
        conds.append(("div_yield_min", lambda r: (r.get("div_yield") or 0) >= dy))

    matched = [r for r in rows if all(fn(r) for _, fn in conds)]
    matched.sort(key=lambda r: (0 if r["ma_bull"] else 1,
                                 -(r.get("gap_from_high") if r.get("gap_from_high") is not None else -999),
                                 r["code"]))
    filters = {name: True for name, _ in conds}
    if dy > 0:
        filters["div_yield_min"] = dy
    return json.dumps({
        "total": len(rows), "matched": len(matched),
        "filters": filters, "items": matched[:limit], "gaps": gaps,
        "note": ("只按上面条件做客观过滤，没有打分排名；指标都是原值，照原值转述。"
                 "数据缺字段（如 growth 为 null）不算命中。"),
    }, ensure_ascii=False)


@mcp.tool()
def trade_review(code: str, side: str = "", shares: int = 0,
                 price: float = 0.0, reason: str = "") -> str:
    """对一次**拟执行**的买卖做只读评审（支持 / 谨慎 / 劝住 / 无法评审）。

    用户说「我要买/卖 X，帮我看看该不该」时**必须先调这个工具**，拿到结论再回话。
    code=股票代码；side=buy 或 sell；shares=股数、price=报价（有就给，没有就 0）；
    reason=转述他给自己的理由（如"跌得够多了"）。
    返回：verdict（support/caution/dissuade/unknown）、verdict_label（支持/谨慎/劝住/
    无法评审）、reasons（正反理由 + 什么情况会改口）、blockers（硬伤）、gaps（缺哪些数据）。
    **结论只能来自工具返回** —— 工具说无法评审就如实说，不要自己补一个结论。"""
    code = (code or "").strip()
    side = (side or "").strip().lower()
    if not code or side not in ("buy", "sell"):
        return json.dumps({"error": "需要 code 与 side=buy/sell"}, ensure_ascii=False)
    qs = "code=" + requests.utils.quote(code) + "&side=" + side
    qs += "&shares=%d&price=%s" % (max(0, int(shares or 0)), float(price or 0.0))
    if reason:
        qs += "&reason=" + requests.utils.quote(str(reason)[:200])
    # 去重键**不含 reason**：评审判决只由 code/side/shares/price + 真实行情算出，
    # reason 仅在输出里回显成「你的说法：…」（trade_review.py 的 user_reason），
    # **不进判决** —— 所以同一笔被反复问时（模型常把用户那句话换着说法重写）
    # 复用上一次的结论是对的，还省掉一次 240 根日K + 行情 + 持仓的远程取数。
    key = "%s|%s|%d|%.4f" % (code, side, max(0, int(shares or 0)),
                             float(price or 0.0))
    try:
        data = _cached_get("trade_review", key, "/api/trade-review?" + qs, timeout=20)
    except requests.HTTPError as exc:
        detail = ""
        if getattr(exc, "response", None) is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"error": detail or "HTTP %s" % getattr(exc.response, "status_code", "?"),
                           "code": code, "side": side}, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"error": "评审取不到: %s: %s" % (type(exc).__name__, exc),
                           "code": code, "side": side}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def inst_signals(code: str) -> str:
    """某只票的机构信号（只读）：券商研报评级 + 机构/社保持仓 + 指数成分。

    回答「这只票有机构买吗」「研报评级怎么样」时调它。
    ⚠ 研报是**卖方观点**（有滞后与利益倾向），机构持仓数据滞后约一个季度：
    只能当"市场共识温度计"，**不能当事实依据，更不能当买入理由**。"""
    code = (code or "").strip()
    if not code:
        return json.dumps({"error": "需要 code"}, ensure_ascii=False)
    try:
        data = _get("/api/inst/signals/" + requests.utils.quote(code), timeout=12)
    except Exception as exc:
        return json.dumps({"error": "机构信号取不到: %s: %s" % (type(exc).__name__, exc),
                           "code": code}, ensure_ascii=False)
    if not isinstance(data, dict):
        return _cap(data)
    return json.dumps({
        "code": data.get("code"), "enabled": data.get("enabled"),
        "text": data.get("text") or "",
        "note": "研报=卖方观点；机构持仓滞后约一个季度；不能当买入依据",
    }, ensure_ascii=False)


@mcp.tool()
def market_context() -> str:
    """市场温度与宏观（只读）：A股/港股 PE 十年分位温度 + 主要国债收益率。

    回答「现在是不是买点」「大盘贵不贵」「什么环境」时调它。
    温度 = PE 十年分位映射的 band（cold/常温/hot 等，带中文建议）。
    ⚠ 温度只看估值分位，**不预测涨跌**；宏观利率带数据日，转述时必须带上日期；
    返回里的表格格式请改写成短句。"""
    return _cached_call("market_context", "", _market_context_impl)


def _market_context_impl() -> str:
    out: dict = {}
    try:
        mt = _cached_get("market_context_mt", "", "/api/market-temperature", timeout=12) or {}
        d = mt.get("data") or {}
        out["as_of"] = d.get("as_of")
        out["markets"] = [
            {"label": mk.get("label"), "temp": mk.get("temp"),
             "prev_temp": mk.get("prev_temp"),
             "band": (mk.get("band") or {}).get("label"),
             "advice": (mk.get("band") or {}).get("advice")}
            for mk in (d.get("markets") or [])
        ]
    except Exception as exc:
        out["temperature_error"] = "%s: %s" % (type(exc).__name__, exc)
    try:
        macro = _cached_get("market_context_macro", "", "/api/macro/digest", timeout=8) or {}
        out["macro"] = macro.get("markdown") or ""
    except Exception as exc:
        out["macro_error"] = "%s: %s" % (type(exc).__name__, exc)
    out["note"] = ("温度=PE十年分位，不是涨跌预测；宏观摘要带数据日，转述要带日期；"
                   "表格格式自己改写成短句")
    return json.dumps(out, ensure_ascii=False)



# ---------------- 人工交易理由 + 理由蒸馏（2026-12-15） ----------------

@mcp.tool()
def trade_set_reason(reason: str, trade_id: int = None, code: str = "",
                     side: str = "") -> str:
    """**给已记的某笔成交补上「当时为什么这么做」**（人工交易理由）。

    什么时候用：他说「给这笔补个理由：因为看到花旗下调目标价」
    「刚那笔建滔的卖出，理由是止损」「#386 这笔是因为看到企稳信号」。
    **只在他明确说了理由是什么时才调** —— 不要替他编理由。

    reason = 理由原文。**照抄他的话，别替他润色、别替他补充**：
    这些原话后面要拿去蒸馏成交易教训，替他改词就等于伪造样本。
    trade_id = 要补的那笔 id。**不传就按 code 匹配最近一笔**；
    同代码有多笔时返回里会带一句提醒（挑的是哪笔），念给他听、让他确认。
    code = 股票代码（没给 id 时用它匹配）。
    side = buy / sell（有歧义时加上更准）。

    ⚠️ 这**只写理由一列**，不改成交价/股数/时刻 —— 那些用 trade_amend。
    写完把「已记到 #编号」和理由原文念给他确认，别默默吞掉。
    """
    text = str(reason or "").strip()
    if not text:
        return json.dumps({"ok": False, "error": "没说他为什么这么做，别替他编"},
                          ensure_ascii=False)
    payload = {"reason": text, "source": "agent"}
    if trade_id:
        try:
            data = _patch("/api/trades/%d/reason" % int(trade_id), payload)
        except requests.HTTPError as exc:
            detail = ""
            if exc.response is not None:
                try:
                    detail = exc.response.json().get("detail", "")
                except Exception:
                    detail = (exc.response.text or "")[:200]
            return json.dumps({"ok": False,
                               "error": detail or ("HTTP %s" % getattr(
                                   exc.response, "status_code", "?"))},
                              ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": "%s: %s"
                               % (type(exc).__name__, exc)}, ensure_ascii=False)
        return json.dumps({"ok": True, "trade_id": int(trade_id),
                           "reason": data.get("reason") or text}, ensure_ascii=False)
    payload["code"] = str(code or "").strip()
    if side:
        payload["side"] = str(side).strip()
    try:
        data = _post("/api/trades/reason", payload)
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(
                               exc.response, "status_code", "?"))},
                          ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    out = {"ok": True, "trade_id": data.get("trade_id"),
           "reason": data.get("reason") or text}
    if data.get("notice"):
        out["notice"] = data.get("notice")
    return json.dumps(out, ensure_ascii=False)


@mcp.tool()
def trade_reason_list(code: str = "", limit: int = 20) -> str:
    """查**已经写了人工理由**的交易记录（带配对后的已实现盈亏）。

    什么时候用：他说「我之前给哪些单写过理由」「这票我为什么买过」
    「看看我的理由有没有用」。
    code = 只看某只票（留空看全部）。
    返回里 closed=false 的表示还没平仓（**没有已实现结果**）。
    """
    try:
        q = "/api/trade-reasons?limit=%d" % max(1, min(int(limit or 20), 200))
        if str(code or "").strip():
            q += "&code=" + str(code).strip()
        data = _get(q)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "查交易理由失败：%s" % exc}, ensure_ascii=False)
    items = data.get("items") if isinstance(data, dict) else []
    out = []
    for r in items or []:
        if not isinstance(r, dict):
            continue
        out.append({"id": r.get("id"), "code": r.get("code"),
                    "side": r.get("side"), "shares": r.get("shares"),
                    "price": r.get("price"), "trade_date": r.get("trade_date"),
                    "reason": (r.get("reason") or "")[:200],
                    "closed": r.get("closed"),
                    "realized_pct": r.get("realized_pct")})
    return _cap({"count": len(out), "items": out})


@mcp.tool()
def trade_lessons(status: str = "", limit: int = 20) -> str:
    """查**蒸馏出来的交易教训**（从他自己手写的理由里提炼的模式）。

    什么时候用：他说「我最近学到什么」「总结一下我的交易教训」
    「之前蒸馏出来的东西还在吗」。
    status = 只看某个状态（adopted=已采纳、new=待定、rejected=已否决；留空看全部）。
    ⚠️ 只有 adopted 的会进 agent 的上下文；new/rejected 只是躺在库里。
    """
    try:
        q = "/api/trade-lessons?limit=%d" % max(1, min(int(limit or 20), 200))
        if str(status or "").strip():
            q += "&status=" + str(status).strip()
        data = _get(q)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "查交易教训失败：%s" % exc}, ensure_ascii=False)
    items = data.get("items") if isinstance(data, dict) else []
    out = []
    for r in items or []:
        if not isinstance(r, dict):
            continue
        out.append({"id": r.get("id"), "title": r.get("title"),
                    "scope": r.get("scope"), "code": r.get("code"),
                    "side": r.get("side"), "pattern": (r.get("pattern") or "")[:200],
                    "rule": (r.get("rule") or "")[:150],
                    "sample_count": r.get("sample_count"),
                    "win_count": r.get("win_count"),
                    "status": r.get("status"),
                    "lesson_date": r.get("lesson_date")})
    return _cap({"count": len(out), "items": out})


@mcp.tool()
def trade_distill() -> str:
    """**现在就跑一次**「人工理由 → 交易教训」蒸馏。

    什么时候用：他明确说「蒸馏一下」「总结我的交易教训」「看看我的理由能学到什么」。
    平时不用调 —— 系统每天收盘后会自动跑一次（默认 18:10）。
    蒸馏要有**人工理由**才有原料；一条都没有会如实说「没有可蒸馏的样本」。
    产出的教训默认是 new（待定），**要他采纳（adopted）才会进 agent 上下文**。
    """
    try:
        data = _post("/api/trade-lessons/distill", {})
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(
                               exc.response, "status_code", "?"))},
                          ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def price_watch_add(code: str, condition: str = "lte", target: float = 0.0,
                    name: str = "", note: str = "", days: int = 0) -> str:
    """给某只股票挂一个**价格监控**（真会执行的定时任务）：到价了微信提醒他。

    **什么时候必须调用**：用户问「XX 现在能不能买」，你查完真实行情后给的结论
    **带价格条件**（「基本面可以，但等跌到 12.5 元再建仓」）—— 这时**必须**把条件
    挂成监控，否则那个条件只活在那一轮对话里，用户关掉微信就再也没人检查。

    condition 只能用这四个：
      - lte       价格 ≤ target（等跌到 target 再买；最常用）
      - gte       价格 ≥ target（等涨到 target 再卖/止盈）
      - pct_drop  较**建监控时的现价**下跌 target%（target 是百分比，1~100）
      - pct_rise  较**建监控时的现价**上涨 target%（target 是百分比，1~100）

    target 的单位跟着 condition 走：lte/gte 是**价格**（元/港元），pct_* 是**百分比**。
    note：把条件**原话**写进来（用户说的、或你给的理由），**不要润色**。
    days：有效天数，0 = 用配置默认（30 天）。

    幂等：同一只票 + 同一条件 + 同一目标已有监控时不会重复创建。
    **只提醒，绝不下单**（不碰券商、不产生任何成交）。
    """
    payload = {"code": code, "condition": condition, "target": target,
               "name": name, "note": note, "days": days, "source": "wx"}
    try:
        data = _post("/api/price-watch", payload)
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(
                               exc.response, "status_code", "?"))},
                          ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    out = {
        "ok": True,
        "watch_id": data.get("id"),
        "code": data.get("code"),
        "name": data.get("name"),
        "condition": data.get("condition"),
        "condition_text": data.get("condition_text"),
        "target": data.get("target"),
        "current_price": data.get("current_price"),
        "expires_at": data.get("expires_at"),
        "already_existed": bool(data.get("already")),
        "triggered_immediately": bool(data.get("triggered")),
        "notice": data.get("notice") or "",
        "note": "已挂上价格监控，到价会微信提醒（只提醒，不下单）",
    }
    return _cap(out)


@mcp.tool()
def price_watch_list(status: str = "active", limit: int = 20) -> str:
    """查价格监控（定时任务）清单。

    status：active（默认，还在盯） | triggered（已命中） | expired（过期） |
            cancelled（已取消） | 空字符串 = 全部。
    回答「我挂着哪些监控」「之前提醒我买的那只到了没」时先调它，
    别凭记忆编 —— 也避免重复挂同样的监控。
    """
    q = "/api/price-watch?status=%s&limit=%d" % (str(status or ""), int(limit or 20))
    try:
        data = _cached_get("price_watch_list", q, q)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "查价格监控失败：%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    items = []
    for it in (data.get("items") or []) if isinstance(data, dict) else []:
        items.append({
            "watch_id": it.get("id"),
            "code": it.get("code"),
            "name": it.get("name"),
            "condition": it.get("condition"),
            "condition_text": it.get("condition_text"),
            "target": it.get("target"),
            "price": it.get("price"),
            "change_pct": it.get("change_pct"),
            "status": it.get("status"),
            "note": it.get("note"),
            "created_at": str(it.get("created_at") or ""),
            "expires_at": str(it.get("expires_at") or ""),
        })
    return _cap({"count": len(items), "items": items,
                 "note": "监控命中后会自动推一条微信提醒（只提醒，不下单）"})


@mcp.tool()
def reentry_watch_list(status: str = "active", limit: int = 20) -> str:
    """查**清仓接回监控**清单（止损清空后自动立的接回监控）。

    什么时候用：
      - 用户问「我清仓的那只还盯着吗」「接回监控有哪些」→ 调它；
      - 用户说「跌到 X 提醒我买回来」而那只票是清仓状态 → 先查它，
        已有就不要重复说「已经挂着」却没告诉用户它在盯；
      - 用户问「之前提醒我接回来的是哪只」「为什么没提醒我」→ 调它，
        **verdict_action / verdict_why 就是答案**（每轮判定都落库了）。

    status：active（默认，还在盯） | triggered（历史遗留口径） | expired |
            cancelled | 空字符串 = 全部。

    🔴 触发条件（2026-12-27 用户改口径）：**实盘选股判「可考虑新建仓」且分时
    确认止跌** —— 不是「跌到某个价就提醒」。接回位（清仓当天筹码分布算的）
    **只作参考信息**，别拿它当触发依据。
    **只提醒，绝不下单**。
    """
    q = "/api/reentry-watch?status=%s&limit=%d" % (str(status or ""), int(limit or 20))
    try:
        data = _cached_get("reentry_watch_list", q, q)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "查接回监控失败：%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    items = []
    for it in (data.get("items") or []) if isinstance(data, dict) else []:
        items.append({
            "watch_id": it.get("id"),
            "code": it.get("code"),
            "name": it.get("name"),
            "target": it.get("target"),
            "target_low": it.get("target_low"),
            "target_high": it.get("target_high"),
            "target_src": it.get("target_src"),
            "price": it.get("price"),
            "change_pct": it.get("change_pct"),
            "loss_cny": it.get("loss_cny"),
            "clear_price": it.get("clear_price"),
            "clear_date": it.get("clear_date"),
            "status": it.get("status"),
            "note": it.get("note"),
            # 🔴 判定结果（每轮落库）—— 用户问「为什么没提醒」时靠这几列回答
            "verdict_action": it.get("verdict_action"),
            "verdict_score": it.get("verdict_score"),
            "verdict_conf": it.get("verdict_conf"),
            "verdict_why": it.get("verdict_why"),
            "last_triggered_at": str(it.get("last_triggered_at") or ""),
            "cooldown_days": it.get("cooldown_days"),
            "created_at": str(it.get("created_at") or ""),
            "expires_at": str(it.get("expires_at") or ""),
        })
    return _cap({"count": len(items), "items": items,
                 "note": "系统判断「可考虑新建仓」且确认止跌时会自动推微信提醒"
                         "（只提醒，不下单）"})


@mcp.tool()
def reentry_watch_cancel(watch_id: int) -> str:
    """取消一个**清仓接回监控**（不再盯这只票的接回时机）。

    watch_id 从 reentry_watch_list 拿。取消后不会再推提醒。
    """
    try:
        data = _delete("/api/reentry-watch/%d" % int(watch_id))
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(
                               exc.response, "status_code", "?"))},
                          ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    return _cap({"ok": True, "watch_id": int(watch_id),
                 "note": "已取消接回监控，不再提醒"})


@mcp.tool()
def price_watch_cancel(watch_id: int) -> str:
    """取消一个价格监控（不再盯这个条件）。

    watch_id 从 price_watch_list 拿。取消后不会再推提醒。
    """
    try:
        data = _delete("/api/price-watch/%d" % int(watch_id))
    except requests.HTTPError as exc:
        detail = ""
        if exc.response is not None:
            try:
                detail = exc.response.json().get("detail", "")
            except Exception:
                detail = (exc.response.text or "")[:200]
        return json.dumps({"ok": False,
                           "error": detail or ("HTTP %s" % getattr(
                               exc.response, "status_code", "?"))},
                          ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": "%s: %s"
                           % (type(exc).__name__, exc)}, ensure_ascii=False)
    return _cap(data)


# ---------------- 币圈（gate.io 股票永续）—— 2026-12-23 ----------------
# 背景：微信里问「币圈/合约/USDT/永续/币股差多少」时，agent 答「我这边没有币圈
# 行情的接口」—— 那是**工具面**的缺口，不是系统没有数据：crypto_watch.py 一直在
# 抓 gate.io 股票永续 24h 并推微信（🪙 币圈异动），但只做后台推送，没暴露成
# 只读工具。现在补上：agent 自己就能查，不再说"查不了"。
#
# 口径（必须随数据一起转告）：gate.io 的**股票永续**合约价格锚定美股/港股现货，
# 7×24 连续交易（与 A 股休市无关），**只作趋势参考**，不是现货报价。


def _crypto_match(items, key):
    """按合约名 / 股票代码挑出目标合约。返回 (命中的行, 是否命中)。

    容错三级：① 合约名精确（大小写不敏感）② 合约名包含 ③ 股票代码等于。
    agent 常常只说「zhipu」或者干脆给股票代码「02513」——只做精确匹配会返回
    空列表，它就会把「没匹配上」误判成「查不到币圈数据」，又回到那句
    「我这边没有币圈接口」。所以这里宁可放宽，也不要返回空。
    """
    k = (key or "").strip().upper()
    if not k:
        return list(items), False
    for pred in (
        lambda i: str(i.get("contract") or "").upper() == k,
        lambda i: k in str(i.get("contract") or "").upper(),
        lambda i: k == str(i.get("stock_code") or ""),
    ):
        hit = [i for i in items if pred(i)]
        if hit:
            return hit, True
    return [], False


@mcp.tool()
def crypto_movers(contract: str = "", threshold_pct: float = 3.0, limit: int = 12) -> str:
    """币圈异动（只读）：gate.io 股票永续合约的 24h 行情 + 关联的股票。

    数据源 gate.io（api.gateio.ws）**股票永续**，7×24 连续交易，与 A 股休市无关；
    永续价格锚定现货，**只作趋势参考**，不是现货报价。

    contract 非空只查该合约（如 MINIMAX_USDT、ZHIPU_USDT，大小写不敏感；
    也接受只写一段（zhipu）或直接写股票代码（02513））；**点名了合约就不套阈值**；
    threshold_pct=0 取全部，否则只留 |24h涨跌| ≥ 阈值的（默认 3%，与系统告警阈值一致）；
    limit 默认按波动绝对值从大到小取前 12 条。

    回答「币圈现在怎么样」「某合约跌了多少」「今天币圈有什么异动」时**先调这个**，
    **不要再说「没有币圈接口」** —— gate.io 的数据一直在跑。
    字段：合约/名称/关联股票代码/现价(USDT)/24h涨跌%/24h高/24h低/24h成交额/更新时间。
    """
    c = (contract or "").strip().upper()
    try:
        data = _cached_get("crypto_quotes", c, "/api/crypto/quotes")
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "币圈行情查询失败：%s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    all_items = list((data.get("items") or [])) if isinstance(data, dict) else []
    items = all_items
    if c:
        items, hit = _crypto_match(all_items, c)
        if not hit:
            return json.dumps({"error": "没有匹配的币圈合约：%s" % c,
                               "available": [i.get("contract") for i in all_items],
                               "hint": "合约名大小写不敏感；也可以直接给股票代码"},
                              ensure_ascii=False)
    thr = abs(float(threshold_pct or 0))
    # 明确点名了某个合约时**不套阈值**：否则「某合约跌了多少」会因为波动不到 3%
    # 而返回空列表，agent 又会把它误判成「查不到」。
    if thr > 0 and not c:
        items = [i for i in items if abs(float(i.get("change_pct") or 0)) >= thr]
    items.sort(key=lambda i: abs(float(i.get("change_pct") or 0)), reverse=True)
    items = items[: max(1, min(int(limit or 12), 50))]
    rows = [{"contract": i.get("contract"), "name": i.get("name"),
             "stock_code": i.get("stock_code"), "last": i.get("last"),
             "change_pct": i.get("change_pct"), "high_24h": i.get("high_24h"),
             "low_24h": i.get("low_24h"), "vol_quote": i.get("vol_quote"),
             "ts": i.get("ts")} for i in items]
    return _cap({"source": (data.get("source") if isinstance(data, dict) else "") or "gate.io 股票永续",
                 "updated_at": data.get("updated_at") if isinstance(data, dict) else "",
                 "count": len(rows), "items": rows,
                 "note": "gate.io 股票永续 24h，7×24 连续交易（与 A 股休市无关），价格锚定现货，仅趋势参考"})


@mcp.tool()
def crypto_links(contract: str = "") -> str:
    """币股比价（只读）：永续合约 vs 关联股票的**当前差距**与历史关系。

    每个配了股票的合约返回：关联股票现价与涨跌、**当前比价**（股票收盘/合约收盘）、
    比价中位（近 30 日）、**比价偏离%**（现比价 vs 中位，>0 = 股票相对合约偏贵）、
    日涨跌相关系数 corr、beta、样本天数、统计日期。

    回答「币圈的价格和股票价格现在差多少」「合约和股票脱锚了吗」**用这个**。
    口径：比价是两边**同一日**的收盘价之比，不是实时价差。
    """
    c = (contract or "").strip().upper()
    try:
        data = _cached_get("crypto_links", c, "/api/crypto/links")
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": "币股比价查询失败：%s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
    all_items = list((data.get("items") or [])) if isinstance(data, dict) else []
    items = all_items
    if c:
        items, hit = _crypto_match(all_items, c)
        if not hit:
            return json.dumps({"error": "没有匹配的币股比价合约：%s" % c,
                               "available": [i.get("contract") for i in all_items],
                               "hint": "合约名大小写不敏感；也可以直接给股票代码"},
                              ensure_ascii=False)
    rows = []
    for i in items:
        st = dict(i.get("stats") or {})
        st.pop("series", None)          # 31 天双线序列不进模型上下文（省 token）
        rows.append({"contract": i.get("contract"), "stock_code": i.get("stock_code"),
                     "label": i.get("label"), "quote": i.get("quote"), "stats": st})
    return _cap({"count": len(rows), "items": rows,
                 "note": "比价 = 同日股票收盘/合约收盘；偏离% = 现比价 vs 近30日中位，>0 = 股票相对合约偏贵"})


if __name__ == "__main__":
    mcp.run()
