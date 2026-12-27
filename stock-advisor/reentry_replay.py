# -*- coding: utf-8 -*-
"""00100 接回提醒：把两道闸按历史日期逐日回放。

口径（与线上完全一致）：
  第一道闸 = 实盘 stock_picker 判「可考虑新建仓」(buy)
  第二道闸 = 分时止跌确认 (t_trading.stabilizing, n=6)
另外附旧口径对照（现价 <= 接回位 116 且止跌），看新口径到底抓没抓到 11-26。
"""
import os, sys, datetime as dt

sys.path.insert(0, "/opt/stock-advisor")
import psycopg2, psycopg2.extras
import yaml

import stock_picker as SP
import t_trading as TT
import watch_fluct as WF
import watch_fundamental as WFUND
import reentry_watch as RW

CODE = os.environ.get("REPLAY_CODE") or (sys.argv[1] if len(sys.argv) > 1 else "00100")
NAME = os.environ.get("REPLAY_NAME") or (sys.argv[2] if len(sys.argv) > 2 else "MINIMAX-W")
OLD_TARGET = float(os.environ.get("REPLAY_TARGET") or 116.0)
DAYS = (os.environ.get("REPLAY_DAYS") or
        "2026-11-18,2026-11-19,2026-11-20,2026-11-23,2026-11-24,"
        "2026-11-25,2026-11-26,2026-11-27,2026-12-01,2026-12-04,"
        "2026-12-08,2026-12-11,2026-12-24,2026-12-25").split(",")


def db_conf():
    conf = {"host": os.environ.get("DB_HOST", "127.0.0.1"),
            "port": int(os.environ.get("DB_PORT", "5432")),
            "user": os.environ.get("DB_USERNAME", "postgres"),
            "password": os.environ.get("DB_PASSWORD", ""),
            "dbname": os.environ.get("DB_DATABASE", "postgres")}
    p = "/opt/.env"
    if os.path.exists(p):
        for line in open(p, encoding="utf-8").read().splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip()
            m = {"DB_HOST": "host", "DB_PORT": "port", "DB_USERNAME": "user",
                 "DB_PASSWORD": "password", "DB_DATABASE": "dbname"}
            if k in m:
                conf[m[k]] = int(v) if k == "DB_PORT" else v
    return conf


conn = psycopg2.connect(connect_timeout=30, **db_conf())
cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def q(sql, params=None):
    c2 = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        c2.execute(sql, params or ())
        return [dict(r) for r in c2.fetchall()]
    finally:
        try:
            c2.close()
        except Exception:
            pass


CONF = yaml.safe_load(open("/opt/stock-advisor/config.yaml", encoding="utf-8")) or {}
PICK = SP.conf_of(CONF.get("stock_picker") or {})
RISK = CONF.get("risk") or {}

# ---- 只能取到当前值的部分（报告里要标注） ----
BOARDS = []
try:
    import sector as sector_mod
    r = sector_mod.stock_board_exposure([CODE]) or {}
    BOARDS = (r.get(CODE) or {}).get("boards") or []
except Exception as exc:
    print("[板块归属取不到] %s: %s" % (type(exc).__name__, exc))

SECTOR_SCORES = {}
try:
    import hk_sector
    _b = hk_sector.load_board_scores(
        lambda: psycopg2.connect(connect_timeout=30, **db_conf()),
        CONF.get("hk_sector") or {}) or {}
    SECTOR_SCORES = _b.get("scores") or {}
except Exception as exc:
    print("[港股板块分取不到] %s: %s" % (type(exc).__name__, exc))

FUND = {}
try:
    import market_data
    _q = market_data.service_get("/quote", {"symbols": "hk00100"}, 30).get("quotes", {}).get("hk00100", {})
    _d = {}
    try:
        _d = market_data.service_get("/dividend", {"codes": CODE}, 45).get("dividends", {}).get(CODE) or {}
    except Exception:
        pass
    FUND = WFUND.fundamental_row(_q, _d)
except Exception as exc:
    print("[基本面取不到] %s: %s" % (type(exc).__name__, exc))

NEWS_DAYS = int(PICK.get("news_window_days") or 14)

