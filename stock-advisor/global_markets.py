"""海外/港股市场观察：美日韩 + 港股 + A股的相对强弱与「资金抽离」提示。

背景（用户判断）：港股可以直接买美股、日经等标的，所以**当这些市场对港股/A股
形成吸引力时，资金会从港股抽离**。本模块把这个判断做成可复算的数字，而不是
留在脑子里。

## 数据源（2026-11-24 复核后更新，**别凭印象改**）

| 市场 | 源 | 符号 | 实测 |
|---|---|---|---|
| 纳斯达克/标普500/道琼斯 | 腾讯 `qt.gtimg.cn` | `usIXIC,usINX,usDJI` | ✅ 1 次请求取全 |
| 恒生/恒生科技/国企 | 腾讯 | `s_hkHSI,s_hkHSTECH,s_hkHSCEI` | ✅ |
| 上证/沪深300/中证500 | 腾讯 | `s_sh000001,s_sh000300,s_sh000905` | ✅ |
| 日经225 / KOSPI | **101 `/global-index`**（东财 `100.N225` / `100.KS11`） | `int_nikkei` / `krKS11` | ✅ 带 f124 报价时间 |
| 日韩降级源 | 本机直连东财 `ulist.np`（仅当 101 失败） | 同上 | ✅ 本机稳定 |

### 踩过的坑（都是实测，不是推测）

1. **腾讯没有日韩符号**：`s_jpNI225` / `s_krKOSPI` / `jpNI225` / `krKOSPI`
   全部返回 `v_pv_none_match="1";`。腾讯这条路走不通，别再试。
2. **「KOSPI 取不到」是 2026-10-06 的旧结论，已推翻**：东财 `100.KS11`
   从 101 出口和本机都实测可取（11-23 收 4708.54 / −3.31%）。但**只有现货，
   没有历史日K**（`push2his` 从 101 空回复），算不了 5/20 日。
3. **新浪 `int_nikkei` 已失真，停用**：2026-11-24 实测给 44946.64 / −0.90%，
   真实日经 56436.65 / −5.06%，差约 25%（陈旧快照）。继续用它会让「港资抽离」
   信号建立在错数据上。新浪 `int_kospi` 仍是空串。
4. **101 的 `ulist.np` 会间歇 RST**：同一 URL 从 101 出口时而 200 时而
   `RemoteDisconnected`（整域其它接口如 `qt/stock/get` 正常）。所以取数顺序是
   先 101 后本机降级，并把 `source` 和 `quote_time` 原样透出，不隐瞒降级。
5. **休市不同步**：东财 `f124` 是报价时间戳。11-23 日本勤劳感谢日休市，
   日经停在 11-20，KOSPI 已到 11-23 —— 直接比涨跌会得出错结论。
   盘前对照必须带时间戳与 stale 标记（见 `_quote_day` / `render_early_session`）。
6. **腾讯字段布局按市场前缀不同**（最容易写错的地方）：
   - `us*`：`[3]`=现价 `[4]`=昨收 `[5]`=今开 **`[32]`=涨跌幅**
   - `s_*`（港/A）：`[3]`=现价 `[4]`=涨跌额 **`[5]`=涨跌幅**
   写错就会把「涨跌额」当成「涨跌幅」——不会报错，只会静默给出错的数。
7. **日K 要去掉 `s_` 前缀**：`s_hkHSI` 返回 0 根，`hkHSI` 返回 30 根。
8. **美股日K 拿不到**：`usIXIC` 只返回 1 根 → 美股/日经/韩国只能算**当日**涨跌。
   模块里如实区分，不假装有。

请求预算：现货 **2 次**（腾讯批量 + 日韩 1 次走 101；101 失败才多 1 次本机）；
历史最多 6 次（仅 A/港）。日韩领先 1.5 小时（UTC+9，8:00 北京 = 9:00 当地）。
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import requests

TENCENT_URL = "https://qt.gtimg.cn/q={}"
SINA_URL = "https://hq.sinajs.cn/list={}"
TENCENT_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# ---- 符号表（源可用性已实测，别加没验过的符号）----
TENCENT_SPOT = {
    "usIXIC": ("纳斯达克", "US"), "usINX": ("标普500", "US"), "usDJI": ("道琼斯", "US"),
    "s_hkHSI": ("恒生指数", "HK"), "s_hkHSTECH": ("恒生科技", "HK"),
    "s_hkHSCEI": ("国企指数", "HK"),
    "s_sh000001": ("上证指数", "CN"), "s_sh000300": ("沪深300", "CN"),
    "s_sh000905": ("中证500", "CN"),
}
# 新浪符号表：2026-11-24 起**停用**（int_nikkei 陈旧约 25%，int_kospi 空串）。
# 留着只为兼容旧调用，fetch_spot 不再请求新浪。
SINA_SPOT = {
    "int_nikkei": ("日经225", "JP"), "int_dji": ("道琼斯", "US"),
    "int_nasdaq": ("纳斯达克", "US"), "int_sp500": ("标普500", "US"),
    "int_hangseng": ("恒生指数", "HK"),
}

# 日韩现货：本模块符号 -> 东财 secid（101 /global-index 与其本机降级同源）
GLOBAL_INDEX_SECIDS = {
    "int_nikkei": "100.N225",     # 沿用旧 key，避免外部调用方 / 信号逻辑断掉
    "krKS11": "100.KS11",
}
GLOBAL_INDEX_NAMES = {"int_nikkei": "日经225", "krKS11": "韩国KOSPI"}
EM_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
EM_GI_FIELDS = "f1,f2,f3,f4,f12,f13,f14,f124"

# 只能算当日涨跌（无历史源）的市场
SPOT_ONLY = {"US", "JP", "KR"}
# 有日K 的（腾讯，去 s_ 前缀）
KLINE_SYMBOLS = {
    "s_sh000001": "sh000001", "s_sh000300": "sh000300", "s_sh000905": "sh000905",
    "s_hkHSI": "hkHSI", "s_hkHSTECH": "hkHSTECH", "s_hkHSCEI": "hkHSCEI",
}
# 明确没有的能力（要在报告里如实说明，不能假装有）
UNAVAILABLE = {
    "日韩历史日K": "东财 push2his 从 101 空回复 → 只能算当日涨跌，算不了 5/20 日",
}

# 资金抽离判定阈值（相对强弱，百分点）
DRAIN_HK_VS_US = 1.0     # 港股跑输美股多少个百分点算「抽离」
DRAIN_HK_VS_JP = 0.8
DRAIN_HK_VS_KR = 0.8
DRAIN_CN_VS_HK = 0.8


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_tencent_line(line: str) -> dict | None:
    """解析腾讯一行。**涨跌幅的位置按前缀不同**，见模块 docstring 坑 3。"""
    m = re.match(r'v_([^=]+)="(.*)"', line.strip().rstrip(";"))
    if not m:
        return None
    sym, body = m.group(1), m.group(2)
    f = body.split("~")
    if len(f) < 6:
        return None
    price = _f(f[3])
    if price is None:
        return None
    if sym.startswith("us"):
        prev = _f(f[4])          # 昨收
        pct = _f(f[32]) if len(f) > 32 else None
    else:
        pct = _f(f[5])           # 港/A：第 6 段就是涨跌幅
        prev = None
    if pct is None and prev:
        pct = round((price - prev) / prev * 100, 2)
    meta = TENCENT_SPOT.get(sym, (sym, "?"))
    return {"symbol": sym, "name": meta[0], "market": meta[1],
            "price": price, "pct": pct, "source": "tencent"}


def _parse_sina_line(line: str) -> dict | None:
    """解析新浪 `var hq_str_int_x="名称,价,涨跌额,涨跌幅%";` 一行。"""
    m = re.match(r'var hq_str_([^=]+)="(.*)";', line.strip())
    if not m:
        return None
    sym, body = m.group(1), m.group(2)
    if not body:
        return None
    parts = body.split(",")
    if len(parts) < 4:
        return None
    name = parts[0]
    price = _f(parts[1])
    pct = _f(parts[3])
    if price is None:
        return None
    meta = SINA_SPOT.get(sym, (name, "?"))
    return {"symbol": sym, "name": meta[0] or name, "market": meta[1],
            "price": price, "pct": pct, "source": "sina"}


# ---------------- 日韩现货：101 优先，本机降级 ----------------

def _gi_num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _gi_scaled(f1, f2):
    """东财未缩放价 = f2 / 10**f1；f1 缺失按 2 位（与 data_service.market 同口径）。"""
    n = _gi_num(f2)
    if n is None:
        return None
    d = _gi_num(f1)
    digits = 2 if d is None else int(max(0, min(8, d)))
    return n / (10 ** digits)


def _gi_pct(v):
    n = _gi_num(v)
    return None if n is None else n / 100.0


def _gi_iso(v):
    """f124(Unix 秒) -> +08:00 ISO；缺/异常返回 None，不编造时间。"""
    try:
        ts = int(v)
    except (TypeError, ValueError):
        return None
    if ts < 1_000_000_000:
        return None
    try:
        return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


def _parse_gi_payload(payload: dict, secids: list[str]) -> dict:
    """解析东财 ulist.np 原始返回。按 f12 代码匹配，不看 f13/total（两个实测坑）。"""
    data = (payload or {}).get("data") or {}
    diff = data.get("diff")
    rows = list(diff.values()) if isinstance(diff, dict) else (diff or [])
    want = {s.split(".", 1)[1].upper(): s for s in secids}
    got = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        sec = want.get(str(r.get("f12") or "").strip().upper())
        if not sec:
            continue
        got[sec] = {"secid": sec, "code": str(r.get("f12") or "").strip().upper(),
                    "name": str(r.get("f14") or "").strip() or sec,
                    "price": _gi_scaled(r.get("f1"), r.get("f2")),
                    "pct": _gi_pct(r.get("f3")), "change": _gi_pct(r.get("f4")),
                    "quote_time": _gi_iso(r.get("f124"))}
    return got


def _quote_day(iso: str | None) -> str | None:
    """报价时间换算成东京日（UTC+9）——休市判定用，与本机时区无关。"""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).astimezone(
            timezone(timedelta(hours=9))).date().isoformat()
    except ValueError:
        return None


def fetch_global_index(timeout: int = 15, svc_get=None) -> dict:
    """取日经/KOSPI 现货。先走 101 `/global-index`；失败才降级本机东财。

    返回 `{quotes:{secid:...}, meta:{source,attempts,error}, notes:[]}`。
    `source` 原样标出 101/em 或 local/em，调用方必须透出，不能隐瞒降级。
    """
    secids = list(GLOBAL_INDEX_SECIDS.values())
    meta = {"source": None, "attempts": [], "error": None}

    try:
        getter = svc_get
        if getter is None:
            from market_data import service_get as getter     # type: ignore
        d = getter("/global-index", {"secids": ",".join(secids)}, timeout) or {}
        got = {}
        for sec, row in (d.get("quotes") or {}).items():
            if isinstance(row, dict) and row.get("price") is not None:
                got[sec] = dict(row)
        if not got:
            raise RuntimeError("101 未返回可用日韩指数")
        meta["source"] = "101/em"
        meta["attempts"].append("101 OK")
        return {"quotes": got, "meta": meta, "notes": list(d.get("notes") or [])}
    except Exception as exc:                                  # noqa: BLE001
        meta["attempts"].append("101 FAIL: %s" % str(exc)[:130])

    try:
        # 必须用 urllib 而不是 requests：本机 requests 会被环境代理劫持成
        # ProxyError（trust_env=False 也挡不住 push2 的 RST），urllib 实测稳定。
        url = EM_ULIST_URL + "?" + urllib.parse.urlencode(
            {"fields": EM_GI_FIELDS, "secids": ",".join(secids)})
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "ignore"))
        got = _parse_gi_payload(payload, secids)
        if not got:
            raise RuntimeError("本机降级未解析出任何指数")
        meta["source"] = "local/em"
        meta["attempts"].append("local OK")
        return {"quotes": got, "meta": meta, "notes": []}
    except Exception as exc:                                  # noqa: BLE001
        meta["error"] = str(exc)[:180]
        meta["attempts"].append("local FAIL: %s" % str(exc)[:130])
        return {"quotes": {}, "meta": meta, "notes": []}


def fetch_spot(timeout: int = 15, svc_get=None) -> dict:
    """取全部现货：腾讯 A/港/美 1 次 + 日韩 1 次（101 优先、本机降级）。失败如实标注。"""
    out = {"ts": datetime.now().isoformat(timespec="seconds"),
           "indices": {}, "errors": []}

    syms = ",".join(TENCENT_SPOT)
    try:
        r = requests.get(TENCENT_URL.format(syms), headers={"User-Agent": UA}, timeout=timeout)
        r.encoding = "gbk"
        got = 0
        for line in r.text.split(";"):
            if not line.strip():
                continue
            row = _parse_tencent_line(line)
            if row:
                out["indices"][row["symbol"]] = row
                got += 1
        if got < len(TENCENT_SPOT):
            out["errors"].append(f"tencent 只解析到 {got}/{len(TENCENT_SPOT)} 个指数")
    except Exception as exc:
        out["errors"].append(f"tencent 现货失败: {exc}")

    # 日韩：101 /global-index 优先，失败降级本机；新浪 int_nikkei 已失真，停用。
    gi = fetch_global_index(timeout=timeout, svc_get=svc_get)
    today_jst = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
    for sym, sec in GLOBAL_INDEX_SECIDS.items():
        row = gi["quotes"].get(sec)
        if not row or row.get("price") is None:
            out["errors"].append(f"{GLOBAL_INDEX_NAMES[sym]} 现货未取得"
                                 f"（{gi['meta']['error'] or '上游未返回'}）")
            continue
        q = dict(row)
        q["symbol"] = sym
        q["name"] = GLOBAL_INDEX_NAMES[sym]
        q["market"] = "JP" if sym == "int_nikkei" else "KR"
        q["source"] = gi["meta"]["source"] or "unknown"
        q["quote_day"] = _quote_day(q.get("quote_time"))
        q["stale"] = None if q["quote_day"] is None else q["quote_day"] != today_jst
        out["indices"][sym] = q
    out["global_index"] = gi["meta"]
    out["errors"].extend(gi["notes"])

    out["unavailable"] = UNAVAILABLE
    return out


def fetch_kline_history(days: int = 30, timeout: int = 15) -> dict:
    """取 A股/港股日K（最多 6 次请求），用于 5 日/20 日涨跌。

    美股/日经/韩国**没有可用历史源**，不在这里出现 —— 由调用方按
    `SPOT_ONLY` 区分「只有当日」和「有区间涨跌」。
    """
    out = {}
    for sym, ksym in KLINE_SYMBOLS.items():
        try:
            j = requests.get(TENCENT_KLINE,
                             params={"param": f"{ksym},day,,,{days},qfq"},
                             headers={"User-Agent": UA}, timeout=timeout).json()
            node = (j.get("data") or {}).get(ksym, {})
            bars = node.get("qfqday") or node.get("day") or []
            closes = [_f(b[2]) for b in bars if len(b) > 2]
            closes = [c for c in closes if c is not None]
            if len(closes) < 6:
                out[sym] = {"ok": False, "bars": len(closes)}
                continue
            last = closes[-1]
            out[sym] = {
                "ok": True, "bars": len(closes), "last": last,
                "chg5": round((last / closes[-6] - 1) * 100, 2) if len(closes) >= 6 else None,
                "chg20": round((last / closes[-21] - 1) * 100, 2) if len(closes) >= 21 else None,
            }
        except Exception as exc:
            out[sym] = {"ok": False, "error": str(exc)[:80]}
    return out


def find_drain_signals(spot: dict, hist: dict | None = None) -> list:
    """判定资金抽离信号。**只给数字对照，不下预测结论。**

    信号定义（阈值见 DRAIN_* 常量）：
    - 港股当日跑输美股 >= 1.0pp
    - 港股当日跑输日经 >= 0.8pp
    - A股（上证）当日跑输港股 >= 0.8pp
    """
    idx = spot.get("indices") or {}

    def pct(sym):
        return (idx.get(sym) or {}).get("pct")

    hk, us, jp, cn = pct("s_hkHSI"), pct("usIXIC"), pct("int_nikkei"), pct("s_sh000001")
    kr = pct("krKS11")
    # 休市不同步时不做跨市场对照：日经停在 11-20、KOSPI 已到 11-23 会得出错结论
    jp_stale = (idx.get("int_nikkei") or {}).get("stale")
    kr_stale = (idx.get("krKS11") or {}).get("stale")
    sig = []
    if None not in (hk, us) and hk - us <= -DRAIN_HK_VS_US:
        sig.append({"type": "hk_vs_us", "text":
                    f"恒生 {hk:+.2f}% 跑输纳斯达克 {us:+.2f}%（{us-hk:.2f}pp），"
                    f"港股相对吸引力下降", "gap_pp": round(us - hk, 2)})
    if None not in (hk, jp) and not jp_stale and hk - jp <= -DRAIN_HK_VS_JP:
        sig.append({"type": "hk_vs_jp", "text":
                    f"恒生 {hk:+.2f}% 跑输日经225 {jp:+.2f}%（{jp-hk:.2f}pp）",
                    "gap_pp": round(jp - hk, 2)})
    if None not in (hk, kr) and not kr_stale and hk - kr <= -DRAIN_HK_VS_KR:
        sig.append({"type": "hk_vs_kr", "text":
                    f"恒生 {hk:+.2f}% 跑输韩国KOSPI {kr:+.2f}%（{kr-hk:.2f}pp），"
                    f"日韩早盘领先参考", "gap_pp": round(kr - hk, 2)})
    if None not in (cn, hk) and cn - hk <= -DRAIN_CN_VS_HK:
        sig.append({"type": "cn_vs_hk", "text":
                    f"上证 {cn:+.2f}% 跑输恒生 {hk:+.2f}%（{hk-cn:.2f}pp）",
                    "gap_pp": round(hk - cn, 2)})
    return sig


def render(spot: dict, hist: dict | None = None) -> str:
    L = ["【海外市场观察 · 资金抽离视角】"]
    gi = spot.get("global_index") or {}
    L.append(f"（{spot.get('ts','')[:16]}，现货 2 次请求；日韩来源 "
             f"{gi.get('source') or '未知'}；括号内为当日涨跌）")

    order = ["usIXIC", "usINX", "usDJI", "int_nikkei", "krKS11",
             "s_hkHSI", "s_hkHSTECH", "s_sh000001", "s_sh000300", "s_sh000905"]
    idx = spot.get("indices") or {}
    rows = []
    for sym in order:
        row = idx.get(sym)
        if not row:
            continue
        p = row.get("pct")
        tags = []
        if row.get("market") in SPOT_ONLY:
            tags.append("仅当日")
        if row.get("quote_day"):
            tags.append("报价 " + row["quote_day"])
        if row.get("stale"):
            tags.append("休市/非当日")
        tag = "（" + " · ".join(tags) + "）" if tags else ""
        h = (hist or {}).get(sym) or {}
        extra = ""
        if h.get("ok"):
            bits = []
            if h.get("chg5") is not None:
                bits.append(f"5日{h['chg5']:+.1f}%")
            if h.get("chg20") is not None:
                bits.append(f"20日{h['chg20']:+.1f}%")
            extra = "  " + " ".join(bits) if bits else ""
        pct_txt = f"{p:+.2f}%" if p is not None else "涨跌缺失"
        rows.append(f"  {row['name']:<10} {row['price']:>12,.2f}   {pct_txt}{extra} {tag}")
    L.extend(rows)

    un = spot.get("unavailable") or {}
    if un:
        L.append("")
        for k, why in un.items():
            L.append(f"  ⚠ {k}：**取不到**（{why}）—— 不用其它指标冒充")

    sig = find_drain_signals(spot, hist)
    L.append("")
    if sig:
        L.append("  资金抽离信号（当日，仅数字对照）：")
        for s in sig:
            L.append(f"    · {s['text']}")
    else:
        L.append("  资金抽离信号：当日无触发（港股未显著跑输美股/日经，A 股未跑输港股）")

    if spot.get("errors"):
        L.append("")
        for e in spot["errors"]:
            L.append(f"  ⚠ {e}")
    return "\n".join(L)


def render_early_session(spot: dict) -> list[str]:
    """盘前 8:00–9:30 的日韩领先参考（给简报上下文注入用）。

    日韩 9:00 当地 = 北京 8:00，A 股 9:30 开盘时它们已连续交易 1.5 小时。
    每行带报价时间；stale 时明确写「休市/非当日」，不做跨市场结论。
    """
    idx = spot.get("indices") or {}
    lines = ["【日韩早盘领先参考（UTC+9：北京 8:00 开盘，领先 A 股 1.5 小时）】"]
    for sym in ("int_nikkei", "krKS11"):
        r = idx.get(sym) or {}
        name = GLOBAL_INDEX_NAMES[sym]
        if r.get("price") is None:
            lines.append(f"- {name}：行情未取得（{r.get('error') or '上游无返回'}）")
            continue
        p = r.get("pct")
        pct_txt = f"{p:+.2f}%" if p is not None else "涨跌缺失"
        stamp = r.get("quote_time") or "时间未知"
        flag = "；⚠ 休市/非当日报价，勿与今日港股直接比" if r.get("stale") else ""
        lines.append(f"- {name}：{r['price']:,.2f} {pct_txt}（报价 {stamp}{flag}）")
    lines.append("- 口径：仅指数现货、无历史日K，算不了 5/20 日相对强弱；"
                 "两地休市不同步，跨市场比较先看报价时间。")
    return lines


def append_snapshot(snapshot: dict, data_dir: str = "") -> str:
    try:
        base = data_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
        os.makedirs(base, exist_ok=True)
        path = os.path.join(base, f"global_markets_{datetime.now():%Y%m%d}.jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(snapshot, ensure_ascii=False, default=str) + "\n")
        return path
    except Exception as exc:
        print(f"[global_markets] 快照写入失败: {exc}", flush=True)
        return ""


def check_once(days: int = 30, svc_get=None) -> dict:
    """一次完整采集：现货 + 历史 + 信号。svc_get 可注入（离线单测用）。"""
    spot = fetch_spot(svc_get=svc_get)
    hist = fetch_kline_history(days=days)
    sig = find_drain_signals(spot, hist)
    return {"ts": spot.get("ts"), "spot": spot, "hist": hist, "signals": sig}


if __name__ == "__main__":
    import time
    t0 = time.time()
    r = check_once()
    print(render(r["spot"], r["hist"]))
    print(f"\n耗时 {time.time()-t0:.1f}s")
    print(f"快照: {append_snapshot(r)}")
