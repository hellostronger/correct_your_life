# -*- coding: utf-8 -*-
"""港股估值日序列（PE_TTM / PB / PS_TTM）—— 2026-12-27 为「超跌判定第三维」建的。

## 为什么要有这张表

超跌判定的第三维「自身估值」要回答的是「现在到底便不便宜」。光有当天的
倍数没用 —— 要跟**自己的历史**比，就必须有每天一条的快照；否则「自身历史
分位」永远算不出来（这正是 AGENTS.md 里「缺数据 ≠ 中性分」那条纪律的落地：
没有历史快照，估值维度就该明说「判不了」，而不是当成 0 分或中性分）。

## 口径（全部用**同一份 EM F10 基本面** + **本地日K收盘价**，三个倍数都是每股口径）

    PE_TTM = 收盘价 / EPS_TTM          （EPS_TTM 直接来自 F10）
    PB     = 收盘价 / BPS              （BPS 直接来自 F10）
    PS_TTM = 收盘价 / 每股营收TTM

每股营收TTM = 年报每股营收 + 本期中报每股营收 − 上年同期中报营收；
缺年报/缺上年同期时退化为「本期每股营收 × 12/报告期月数」的年化值。

## 时点纪律（本轮踩出来的）

🔴 **报告期 ≠ 生效日**。一份报告要等它**披露之后**才能用 —— 用报告期末当
生效日，等于**用了还没公布的财报**，回放时会造出未来信息。
   ⇒ effective_date = 报告期末 + 披露滞后：年报 90 天 / 中报 60 天 / 季报 45 天。

🔴 **三个倍数必须同一份基本面**。PE 用 EPS_TTM、PB 用 BPS、PS 用营收，
   如果三份数字来自不同报告期，横向比较就是错的。

数据源：
  · 基本面 = 东财 datacenter RPT_HKF10_FN_MAININDICATOR（港股 F10 指标，
    带报告期；101 侧实测可通，HTTP 200 且 JSON 完整）。
  · 收盘价 = 本地 sa_hk_kline（腾讯源日K，与库里其它环节同源）。

用法：
    python scripts/fetch_hk_valuation.py --codes 00100,02513 --dry-run
    python scripts/fetch_hk_valuation.py            # 全量（板块归属里的港股票）
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import sys
import time
import urllib.request

BASE = pathlib.Path(__file__).resolve().parent.parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import oversold  # noqa: E402  （纯逻辑模块，不 import app）
sys.path.insert(0, str(BASE / "scripts"))
import _traded  # noqa: E402  （买过的代码清单，纯逻辑）

F10_URL = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
           "?reportName=RPT_HKF10_FN_MAININDICATOR&columns=ALL"
           "&pageSize=50&sortColumns=REPORT_DATE&sortTypes=-1"
           "&filter=(SECUCODE%3D%22{code}.HK%22)")

HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/126.0 Safari/537.36"),
           "Referer": "https://emweb.securities.eastmoney.com/"}

# 披露滞后（天）：报告期末 + 滞后 = 这份报告可以开始被用的日子
LAG = {"年报": 90, "中报": 60, "三季报": 45, "一季报": 45, "其他": 60}


def load_db_conf() -> dict:
    """读仓库根 .env 的 DB_* 凭据（与其它 backfill 脚本同一套，不 import app）。"""
    # 候选路径：仓库根 .env（本地）/opt/.env（容器里 sa.env 的挂载点）
    candidates = [BASE.parent / ".env", pathlib.Path("/opt/.env")]
    env_file = None
    for cand in candidates:
        if cand.exists():
            env_file = cand
            break
    conf = {
        "host": os.environ.get("DB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "user": os.environ.get("DB_USERNAME", "postgres"),
        "password": os.environ.get("DB_PASSWORD", ""),
        "dbname": os.environ.get("DB_DATABASE", "postgres"),
    }
    if env_file is not None:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            mapping = {"DB_HOST": "host", "DB_PORT": "port",
                       "DB_USERNAME": "user", "DB_PASSWORD": "password",
                       "DB_DATABASE": "dbname"}
            if key in mapping:
                conf[mapping[key]] = int(value) if mapping[key] == "DB_PORT" else value
    return conf


def _f(v, default=None):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _norm_date(raw) -> str:
    s = str(raw or "")[:10].replace("/", "-")
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    return ""


def _add_days(datestr: str, days: int) -> str:
    try:
        d = dt.date.fromisoformat(datestr)
    except Exception:  # noqa: BLE001
        return ""
    return (d + dt.timedelta(days=int(days))).isoformat()


CACHE_DIR = pathlib.Path(os.environ.get('HKVAL_CACHE') or
                        (BASE / 'data' / 'f10_cache'))

# 缓存有效期（天）。
# 为什么必须有 TTL（2026-12-28 踩到）：缓存原来**没有过期时间**，
# 只要文件存在就一直用 => 一旦建好，新披露的报告期（新的 EPS/BPS/营收）
# **永远进不来** => 估值序列被冻结在第一次抓取那天的基本面。
# 而 cron 每天跑 = 每天用同一份陈旧数据，等于没跑。
# 口径：基本面一个季度才变一次，7 天重抓一次足够；平时命中缓存很快。
CACHE_TTL_DAYS = int(os.environ.get('HKVAL_CACHE_TTL_DAYS') or 7)


def _cache_fresh(cpath) -> bool:
    """缓存是否仍新鲜（文件 mtime 距今不超过 TTL 天）。读不了就当不新鲜。"""
    try:
        age_days = (time.time() - cpath.stat().st_mtime) / 86400.0
    except OSError:
        return False
    return age_days <= CACHE_TTL_DAYS


def fetch_f10(code: str, timeout: int = 25, use_cache: bool = True) -> list:
    """取港股 F10 主要指标（全部报告期）。失败返回 []。

    缓存：基本面每个报告期才变一次，没必要每次重跑都抓 109 次
    （实测一轮 2~3 分钟，调试时反复等不起）。缓存默认开，--refresh 关。
    缓存**有 TTL**（默认 7 天，过期自动重抓）：否则新财报永远进不来，
    估值序列会被冻结在第一次抓取那天的基本面。
    """
    code = str(code).strip()
    cpath = CACHE_DIR / ('%s.json' % code)
    if use_cache and cpath.exists() and _cache_fresh(cpath):
        try:
            return json.loads(cpath.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            pass
    url = F10_URL.format(code=code)
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        print("[hkval] %s F10 取数失败: %s: %s"
              % (code, type(exc).__name__, str(exc)[:80]), flush=True)
        return []
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    result = data.get("result") or {}
    rows = result.get("data") or []
    rows = rows if isinstance(rows, list) else []
    if rows:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(rows, ensure_ascii=False),
                             encoding='utf-8')
        except Exception:  # noqa: BLE001
            pass
    return rows


def _report_type(row: dict) -> str:
    t = str((row or {}).get("REPORT_TYPE") or "")
    for key in ("年报", "中报", "三季报", "一季报"):
        if key in t:
            return key
    return "其他"


def _period_months(row: dict) -> int:
    """报告期覆盖几个月（按港股 12-31 财年末推）。"""
    d = _norm_date((row or {}).get("REPORT_DATE"))
    if not d:
        return 0
    day = dt.date.fromisoformat(d)
    months = day.month
    if months <= 0:
        months = 12
    return min(months, 12)


def build_reports(rows: list) -> list:
    """F10 原始行 → 规整的报告列表（含生效日）。"""
    out: list = []
    for r in rows or []:
        period = _norm_date(r.get("REPORT_DATE"))
        if not period:
            continue
        rtype = _report_type(r)
        months = _period_months(r)
        out.append({
            "period_end": period,
            "report_type": rtype,
            "months": months,
            "effective_date": _add_days(period, LAG.get(rtype, 60)),
            "eps_ttm": _f(r.get("EPS_TTM")),
            "bps": _f(r.get("BPS")),
            "per_oi": _f(r.get("PER_OI")),
            "operate_income": _f(r.get("OPERATE_INCOME")),
            "holder_profit": _f(r.get("HOLDER_PROFIT")),
            "basic_eps": _f(r.get("BASIC_EPS")),
            "issued_shares": _f(r.get("ISSUED_COMMON_SHARES")),
            "oi_prior": _f(r.get("OPERATE_INCOME_SQ")),
            "report_period_sq": _norm_date(r.get("REPORT_DATE_SQ")),
        })
    out.sort(key=lambda x: x["period_end"])
    return out


def fundamentals_at(reports: list, as_of: str) -> dict:
    """取 as_of 当天**已披露**的最新一份报告，算出三个倍数的分子。

    返回 {eps_ttm, bps, revenue_ttm, shares, report_period, effective_date, basis}

    🔴 营收TTM 用**总额**算（年报 + 本期中报 − 上年同期中报），不用
    「本期年化」—— 2026-12-27 实测 MiniMax：H1 2026 营收 7.94 亿 HKD，
    年化会算成 15.88 亿，而真实 TTM（2025年报 5.56 亿 + H1 2026 7.94 亿
    − H1 2025 2.18 亿）= **11.32 亿** —— 年化高估 40%，会把 PS 算成
    「看着比实际便宜」。
    """
    usable = [r for r in (reports or []) if r["effective_date"] and
              r["effective_date"] <= as_of]
    if not usable:
        return {}
    cur = usable[-1]
    eps = cur.get("eps_ttm")
    if eps is None and cur.get("basic_eps") is not None and cur["months"] == 12:
        eps = cur.get("basic_eps")
    bps = cur.get("bps")
    rev_ttm = None
    basis = ""
    fy = None
    prior = None
    for r in usable:
        if r["months"] == 12 and r["period_end"] <= cur["period_end"]:
            fy = r
        if (r["months"] == cur["months"]
                and r["period_end"] < cur["period_end"]
                and r["period_end"][:4] == str(int(cur["period_end"][:4]) - 1)):
            prior = r
    oi_cur = cur.get("operate_income")
    if oi_cur is not None:
        if cur["months"] == 12:
            rev_ttm = oi_cur
            basis = "年报全年"
        elif fy is not None and cur.get("oi_prior") is not None:
            # F10 自带「上年同期营收」（OPERATE_INCOME_SQ）—— 比自己翻旧报告稳
            if fy.get("operate_income") is not None:
                rev_ttm = (fy["operate_income"] + oi_cur
                           - cur["oi_prior"])
                basis = "TTM(年报+本期-上年同期)"
        elif fy is not None and prior is not None:
            if (fy.get("operate_income") is not None
                    and prior.get("operate_income") is not None):
                rev_ttm = (fy["operate_income"] + oi_cur
                           - prior["operate_income"])
                basis = "TTM(年报+本期-上年同期)"
    if rev_ttm is None and oi_cur is not None and cur["months"] > 0:
        rev_ttm = oi_cur * 12.0 / cur["months"]
        basis = "年化(本期x12/%d)" % cur["months"]
    # 股本基数：**优先用已发行股本**（ISSUED_COMMON_SHARES）。
    # 为什么不用「每股营收反推」：那得到的是加权平均股本，会低估市值 ——
    # 2026-12-27 实测 00100：反推 3.14 亿股 vs 已发行 3.52 亿股，
    # PS 会差 12%（26.0 vs 29.3）。PS 必须用市值口径。
    # 拿不到已发行股本时，退回「每股营收反推」，并在 basis 里标明。
    shares = cur.get("issued_shares")
    if not shares or shares <= 0:
        per_oi_cur = cur.get("per_oi")
        if per_oi_cur and per_oi_cur > 0 and oi_cur:
            shares = oi_cur / per_oi_cur
            basis = basis + "+股本反推"
    return {"eps_ttm": eps, "bps": bps, "revenue_ttm": rev_ttm,
            "shares": shares,
            "report_period": cur["period_end"],
            "effective_date": cur["effective_date"],
            "basis": basis}


def multiples_for(close: float, fund: dict) -> dict:
    """收盘价 + 基本面 → 三个倍数。缺什么就是 None（不猜、不补 0）。"""
    c = float(close)
    out = {"pe": None, "pb": None, "ps": None}
    eps = _f((fund or {}).get("eps_ttm"))
    bps = _f((fund or {}).get("bps"))
    rev = _f((fund or {}).get("revenue_ttm"))
    sh = _f((fund or {}).get("shares"))
    if eps is not None:
        out["pe"] = round(c / eps, 4)          # 负数 = 亏损（估值维度会标不适用）
    if bps is not None and bps > 0:
        out["pb"] = round(c / bps, 4)
    if rev is not None and rev > 0 and sh and sh > 0:
        out["ps"] = round(c * sh / rev, 4)
    return out


def load_codes(conn, wanted: list) -> list:
    """要算估值的港股代码：指定优先，否则取板块归属里的全部港股。"""
    if wanted:
        return [str(c).strip() for c in wanted if str(c).strip()]
    with conn.cursor() as cur:
        cur.execute("""SELECT DISTINCT code FROM sa_hk_stock_boards
                        WHERE kind IN ('industry','concept')""")
        rows = cur.fetchall()
    return [str(r[0]) for r in rows if r and r[0]]


def load_closes(conn, codes: list) -> dict:
    """{code: [(date, close), ...]}（升序）。"""
    if not codes:
        return {}
    with conn.cursor() as cur:
        cur.execute("""SELECT code, trade_date, close FROM sa_hk_kline
                        WHERE code = ANY(%s) ORDER BY code, trade_date""",
                     (codes,))
        rows = cur.fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(str(r[0]), []).append((str(r[1]), _f(r[2])))
    return out


def ensure_table(conn) -> None:
    with conn.cursor() as cur:
        # 拿不到锁最多等 20 秒：建表失败不该把整个脚本拖死。
        cur.execute("SET lock_timeout TO '20s'")
        try:
            cur.execute(oversold.DDL)
        except Exception as exc:  # noqa: BLE001
            print("[hkval] 建表跳过（可能拿不到锁）: %s" % exc, flush=True)
            return
    conn.commit()


def write_rows(conn, rows) -> int:
    """COPY 进临时表 -> 一次性 upsert（远程生产库批量写唯一可用姿势）。"""
    import io
    buf = io.StringIO()
    for r in rows:
        # COPY 文本格式里空串不是 NULL，必须写 \N（反斜杠 N）
        buf.write(chr(9).join((chr(92) + 'N') if v is None else str(v)
                             for v in r))
        buf.write(chr(10))
    buf.seek(0)
    with conn.cursor() as cur:
        cur.execute("""CREATE TEMP TABLE _hk_val_stage (
            code VARCHAR(8), trade_date DATE, close NUMERIC(12,4),
            pe_ttm NUMERIC(12,4), pb NUMERIC(12,4), ps_ttm NUMERIC(12,4),
            eps_ttm NUMERIC(14,6), bps NUMERIC(14,6),
            revenue_ttm NUMERIC(20,2), shares NUMERIC(20,2),
            source VARCHAR(24))""")
        cur.copy_expert("""COPY _hk_val_stage
            (code, trade_date, close, pe_ttm, pb, ps_ttm, eps_ttm, bps,
             revenue_ttm, shares, source) FROM STDIN""", buf)
        cur.execute("""INSERT INTO sa_hk_valuation
            (code, trade_date, close, pe_ttm, pb, ps_ttm, eps_ttm, bps,
             revenue_ttm, shares, source)
            SELECT code, trade_date, close, pe_ttm, pb, ps_ttm, eps_ttm, bps,
                   revenue_ttm, shares, source FROM _hk_val_stage
            ON CONFLICT (code, trade_date) DO UPDATE SET
              close = EXCLUDED.close, pe_ttm = EXCLUDED.pe_ttm,
              pb = EXCLUDED.pb, ps_ttm = EXCLUDED.ps_ttm,
              eps_ttm = EXCLUDED.eps_ttm, bps = EXCLUDED.bps,
              revenue_ttm = EXCLUDED.revenue_ttm, shares = EXCLUDED.shares,
              source = EXCLUDED.source, fetched_at = now()""")
    conn.commit()
    return len(rows)

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--codes", default="", help="逗号分隔的港股代码；空=全量")
    ap.add_argument("--delay", type=float, default=0.4, help="每次请求间隔秒")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少只（调试用）")
    ap.add_argument("--refresh", action="store_true", help="忽略本地 F10 缓存")
    ap.add_argument("--all-traded", action="store_true",
                    help="把**买过的**全部港股一并纳入（sa_trades side=buy）",
                    dest="all_traded")
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(connect_timeout=20, **load_db_conf())
    # 2026-12-27：读库阶段必须 autocommit，读完立刻断开。
    # psycopg2 裸连接执行第一条 SELECT 就隐式开事务，不 commit 就一直
    # idle in transaction **持着锁**。抓 F10 要几十秒到几分钟，这段时间连接
    # 一直占着 sa_hk_kline 的锁；进程一被杀或网络被掐，PG 侧的会话还会挂到
    # TCP 超时为止，期间把别人的 ALTER TABLE 堵死
    # （2026-12-27 生产事故：init_db 卡在 ALTER sa_reentry_watch 上 10 分钟，
    #  端口起不来，整套服务下线）。
    conn.autocommit = True
    ensure_table(conn)
    wanted = [c for c in str(args.codes or "").split(",") if c.strip()]
    codes = load_codes(conn, wanted)
    if args.all_traded:
        # 板块全量（D2 同行相对要用）+ 买过的港股（覆盖面跟着买入记录长）
        codes = sorted(set(codes) | set(_traded.traded_codes(conn, "hk")))
    if args.limit:
        codes = codes[:args.limit]
    print("[hkval] 待算 %d 只港股" % len(codes), flush=True)
    closes = load_closes(conn, codes)
    # 抓数阶段**完全不连库**：留着连接就是等它自己变僵尸。
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    conn = None
    rows: list = []
    ok_codes = 0
    for i, code in enumerate(codes):
        series = closes.get(code) or []
        if not series:
            continue
        reports = build_reports(fetch_f10(code, use_cache=not args.refresh))
        if not reports:
            continue
        ok_codes += 1
        for d, close in series:
            if close is None or close <= 0:
                continue
            fund = fundamentals_at(reports, d)
            if not fund:
                continue
            mult = multiples_for(close, fund)
            if all(v is None for v in mult.values()):
                continue
            rows.append((code, d, close, mult["pe"], mult["pb"], mult["ps"],
                         fund.get("eps_ttm"), fund.get("bps"),
                         fund.get("revenue_ttm"), fund.get("shares"), "em_f10"))
        if (i + 1) % 10 == 0:
            print("[hkval] 进度 %d/%d，已生成 %d 行"
                  % (i + 1, len(codes), len(rows)), flush=True)
        time.sleep(max(0.0, args.delay))
    print("[hkval] 完成：%d 只取到基本面，生成 %d 行估值" % (ok_codes, len(rows)),
          flush=True)
    if args.dry_run:
        for r in rows[-10:]:
            print("   %s" % (r,), flush=True)
        return 0
    if rows:
        # 写库走 COPY 进临时表再批量 upsert：实测 executemany 写
        # 28618 行要 15 分钟以上（远程库 + 逐行 upsert + 索引维护），
        # COPY + 一次性 INSERT ... ON CONFLICT 只要几秒。
        # 写库用**新连接**（非 autocommit，COPY 需要事务）。
        conn = psycopg2.connect(connect_timeout=30, **load_db_conf())
        write_rows(conn, rows)
        conn.close()
    conn = psycopg2.connect(connect_timeout=30, **load_db_conf())
    with conn.cursor() as cur:
        cur.execute("SELECT count(*), count(DISTINCT code) FROM sa_hk_valuation")
        n = cur.fetchone()
    print("[hkval] sa_hk_valuation 现有 %d 行 / %d 只" % (n[0], n[1]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