# ---- 实验开关：把「政策/利好」这条证据通道接通，看分数会变成多少 ----
# ⚠️ 下面是**假设性修正**，用来量化「如果修好会怎样」，不代表系统现在的口径。
POLICY_FIX = os.environ.get("REPLAY_POLICY_FIX") == "1"
POLICY_KEYWORDS = [
    "政策", "国务院", "发改委", "工信部", "十五五", "人工智能", "AI", "大模型",
    "算力", "信创", "国产替代", "自主可控", "恒生科技", "恒生互联网", "港股通",
    "指数", "成分股", "纳入", "扩容", "调入", "南向资金", "ETF",
]
# 标题里明确的利好表述（B站情绪标注经常把这些标成 neg）
BULLISH_WORDS = [
    "涨超", "领涨", "大涨", "走强", "再涨", "拉升", "创新高", "新高", "反弹",
    "扩容", "纳入", "成分股", "调入", "获批", "中标", "达成战略合作", "利好",
    "回购", "增持", "净买入", "批准", "落地", "提振", "回暖",
]


def replay(day):
    day = str(day)
    nxt = (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
    o = {"day": day}

    bars = q("SELECT trade_date, close FROM sa_hk_kline "
             "WHERE code=%s AND trade_date <= %s ORDER BY trade_date", (CODE, day))
    if not bars:
        return None
    closes = [float(b["close"]) for b in bars]
    price = float(bars[-1]["close"])
    ma = dict(("ma%d" % n, WF.ma_last(closes, n)) for n in (5, 10, 20, 30, 60))
    o["price"] = price
    o["ma"] = ma

    fac = {}
    try:
        fr = q("SELECT run_id, as_of FROM sa_factor_run WHERE universe='equity_hk' "
               "AND as_of <= %s AND status IS DISTINCT FROM 'error' "
               "ORDER BY as_of DESC, created_at DESC LIMIT 1", (day,))
        if fr:
            fc = q("SELECT composite, confidence, n_used, n_alphas FROM sa_factor_code "
                   "WHERE run_id=%s AND code=%s", (fr[0]["run_id"], CODE))
            if fc:
                fac = dict(fc[0])
                fac["as_of"] = str(fr[0]["as_of"])
    except Exception as exc:
        print("[因子取不到] %s" % exc)
    o["factor"] = fac

    tr = q("SELECT code, trade_date, side, shares, price FROM sa_trades "
           "WHERE trade_date <= %s ORDER BY code, trade_date", (day,))
    tw = SP.compute_trade_wins(tr, PICK).get(CODE) or {}
    o["tw"] = tw

    since = (dt.date.fromisoformat(day) - dt.timedelta(days=NEWS_DAYS)).isoformat()
    news = q("SELECT n.title, n.source, n.media, n.publish_time, n.sentiment "
             "FROM sa_news n LEFT JOIN sa_news_related r ON r.url=n.url "
             "WHERE (n.code=%s OR r.code=%s) AND n.publish_time IS NOT NULL "
             "AND n.publish_time >= %s AND n.publish_time <= %s "
             "ORDER BY n.publish_time DESC LIMIT 400",
             (CODE, CODE, since, day + " 23:59:59"))
    nlist = [{"title": n["title"] or "", "source": n["source"] or "", "media": n["media"] or "",
              "publish_time": n["publish_time"].isoformat() if n["publish_time"] else "",
              "sentiment": n["sentiment"] or "", "url": ""} for n in news]
    if POLICY_FIX:
        for x in nlist:
            t = x["title"]
            hit_kw = [k for k in POLICY_KEYWORDS if k in t]
            bull = [w for w in BULLISH_WORDS if w in t]
            if bull:
                # 原标注是 neg（常见：B站视频在吐槽高位风险）→ 修正为 pos
                if x["sentiment"] in ("neg", "负面", "利空"):
                    x["sentiment_fix"] = "neg->pos（标题含 %s）" % bull[0]
                x["sentiment"] = "pos"
            x["policy_kw"] = hit_kw
        PICK["policy_keywords"] = POLICY_KEYWORDS
    o["n_news"] = len(nlist)
    o["n_fix"] = len([x for x in nlist if x.get("sentiment_fix")])

    ctx = {
        "as_of": day,
        "codes": {CODE: {
            "name": NAME,
            "quote": {"price": price, "updated_at": day + " 16:00:00", "volume": None},
            "fund": FUND,
            "ma": ma,
            "boards": BOARDS,
            "factor": fac,
            "policy": {"news": nlist, "evidence": [], "hits": [], "rating": ""},
            "trade_win": tw,
        }},
        "universe": [CODE],
        "universe_meta": {"n_candidates": 0},
        "market": {},
        "sector": {"as_of": "", "stale": False, "stale_days": 0, "hk": {}},
        "sector_scores": SECTOR_SCORES,
        "holdings": {}, "themes": {},
        "risk_conf": RISK,
        "health": {}, "win_rate": {}, "backtest": None,
    }
    res = SP.build_result(ctx, PICK)
    cand = (res.get("candidates") or [{}])[0]
    o["action"] = cand.get("action")
    o["score"] = cand.get("total")
    o["confidence"] = cand.get("confidence")
    o["comps"] = cand.get("components")
    o["reasons"] = cand.get("reasons")
    o["gates"] = cand.get("gates")
    o["health"] = res.get("data_health")

    mins = q("SELECT bar_time, open, high, low, close, volume FROM sa_kline_minute "
             "WHERE code=%s AND bar_time >= %s AND bar_time < %s ORDER BY bar_time",
             (CODE, day, nxt))
    mb = [{"datetime": m["bar_time"].strftime("%Y%m%d%H%M"),
           "open": float(m["open"] or 0), "high": float(m["high"] or 0),
           "low": float(m["low"] or 0), "close": float(m["close"] or 0),
           "volume": float(m["volume"] or 0)} for m in mins]
    o["n_minute"] = len(mb)
    if len(mb) >= 7:
        ok, why = TT.stabilizing(mb, n=6)
        o["stab_close"] = (ok, why)
        hits = []
        for i in range(7, len(mb) + 1):
            o2, w2 = TT.stabilizing(mb[:i], n=6)
            if o2:
                hits.append((mb[i - 1]["datetime"], w2))
        o["stab_hits"] = hits
    else:
        o["stab_close"] = (False, "分时数据不足 %d 根" % len(mb))
        o["stab_hits"] = []
    return o


print("=" * 100)
print("00100 接回提醒回放（两道闸：实盘 stock_picker 判 buy + 分时止跌确认）")
print("=" * 100)
rows = []
for d in DAYS:
    try:
        r = replay(d)
    except Exception as exc:
        print("%s 回放失败: %s: %s" % (d, type(exc).__name__, exc))
        continue
    if not r:
        print("%s 无数据" % d)
        continue
    rows.append(r)
    soc, sw = r["stab_close"]
    hits = r.get("stab_hits") or []
    new_hit, new_why = RW.eval_opportunity({"status": "active"}, r["action"], soc, sw)
    old_hit = (r["price"] <= OLD_TARGET) and soc
    comps = r.get("comps") or {}
    cs = " / ".join("%s=%s" % (k, (v.get("score") if v.get("score") is not None else "缺"))
                    for k, v in comps.items())
    print("")
    print("── %s ── 现价 %.2f（MA5 %.2f / MA10 %.2f / MA20 %.2f / MA60 %.2s）"
          % (d, r["price"], r["ma"].get("ma5") or 0, r["ma"].get("ma10") or 0,
             r["ma"].get("ma20") or 0, r["ma"].get("ma60") or 0))
    print("   系统判断：%s（评分 %s，置信度 %s）  分项 %s"
          % (r["action"], r["score"], r["confidence"], cs))
    print("   止跌(尾盘)：%s %s" % ("成立" if soc else "不成立", sw))
    print("   止跌(当日曾成立的时刻)：%d 个%s"
          % (len(hits), ("，首个 " + hits[0][0] + " 最后 " + hits[-1][0]) if hits else ""))
    print("   ⇒ 新口径（系统 buy + 止跌）：%s %s"
          % ("会触发" if new_hit else "不触发", new_why))
    print("   ⇒ 旧口径（到价<=116 + 止跌）：%s" % ("会触发" if old_hit else "不触发"))
    if POLICY_FIX:
        print("   （政策通道修正实验：新闻 %d 条，情绪修正 %d 条）"
              % (r.get("n_news") or 0, r.get("n_fix") or 0))
    if r.get("gates"):
        print("   闸门：%s" % "; ".join(str(g.get("why")) for g in r["gates"]))
    if r.get("reasons"):
        print("   理由：%s" % "; ".join(str(x) for x in r["reasons"][:3]))
