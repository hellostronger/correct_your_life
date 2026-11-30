"""A股股息率源：东财 datacenter 分红明细（RPT_SHAREBONUS_DET）。

为什么需要（2026-11-28）：自选表要显示分红率（滚动 12 个月股息率），腾讯
qt.gtimg 基础行情没有股息率字段、东财 push2 实时行情和估值表
（RPT_VALUEANALYSIS_DET）也都没有；分红明细（每10股派X元 + 除权除息日）在
datacenter-web —— 101 实测可达（200），与 push2his 被封是两回事。

口径（勿改）：
- 滚动 12 个月**已除权**事件（EX_DIVIDEND_DATE ∈ (今天-365天, 今天]），
  PRETAX_BONUS_RMB ÷ 10 = 每股股息（含税），求和 = DPS_TTM；
- 股息率 = DPS_TTM / 现价（现价调用方有，这里只给 DPS，避免两处取价不一致）；
- 从未分红（无事件）→ dps_ttm = 0.0（真实「零分红」，不是缺数据）；
- 拉取失败 → dps_ttm = None + error（诚实缺数据，不冒充 0）；
- 港股（2026-11-29 加）：东财 F10 表 **RPT_HKF10_MAIN_DIVBASIC**
  （datacenter.eastmoney.com/securities/api，从 101 可达），金额在 PLAN_EXPLAIN
  **自由文本**里（如「每股派港币5.3元」）→ 正则解析每股派息；**解析不了的行跳过**
  （如纯送股，可能低估）；从未分红 → 0.0 同 A 股口径；
- 美股：无同源表，明确 note，不编造。
进程内缓存 24h（分红事件一年变几次）。
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

from .market import _get

_DATA_URL = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
             "?reportName=RPT_SHAREBONUS_DET&columns=ALL&pageSize=30"
             "&pageNumber=1&sortColumns=EX_DIVIDEND_DATE&sortTypes=-1"
             "&filter=(SECURITY_CODE%3D%22{code}%22)")
_REFERER = "https://data.eastmoney.com/"
_CACHE_TTL = 24 * 3600.0
_LOCK = threading.Lock()
_CACHE: dict[str, tuple] = {}      # code -> (ts, events [(ex_date, dps)])
_CODE_RE = re.compile(r"\d{6}")

_A_NOTE = "美股分红源暂未接入"


def _fetch_events(code: str, timeout: int = 12) -> list[tuple[str, float]]:
    """拉一只 A 股的全部分红事件，返回 [(ex_date 'YYYY-MM-DD', 每股股息)]。

    只保留 EX_DIVIDEND_DATE 非空的行（预案/未除权的不算）。
    上游失败抛异常（调用方隔离成 error）。
    """
    resp = _get(_DATA_URL.format(code=code), timeout=timeout, referer=_REFERER)
    payload = resp.json()
    result = payload.get("result")
    if not isinstance(result, dict):
        # result 缺失/None 是上游异常信号（成功且无分红时 data 也是 []，可区分），
        # 绝不能当「从未分红」冒充 0。
        raise ValueError(f"datacenter 返回异常: success={payload.get('success')}")
    rows = result.get("data") or []
    events: list[tuple[str, float]] = []
    for r in rows:
        ex = str(r.get("EX_DIVIDEND_DATE") or "")[:10]
        bonus = r.get("PRETAX_BONUS_RMB")
        if not ex or bonus is None:
            continue
        try:
            dps = float(bonus) / 10.0          # 每10股 → 每股
        except (TypeError, ValueError):
            continue
        events.append((ex, dps))
    events.sort(key=lambda x: x[0])
    return events


_A_MAIN_URL = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
               "?reportName=RPT_F10_FINANCE_MAINFINADATA&columns=ALL&pageSize=1"
               "&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
               "&filter=(SECUCODE%3D%22{code}.{mk}%22)")
_A_MAIN_BY_MK = {"6": "SH", "0": "SZ", "3": "SZ", "8": "BJ", "4": "BJ"}

_HK_URL = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
           "?reportName=RPT_HKF10_MAIN_DIVBASIC&columns=ALL&pageSize=30"
           "&pageNumber=1&filter=(SECUCODE%3D%22{code}.HK%22)")
_HK_MAIN_URL = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
                "?reportName=RPT_HKF10_FN_MAININDICATOR&columns=ALL&pageSize=8"
                "&pageNumber=1&sortColumns=REPORT_DATE&sortTypes=-1"
                "&filter=(SECUCODE%3D%22{code}.HK%22)")
_HK_REFERER = "https://emweb.securities.eastmoney.com/"
_HK_DPS_RE = re.compile(r"每股派[^0-9]{0,10}?([0-9]+(?:\.[0-9]+)?)\s*元")
_CODE5_RE = re.compile(r"\d{5}")


def _fetch_events_hk(code: str, timeout: int = 12) -> list[tuple[str, float]]:
    """港股分红事件：RPT_HKF10_MAIN_DIVBASIC，金额从 PLAN_EXPLAIN 文本解析。

    PLAN_EXPLAIN 例：「每股派港币5.3元」（2025 年度分配，除权 2026-05-15）。
    纯送股/合股等非现金行、解析不了的行**跳过**（可能低估，文档注明）。
    """
    resp = _get(_HK_URL.format(code=code), timeout=timeout, referer=_HK_REFERER)
    payload = resp.json()
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError(f"datacenter 返回异常: success={payload.get('success')}")
    events: list[tuple[str, float]] = []
    for r in (result.get("data") or []):
        ex = str(r.get("EX_DIVIDEND_DATE") or "").replace("/", "-")[:10]
        if not ex:
            continue
        m = _HK_DPS_RE.search(str(r.get("PLAN_EXPLAIN") or ""))
        if not m:
            continue
        events.append((ex, float(m.group(1))))
    events.sort(key=lambda x: x[0])
    return events


def _num_or_none(v):
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _fetch_hk_main(code: str, timeout: int = 12) -> dict:
    """港股真实盈利口径：F10 主指标表算 **TTM 归母净利**。

    为什么（2026-11-29 晶泰案例）：腾讯 f39 对港股不是真实 TTM（02228 给 +148x，
    而 2025 全年 +1.24 亿、2026H1 −2.52 亿 → 真实 TTM ≈ −2.1 亿 = 亏损）。
    TTM = 最新累计(HOLDER_PROFIT) − 上年同期(HOLDER_PROFIT_SQ) + 最近年报全年；
    最新行本身就是年报（12-31）时 TTM = 年报净利。SQ 缺失/无法算 → None 不编造。
    """
    resp = _get(_HK_MAIN_URL.format(code=code), timeout=timeout, referer=_HK_REFERER)
    payload = resp.json()
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError(f"datacenter 返回异常: success={payload.get('success')}")
    rows = result.get("data") or []
    if not rows:
        return {"ttm_profit": None, "eps_ttm": None, "report_date": None,
                "report_type": None, "currency": None, "error": None}
    latest = rows[0]
    ld = str(latest.get("REPORT_DATE") or "")[:10]
    hp = _num_or_none(latest.get("HOLDER_PROFIT"))
    ttm = None
    note = None
    if ld.endswith("12-31"):
        ttm = hp                       # 最新即年报：全年净利就是 TTM
    else:
        annual = next((r for r in rows
                       if str(r.get("REPORT_DATE") or "")[:10].endswith("12-31")
                       and str(r.get("REPORT_DATE") or "")[:10] <= ld), None)
        sq = _num_or_none(latest.get("HOLDER_PROFIT_SQ"))
        if annual is not None and sq is not None and hp is not None:
            ttm = hp - sq + _num_or_none(annual.get("HOLDER_PROFIT"))
        else:
            note = "期间数据不全，无法算 TTM"
    return {"ttm_profit": round(ttm, 2) if ttm is not None else None,
            "eps_ttm": _num_or_none(latest.get("EPS_TTM")),
            "pb": _num_or_none(latest.get("PB_TTM")),
            "rev_yoy": _num_or_none(latest.get("OPERATE_INCOME_YOY")),
            "rev_qoq": _num_or_none(latest.get("OPERATE_INCOME_QOQ")),
            "np_yoy": _num_or_none(latest.get("HOLDER_PROFIT_YOY")),
            "np_qoq": _num_or_none(latest.get("HOLDER_PROFIT_QOQ")),
            "cumulative": True,          # 港股中报/年报为累计口径（A股 DJD 为单季）
            "report_date": ld, "report_type": latest.get("REPORT_TYPE"),
            "currency": latest.get("CURRENCY"), "error": None if ttm is not None else note}


def _fetch_a_main(code: str, timeout: int = 12) -> dict:
    """A股成长字段：F10 主要指标表的**单季度**同比/环比（DJD_*）。

    茅台 2026-09-30 例：单季营收同比 +1.82%、归母净利同比 −0.25%（与 push2
    f184/f185 一致）。取不到 DJD（部分公司/ETF）→ None 诚实缺。
    """
    mk = _A_MAIN_BY_MK.get(code[0], "SH")
    resp = _get(_A_MAIN_URL.format(code=code, mk=mk), timeout=timeout, referer=_HK_REFERER)
    payload = resp.json()
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError(f"datacenter 返回异常: success={payload.get('success')}")
    rows = result.get("data") or []
    if not rows:
        return {"rev_yoy": None, "rev_qoq": None, "np_yoy": None, "np_qoq": None,
                "report_date": None, "report_type": None, "currency": None, "error": None}
    r = rows[0]
    return {"rev_yoy": _num_or_none(r.get("DJD_TOI_YOY")),
            "rev_qoq": _num_or_none(r.get("DJD_TOI_QOQ")),
            "np_yoy": _num_or_none(r.get("DJD_DPNP_YOY")),
            "np_qoq": _num_or_none(r.get("DJD_DPNP_QOQ")),
            "report_date": str(r.get("REPORT_DATE") or "")[:10],
            "report_type": str(r.get("REPORT_DATE_NAME") or ""),
            "currency": "CNY", "error": None}


def trailing_dps(code: str, today=None) -> dict:
    """滚动 12 个月每股股息（含税）。never-paid → 0.0；失败 → None + error。

    🔴 网络取数**绝不持锁**（threading.Lock 不可重入，锁内再 acquire 同线程直接
    死锁——1.0.10 首版真实翻过车：/dividend 挂死 60s+，容器内裸 HTTP 只要 0.1s）。
    """
    t = today or datetime.now().date()
    if isinstance(t, str):
        t = datetime.strptime(t, "%Y-%m-%d").date()
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(code)
    is_hk = bool(_CODE5_RE.fullmatch(code))
    main: dict | None = None
    if hit and now - hit[0] < _CACHE_TTL:
        events, err, main = hit[1]
    else:
        try:
            fetcher = _fetch_events_hk if is_hk else _fetch_events
            events = fetcher(code)
            err = None
        except Exception as exc:               # noqa: BLE001
            events, err = [], f"{type(exc).__name__}: {exc}"[:120]
        if is_hk:
            # 港股顺带拉真实盈利（TTM 归母净利）——腾讯 f39 对港股不可信（晶泰案例）
            try:
                main = _fetch_hk_main(code)
            except Exception as exc:           # noqa: BLE001
                main = {"ttm_profit": None, "eps_ttm": None, "rev_yoy": None,
                        "rev_qoq": None, "np_yoy": None, "np_qoq": None,
                        "report_date": None, "report_type": None, "currency": None,
                        "error": f"{type(exc).__name__}: {exc}"[:120]}
        else:
            try:
                main = _fetch_a_main(code)     # A股单季同比/环比（东财 F10）
            except Exception as exc:           # noqa: BLE001
                main = {"rev_yoy": None, "rev_qoq": None, "np_yoy": None, "np_qoq": None,
                        "report_date": None, "report_type": None, "currency": None,
                        "error": f"{type(exc).__name__}: {exc}"[:120]}
        with _LOCK:
            _CACHE[code] = (now, (events, err, main))
    if err:
        return {"code": code, "dps_ttm": None, "last_ex_date": None,
                "events": 0, "error": err}
    lo = t - timedelta(days=365)
    window = [(d, v) for d, v in events if lo < datetime.strptime(d, "%Y-%m-%d").date() <= t]
    dps = round(sum(v for _, v in window), 6)
    last = max((d for d, _ in window), default=None)
    out = {"code": code, "dps_ttm": dps, "last_ex_date": last,
           "events": len(window), "error": None}
    if main:
        out.update(main)
    return out


def dividend_yields(codes, today=None) -> dict:
    """批量入口：{code: {...}}。并发 ≤8（冷缓存 46×2 个上游请求，串行太慢）。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    clean = []
    for raw in codes or []:
        c = str(raw or "").strip()
        if c and c not in clean:
            clean.append(c)
    out: dict[str, dict] = {}
    todo = [c for c in clean if _CODE_RE.fullmatch(c) or _CODE5_RE.fullmatch(c)]
    for c in clean:
        if c not in todo:
            out[c] = {"code": c, "dps_ttm": None, "last_ex_date": None,
                      "events": 0, "note": _A_NOTE}
    if todo:
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
            futs = {pool.submit(trailing_dps, c, today): c for c in todo}
            for fut in as_completed(futs, timeout=180):
                c = futs[fut]
                try:
                    out[c] = fut.result()
                except Exception as exc:       # noqa: BLE001
                    out[c] = {"code": c, "dps_ttm": None, "last_ex_date": None,
                              "events": 0, "error": f"{type(exc).__name__}: {exc}"[:120]}
    return out
