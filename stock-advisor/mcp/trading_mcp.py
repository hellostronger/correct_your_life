"""trading MCP server（stdio）—— nanobot 对话 agent 的交易查询工具。

红线（2026-11-21 用户裁决放开一处）：只读为主，**唯一写操作 = watchlist_add**
  （写 sa_watchlist 自选表）。不下单、不改配置、不 import app，其余工具仍全只读。
  - position_size   风险预算仓位计算（固定比例 / ATR / Kelly），算法 vendor 自
                    tradermonty/claude-trading-skills（MIT），见同目录 position_sizer.py。
                    纯计算，不联网。**输出是参考不是指令**。
  - stock_positions GET {SA_BASE}/api/holdings   真实持仓（代码/名称/股数/成本/现价/盈亏）
  - stock_watchlist GET {SA_BASE}/api/watchlist?with_quotes=1  自选+行情
  - market_quotes GET {SA_BASE}/api/quotes?codes=  实时行情（个股 + 大盘指数）
数据只经本机 8686（主应用），再往上是 101 —— 符合「不要直连数据源」的硬规矩。

运行：venv python（mcp 包在 nanobot venv 里），由 nanobot serve 以 stdio 拉起：
    tools.mcpServers.trading = {command: <venv>python.exe, args: [本文件]}
"""

import json
import sys
from pathlib import Path

import requests
from mcp.server.fastmcp import FastMCP

SA_BASE = "http://127.0.0.1:8686"
_TIMEOUT = 8
# 2026-11-29：模型换成 MiniMax-M3.1-Flash（百万上下文），原来的 6000 字符
# 上限把「自选 54 行 + 行情」截掉大半，**美股指数行恰好在尾部被砍**——agent
# 因此误判"拿不到实时行情"并让用户截图。放宽到 40 万字符（≈10 万 token，
# 百万上下文的 1/5 以内），真截断时仍显式标注（不静默丢）。
_MAX_CHARS = 400000

# position_sizer.py 与本文件同目录（vendor 自 claude-trading-skills，纯标准库）
sys.path.insert(0, str(Path(__file__).resolve().parent))
from position_sizer import SizingParameters, calculate_position, validate_parameters  # noqa: E402

mcp = FastMCP("trading")


def _get(path: str) -> dict | list:
    r = requests.get(SA_BASE + path, timeout=_TIMEOUT,
                     proxies={"http": None, "https": None})
    r.raise_for_status()
    return r.json()


def _post(path: str, payload: dict) -> dict | list:
    r = requests.post(SA_BASE + path, json=payload, timeout=_TIMEOUT,
                      proxies={"http": None, "https": None})
    r.raise_for_status()
    return r.json()


def _cap(obj, limit: int = _MAX_CHARS) -> str:
    s = json.dumps(obj, ensure_ascii=False, default=str)
    if len(s) <= limit:
        return s
    return s[:limit] + f'…[截断，原 {len(s)} 字符]'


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


@mcp.tool()
def stock_positions() -> str:
    """查询真实持仓（只读）：代码/名称/股数/成本/现价/盈亏。用于回答「我亏得最多的是哪只」
    或为 position_size 提供 account_size（持仓页的总资产口径）。"""
    try:
        data = _get("/api/holdings")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}: {exc}"},
                          ensure_ascii=False)
    return _cap(data)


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
        data = _get(f"/api/quotes?codes={codes.strip()}")
    except Exception as exc:               # noqa: BLE001
        return f"行情查询失败：{type(exc).__name__}: {exc}"
    return _cap(data)


@mcp.tool()
def stock_watchlist() -> str:
    """查询自选股列表与实时行情（只读），含现价/涨跌幅。用于取现价给 position_size。"""
    try:
        data = _get("/api/watchlist?with_quotes=1")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}: {exc}"},
                          ensure_ascii=False)
    return _cap(data)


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
        data = _get(f"/api/t/log?days={days}")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def account_summary() -> str:
    """查账户真实锚点（只读）：真实现金、总参考收益、系统已录入累计盈亏与缺口。
    这是「账号实际值」口径（用户手工锚定），与系统按流水推算的值不同。"""
    try:
        data = _get("/api/account-anchors")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    return _cap(data)


@mcp.tool()
def trade_summary() -> str:
    """查实盘操作胜率统计（只读）：择时胜率（对手盘=不动）、已实现胜率、按月分布。
    口径：买入 n×(现价−买价)、卖出 n×(卖价−现价)，>0 赢。不含投资建议。"""
    try:
        data = _get("/api/trade-snapshots/summary")
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    # 胜率总览 + 最近 3 笔，防止全量 trades 撑爆上下文
    slim = {k: v for k, v in (data or {}).items() if k != "trades"}
    slim["recent_trades"] = (data.get("trades") or [])[:3]
    return _cap(slim)


@mcp.tool()
def paper_status() -> str:
    """查模拟盘运行状态（只读）：是否在跑/当前时段/下一轮/交易日判定/锚定策略状态。"""
    try:
        data = _get("/api/paper/status")
        anchor = None
        try:
            anchor = _get("/api/paper/anchor")
        except Exception:
            pass
        if isinstance(data, dict) and anchor:
            data["anchor"] = anchor
    except Exception as exc:
        return json.dumps({"error": f"主应用 8686 不可达: {type(exc).__name__}"}, ensure_ascii=False)
    return _cap(data)


if __name__ == "__main__":
    mcp.run()
