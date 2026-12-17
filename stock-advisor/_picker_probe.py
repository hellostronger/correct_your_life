# -*- coding: utf-8 -*-
"""选股机制真数据探针（临时脚本，验证完即删）。

数据源：101 只读 API（行情/板块/温度/均线/持仓）+ 直连云库（新闻/候选/因子/成交/日线/估值）。
**只读**，不写库、不下单、不发消息。
"""
import json
import os
import pathlib
import sys
import urllib.request

ROOT = pathlib.Path(r"D:\correct_your_life")
sys.path.insert(0, str(ROOT / "stock-advisor"))

for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, _, v = line.partition("=")
    os.environ.setdefault(k.strip(), v.strip())

import psycopg2
import psycopg2.extras

import stock_picker as SP
import watch_fundamental as WF

BASE = "http://101.43.25.101:18686"


def get(path, timeout=60):
    with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    conf = SP.conf_of({})
    conn = psycopg2.connect(
        host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT", "5432")),
        user=os.environ["DB_USERNAME"], password=os.environ["DB_PASSWORD"],
        dbname=os.environ["DB_DATABASE"], connect_timeout=15)
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    # ---- 打分池：自选 + 候选池高分票 ----
    cur.execute("SELECT code, name FROM sa_watchlist ORDER BY code")
    watch = [{"code": r["code"], "name": r["name"] or ""} for r in cur.fetchall()]
    cur.execute("""SELECT code, name, score FROM sa_discover_candidates
                    WHERE status='new' ORDER BY score DESC NULLS LAST LIMIT 60""")
    seen = {w["code"] for w in watch}
    cands = []
    for r in cur.fetchall():
        cands.append({"code": r["code"], "name": r["name"] or "", "score": r["score"],
                      "evidence": r["evidence"] if "evidence" in r.keys() else []})
        if r["code"] and r["code"] not in seen:
            watch.append({"code": r["code"], "name": r["name"] or ""})
            seen.add(r["code"])
    codes = [w["code"] for w in watch]
    print("[pool] 自选 %d 只 + 候选池高分，总计 %d 只" % (
        len(codes) - (len(cands) - 0) if False else len(codes), len(codes)))

    # ---- 行情（101 的 /api/quotes，一次最多 60 只）----
    quotes = {}
    for i in range(0, len(codes), 60):
        d = get("/api/quotes?codes=" + ",".join(codes[i:i + 60]) + "&with_indices=false")
        for row in d.get("quotes") or []:
            quotes[row["code"]] = row
    print("[quotes] 取到 %d 只行情" % len(quotes))
    codes_raw = {w["code"]: w for w in watch}

    # ---- 基本面：PE/PB 用库里的估值表（最新），增长/股息从 data_service ----
    cur.execute("""SELECT DISTINCT ON (code) code, trade_date, pe_ttm, pb, turnover_rate
                     FROM sa_stock_valuation WHERE code = ANY(%s) AND pe_ttm IS NOT NULL
                    ORDER BY code, trade_date DESC""", (codes,))
    val = {r["code"]: dict(r) for r in cur.fetchall()}
    val_date = max([str(v["trade_date"]) for v in val.values()], default="")
    dps_map = {}
    try:
        with urllib.request.urlopen(
                "http://101.43.25.101:8080/dividend?codes=" + ",".join(codes[:120]),
                timeout=60) as r:
            dps_map = (json.loads(r.read().decode("utf-8")).get("dividends") or {})
    except Exception as exc:
        print("[dividend] 取数失败: %s" % str(exc)[:120])

    funds = {}
    for c in codes:
        q = dict(quotes.get(c) or {})
        v = val.get(c) or {}
        if v.get("pe_ttm") is not None:
            q["pe"] = float(v["pe_ttm"])
        if v.get("pb") is not None:
            q["pb"] = float(v["pb"])
        funds[c] = WF.fundamental_row(q, dps_map.get(c))

    # ---- 均线：库里日线自算（与生产端 watch_fluct.ma_last 同口径），覆盖整池 ----
    cur.execute("""SELECT code, trade_date, close FROM sa_market_kline
                    WHERE code = ANY(%s) AND close IS NOT NULL AND trade_date >= %s
                    ORDER BY code, trade_date""",
                (codes, "2026-03-01"))
    closes: dict = {}
    for r in cur.fetchall():
        closes.setdefault(r["code"], []).append(float(r["close"]))
    ma = {}
    for c, ser in closes.items():
        ma[c] = {}
        for n in (5, 10, 20, 30, 60):
            ma[c]["ma%d" % n] = (round(sum(ser[-n:]) / n, 4) if len(ser) >= n else None)

    # ---- 板块（101 /api/sector/overview + stock-boards）----
    ov = get("/api/sector/overview")
    sec_scores = {b.get("code"): b for b in (ov.get("boards") or []) if b.get("code")}
    st = get("/api/sector/status")
    sec_health = dict(st.get("health") or {})
    sec_health["snap_date"] = ov.get("snap_date") or sec_health.get("latest_snap_date") or ""
    sec_health["stale_days"] = ov.get("stale_days")
    sec_health["stale"] = bool(ov.get("stale")) or bool(sec_health.get("stale"))
    boards = {}
    for i in range(0, len(codes), 30):
        d = get("/api/sector/stock-boards?codes=" + ",".join(codes[i:i + 30]))
        boards.update(d or {})

    # ---- 因子（库里最新一次 run）----
    cur.execute("""SELECT run_id, as_of FROM sa_factor_run WHERE status='ok'
                    ORDER BY as_of DESC LIMIT 1""")
    fr = cur.fetchone()
    factor = {"as_of": "", "codes": {}}
    if fr:
        factor["as_of"] = str(fr["as_of"])
        cur.execute("""SELECT code, composite, confidence, n_used, missing
                         FROM sa_factor_code WHERE run_id=%s""", (fr["run_id"],))
        for r in cur.fetchall():
            if r["composite"] is None:
                continue
            factor["codes"][r["code"]] = {
                "composite": float(r["composite"]), "confidence": r["confidence"],
                "n_used": r["n_used"], "missing": r["missing"], "as_of": factor["as_of"]}

    # ---- 市场温度（101）----
    mt = get("/api/market-temperature").get("data") or {}
    mk = {}
    for m in (mt.get("markets") or []):
        if m.get("group") == "a":
            mk = m
    market = {"temp": mk.get("temp"), "band": mk.get("band") or {},
              "as_of": mt.get("as_of") or ""}

    # ---- 新闻（库里直查）----
    cur.execute("""SELECT n.url, n.title, n.source, n.media, n.publish_time,
                          n.sentiment, COALESCE(r.code, n.code) AS code
                     FROM sa_news n LEFT JOIN sa_news_related r ON r.url = n.url
                    WHERE (n.code = ANY(%s) OR r.code = ANY(%s))
                      AND n.publish_time IS NOT NULL
                      AND n.publish_time >= now() - make_interval(days => %s)
                    ORDER BY n.publish_time DESC LIMIT 400""",
                (codes, codes, int(conf.get("news_window_days") or 14)))
    news_map = {}
    for r in cur.fetchall():
        pt = r["publish_time"]
        news_map.setdefault(r["code"], []).append({
            "title": r["title"] or "", "source": r["source"] or "", "media": r["media"] or "",
            "url": r["url"] or "", "publish_time": pt.isoformat() if pt else "",
            "sentiment": r["sentiment"] or ""})

    # ---- 成交（算每票实盘胜率）----
    cur.execute("SELECT code, trade_date, side, shares, price FROM sa_trades ORDER BY code, trade_date")
    tw = SP.compute_trade_wins([dict(x) for x in cur.fetchall()], conf)

    # ---- 持仓（101）----
    holdings = get("/api/holdings")

    # ---- 组 deps，跑真实扫描 ----
    deps = {
        "watchlist": lambda: watch,
        "quotes": lambda cs: {c: quotes.get(c) or {} for c in cs},
        "fundamentals": lambda cs: {c: funds.get(c) or {} for c in cs},
        "ma": lambda cs: {c: ma.get(c) or {} for c in cs},
        "boards": lambda cs: boards,
        "sector_health": lambda: sec_health,
        "sector_scores": lambda: sec_scores,
        "factor": lambda: factor,
        "market_temp": lambda: market,
        "news": lambda cs, d: news_map,
        "candidates": lambda lim: cands,
        "trade_wins": lambda: tw,
        "holdings": lambda: holdings,
        "risk_conf": lambda: {},
        "backtest": lambda: None,
    }
    out = SP.scan(deps, conf)

    print("\n=== 扫描结果 ===")
    print("数据截至 %s ｜ 可买 %d · 观望 %d · 不建议 %d" % (
        out["as_of"], out["n_buy"], out["n_watch"], out["n_avoid"]))
    print("市场温度 %s（%s）" % (market.get("temp"), (market.get("band") or {}).get("label")))
    print("板块健康：stale=%s stale_days=%s 错误=%s" % (
        sec_health.get("stale"), sec_health.get("stale_days"),
        str(sec_health.get("last_error") or "")[:60]))
    print("胜率字段：%s" % (out["win_rate"] or {}).get("note"))
    print("系统性缺失维度：%s" % ((out.get("data_health") or {}).get("systemic_missing") or []))
    print("系统性说明：%s" % ((out.get("data_health") or {}).get("systemic_note") or ""))
    print("\n%-8s %-10s %6s %6s %6s %6s %6s %6s  %s" % (
        "代码", "名称", "总分", "证据", "政策", "板块", "基本", "技术", "建议"))
    for c in out["candidates"][:15]:
        comp = c["components"]

        def sc(k):
            x = comp.get(k) or {}
            return "  -  " if x.get("score") is None else "%6.1f" % x["score"]
        print("%-8s %-10s %6.1f%s%s%s%s%s  %s%s" % (
            c["code"], (c["name"] or "")[:8], c["total"], sc("evidence"), sc("policy"),
            sc("sector"), sc("fundamental"), sc("technical"), c["action_text"],
            ("  ← " + (c["reasons"][0][:40] if c["reasons"] else ""))))
    # 指定票的逐项明细（调试用：PICKER_DETAIL=01816）
    detail_code = os.environ.get("PICKER_DETAIL", "")
    if detail_code:
        d = [c for c in out["candidates"] if c["code"] == detail_code]
        if not d:
            print("\n[detail] %s 不在候选池" % detail_code)
        else:
            c0 = d[0]
            print("\n===== %s %s 逐项明细 =====" % (c0["code"], c0["name"]))
            for k, x in c0["components"].items():
                print("  [%-12s] 分=%s 状态=%s 截至=%s" % (k, x["score"], x["status"], x["as_of"]))
                print("      来源: %s" % x["source"])
                print("      理由: %s" % x["detail"])
            print("  总分 %s ｜ 置信度 %s ｜ %s" % (c0["total"], c0["confidence"], c0["action_text"]))
            print("  闸门: %s" % ([g["rule"] for g in c0["gates"]] or "无命中"))
            for g in c0["gates"]:
                print("     - [%s] block=%s %s" % (g["rule"], g["block"], g["why"][:140]))
            print("  数据日期: %s" % json.dumps(c0["data_as_of"], ensure_ascii=False))
            print("  持仓: held=%s weight=%s pnl=%s" % (c0["held"], c0["weight_pct"], c0["pnl_pct"]))
            raw = codes_raw.get(detail_code) or {}
            print("  --- 原始数据 ---")
            print("  行情: %s" % json.dumps(quotes.get(detail_code) or {}, ensure_ascii=False)[:300])
            print("  基本面: %s" % json.dumps(funds.get(detail_code) or {}, ensure_ascii=False, default=str)[:500])
            print("  均线: %s" % json.dumps(ma.get(detail_code) or {}, ensure_ascii=False))
            print("  板块: %s" % json.dumps((boards.get(detail_code) or {}).get("boards") or [], ensure_ascii=False)[:300])
            print("  因子: %s" % json.dumps(factor["codes"].get(detail_code) or {}, ensure_ascii=False, default=str))
            print("  ��策新闻条数: %s" % len(news_map.get(detail_code) or []))
            print("  实盘胜负: %s" % json.dumps(tw.get(detail_code) or {}, ensure_ascii=False))
    outp = pathlib.Path(r"D:\correct_your_life\stock-advisor\_picker_scan.json")
    outp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n[写出] %s" % outp)

    # ---- 真回测 ----
    start = "2024-09-30"
    cur.execute("SELECT code FROM sa_watchlist")
    bcodes = [r["code"] for r in cur.fetchall() if r["code"]]
    cur.execute("""SELECT code FROM sa_discover_candidates WHERE status='new'
                    ORDER BY score DESC NULLS LAST LIMIT 100""")
    for r in cur.fetchall():
        if r["code"] and r["code"] not in bcodes:
            bcodes.append(r["code"])
    cur.execute("""SELECT code, trade_date, close FROM sa_market_kline
                    WHERE code = ANY(%s) AND close IS NOT NULL AND trade_date >= %s
                    ORDER BY code, trade_date""", (bcodes, start))
    prices = {}
    for r in cur.fetchall():
        prices.setdefault(r["code"], {})[str(r["trade_date"])] = float(r["close"])
    cur.execute("""SELECT code, trade_date, pe_ttm FROM sa_stock_valuation
                    WHERE code = ANY(%s) AND pe_ttm IS NOT NULL AND pe_ttm > 0
                      AND trade_date >= %s ORDER BY code, trade_date""", (bcodes, start))
    vals = {}
    for r in cur.fetchall():
        vals.setdefault(r["code"], {})[str(r["trade_date"])] = float(r["pe_ttm"])
    print("\n[回测输入] 标的 %d 只 ｜ 日线 %s ~ %s ｜ 估值最新 %s" % (
        len(prices), min(min(v) for v in prices.values()), max(max(v) for v in prices.values()),
        val_date))
    picks = SP.build_historical_picks(prices, vals, conf)
    bt = SP.backtest_score(picks, prices, conf)
    print("[回测] 期数 %d ｜ 笔数 %d ｜ 胜率 %s" % (
        len({p["date"] for p in picks}), bt["n_trades"], bt.get("win_rate")))
    print(json.dumps({k: v for k, v in bt.items() if k != "curve"}, ensure_ascii=False, indent=1))
    print("[胜率文案] %s" % SP.win_rate_note(bt)["note"])
    conn.close()


if __name__ == "__main__":
    main()
