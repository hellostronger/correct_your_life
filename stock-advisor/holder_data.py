# -*- coding: utf-8 -*-
"""股东研究数据适配层（2026-12-20 需求 id=10 的取数侧）。

背景
----
需求原文：「筹码分布应支持股东户数/十大流通股东修正」。
筹码模型（chip_distribution.py）是「三角分布 + 换手率衰减」的自算模型，
它不知道主力是谁、也不知道上方抛压来自谁。本模块负责把**真实披露口径**的
股东数据取出来、归一化，交给 chip_correction.py 做修正层。

数据源（实测，2026-12-20）
-------------------------
1. **东财 F10 股东研究**（emweb.securities.eastmoney.com 的
   PC_HSF10/ShareholderResearch/PageAjax?code=SH600519）
   · gdrs  股东户数序列：END_DATE / HOLDER_TOTAL_NUM（户数）/
             TOTAL_NUM_RATIO（环比 %）/ AVG_FREE_SHARES（户均流通股）/
             HOLD_FOCUS（集中度定性，如「非常分散」）
   · sdgd  十大股东明细：HOLDER_RANK / HOLDER_NAME / SHARES_TYPE
             （"流通A股"）/ HOLD_NUM（股数）/ HOLD_NUM_RATIO（占比 %）/
             HOLD_NUM_CHANGE（增减）/ CHANGE_RATIO
   注意：**只支持 A 股**，港股代码（02513）返回 status/message，没有数据。
2. **sa_holder_inst**（库里已有的十大股东机构明细，institution_signals.py 采集）
   注意：**港股那部分是坏的** —— 2026-12-20 实测 9 个港股代码
   （00100/00136/01024/01368/01888/02513/06658/09696/09896）每个 736 行，
   **内容完全相同**（都是 09896 平安的股东明细）—— 采集时把同一份数据写到了
   多个代码下。所以本模块对库里的数据做**重复污染检测**：同一份股东明细
   出现在多个 code 下 ⇒ 判定为不可信 ⇒ 不参与修正，只在说明里讲清楚。
   A 股的 29 个代码内容互不相同，通过检测。

口径纪律
--------
- 十大流通股东**只有前 10 名** ⇒ 机构持股比例是**下限**，不是全量。
- 股东户数是**季报**数据，最新报告期通常滞后 1~2 个月。
- 港股两者都拿不到 ⇒ 一律说「没有」，不拿 A 股口径硬套。
"""
from __future__ import annotations

import json
import urllib.request

from institution_signals import classify_holder

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_HOLDER_RESEARCH_URL = ("https://emweb.securities.eastmoney.com/PC_HSF10/"
                        "ShareholderResearch/PageAjax?code=%s")
_REFERER = "https://emweb.securities.eastmoney.com/"

# 股东户数落库（缓存用）：采集是慢接口，每次现抓会拖慢接口
DDL = """
-- 股东户数（需求 id=10：筹码集中度修正的输入）
CREATE TABLE IF NOT EXISTS sa_holder_count (
  code        VARCHAR(8)  NOT NULL,
  stat_date   DATE        NOT NULL,
  holder_num  BIGINT,
  change_pct  NUMERIC(12,4),
  avg_free_shares NUMERIC(24,4),
  focus       VARCHAR(32) NOT NULL DEFAULT '',
  source      VARCHAR(32) NOT NULL DEFAULT '',
  fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (code, stat_date)
);
CREATE INDEX IF NOT EXISTS idx_sa_holder_count_code
  ON sa_holder_count (code, stat_date DESC);

-- 十大股东明细（东财 F10 股东研究口径；SHARES_TYPE 可区分流通A股）
CREATE TABLE IF NOT EXISTS sa_holder_top (
  code        VARCHAR(8)  NOT NULL,
  stat_date   DATE        NOT NULL,
  rank_no     INTEGER     NOT NULL DEFAULT 0,
  holder_name VARCHAR(160) NOT NULL,
  htype       VARCHAR(16) NOT NULL DEFAULT '',
  shares      NUMERIC(24,4),
  ratio       NUMERIC(12,4),
  shares_type VARCHAR(32) NOT NULL DEFAULT '',
  source      VARCHAR(32) NOT NULL DEFAULT '',
  fetched_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (code, stat_date, holder_name)
);
CREATE INDEX IF NOT EXISTS idx_sa_holder_top_code
  ON sa_holder_top (code, stat_date DESC);
"""


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def em_secucode(code: str) -> str:
    """代码 → 东财 SECUCODE：600519 → SH600519。"""
    c = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(c) == 6:
        return ("SH" if c[0] in "56" else
                "BJ" if c[0] in "489" else "SZ") + c
    return ""


def fetch_em_holder_research(code: str, timeout: int = 20) -> dict:
    """东财 F10 股东研究原始数据。取不到返回 {}（**不抛异常**）。

    返回 {"holders": [十大股东原始行], "counts": [股东户数原始行]}
    """
    sec = em_secucode(code)
    if not sec:
        return {}
    url = _HOLDER_RESEARCH_URL % sec
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Referer": _REFERER})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:                     # noqa: BLE001
        return {}
    if not isinstance(payload, dict):
        return {}
    holders = payload.get("sdgd") if isinstance(payload.get("sdgd"), list) else []
    counts = payload.get("gdrs") if isinstance(payload.get("gdrs"), list) else []
    return {"holders": holders, "counts": counts}


def normalize_holders(rows: list, total_shares: float = None) -> list:
    """十大股东原始行 → chip_correction 认的格式。

    {period, holder, htype, shares, ratio}
      · period  报告期（END_DATE 前 10 位）
      · htype   机构类型（借 institution_signals.classify_holder，非机构 = ""）
      · ratio   **占总股本百分比**
                优先用 HOLD_NUM ÷ 总股本 算（自己算，口径自洽）；
                拿不到总股本才退回东财给的 HOLD_NUM_RATIO，并在 ratio_source 标明。
    """
    out = []
    ts = _num(total_shares)
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        name = str(r.get("HOLDER_NAME") or "").strip()
        if not name:
            continue
        period = str(r.get("END_DATE") or "")[:10]
        shares = _num(r.get("HOLD_NUM"))
        if not shares or shares <= 0:
            continue
        if ts and ts > 0:
            ratio = shares / ts * 100.0
            ratio_src = "computed_from_total_shares"
        else:
            ratio = _num(r.get("HOLD_NUM_RATIO"))
            ratio_src = "em_hold_num_ratio"
        if ratio is None:
            continue
        out.append({
            "period": period,
            "holder": name[:120],
            "htype": classify_holder(name),
            "shares": shares,
            "ratio": round(ratio, 4),
            "shares_type": str(r.get("SHARES_TYPE") or ""),
            "rank": _num(r.get("HOLDER_RANK")),
            "ratio_source": ratio_src,
        })
    out.sort(key=lambda x: (-(x.get("rank") or 0), x.get("holder") or ""))
    return out


def normalize_counts(rows: list) -> list:
    """股东户数原始行 → chip_correction 认的格式：{date, count, change_pct}。

    chip_correction 期望的键是 date/count（见它的 _parse_counts），
    这里同时保留东财给的环比（TOTAL_NUM_RATIO）与户均流通股。
    """
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        d = str(r.get("END_DATE") or "")[:10]
        cnt = _num(r.get("HOLDER_TOTAL_NUM"))
        if not d or not cnt:
            continue
        out.append({
            "date": d,
            "count": cnt,
            "change_pct": _num(r.get("TOTAL_NUM_RATIO")),
            "avg_free_shares": _num(r.get("AVG_FREE_SHARES")),
            "focus": str(r.get("HOLD_FOCUS") or ""),
        })
    out.sort(key=lambda x: x["date"], reverse=True)
    return out


def save_counts(cur, code: str, rows: list, source: str = "em_f10") -> int:
    """股东户数落库（upsert）。返回写入行数。"""
    vals = []
    for r in rows or []:
        d = str(r.get("date") or "")[:10]
        if not d or r.get("count") is None:
            continue
        vals.append((code, d, int(r["count"]), r.get("change_pct"),
                     r.get("avg_free_shares"), str(r.get("focus") or "")[:32],
                     source))
    if not vals:
        return 0
    from psycopg2.extras import execute_values
    execute_values(cur,
                   "INSERT INTO sa_holder_count (code, stat_date, holder_num, "
                   "change_pct, avg_free_shares, focus, source) VALUES %s "
                   "ON CONFLICT (code, stat_date) DO UPDATE SET "
                   "holder_num = EXCLUDED.holder_num, "
                   "change_pct = EXCLUDED.change_pct, "
                   "avg_free_shares = EXCLUDED.avg_free_shares, "
                   "focus = EXCLUDED.focus, source = EXCLUDED.source",
                   vals, page_size=200)
    return len(vals)


def recompute_ratios(rows: list, total_shares: float) -> list:
    """用总股本把 ratio 统一重算成「占总股本百分比」。

    为什么必须重算：上游给的占比口径不统一（东财 HOLDER_NUM_RATIO 在有
    限售股的票上是占流通股本比、在全流通票上才是占总股本比），混着算会让
    「机构锁仓比例」在不同票之间不可比。**自己用股数 ÷ 总股本算**口径才统一。
    """
    ts = _num(total_shares)
    if not ts or ts <= 0:
        return list(rows or [])
    out = []
    for r in rows or []:
        row = dict(r)
        sh = _num(row.get("shares"))
        if sh and sh > 0:
            row["ratio"] = round(sh / ts * 100.0, 4)
            row["ratio_source"] = "computed_from_total_shares"
        out.append(row)
    return out


def load_counts(cur, code: str, limit: int = 8) -> list:
    """从库里读股东户数序列（按日期倒序）。"""
    try:
        cur.execute("SELECT stat_date, holder_num, change_pct, avg_free_shares, "
                    "focus FROM sa_holder_count WHERE code = %s "
                    "ORDER BY stat_date DESC LIMIT %s", (code, int(limit)))
        return [{"date": str(r[0])[:10], "count": r[1],
                 "change_pct": _num(r[2]), "avg_free_shares": _num(r[3]),
                 "focus": str(r[4] or "")} for r in cur.fetchall()]
    except Exception:                     # noqa: BLE001
        return []


def save_top(cur, code: str, rows: list, source: str = "em_f10") -> int:
    """十大股东明细落库（upsert）。返回写入行数。"""
    vals = []
    for r in rows or []:
        d = str(r.get("period") or "")[:10]
        name = str(r.get("holder") or "").strip()
        if not d or not name:
            continue
        vals.append((code, d, int(r.get("rank") or 0), name[:160],
                     str(r.get("htype") or "")[:16], r.get("shares"),
                     r.get("ratio"), str(r.get("shares_type") or "")[:32],
                     source))
    if not vals:
        return 0
    from psycopg2.extras import execute_values
    execute_values(cur,
                   "INSERT INTO sa_holder_top (code, stat_date, rank_no, "
                   "holder_name, htype, shares, ratio, shares_type, source) "
                   "VALUES %s ON CONFLICT (code, stat_date, holder_name) "
                   "DO UPDATE SET rank_no = EXCLUDED.rank_no, "
                   "htype = EXCLUDED.htype, shares = EXCLUDED.shares, "
                   "ratio = EXCLUDED.ratio, shares_type = EXCLUDED.shares_type, "
                   "source = EXCLUDED.source", vals, page_size=200)
    return len(vals)


def load_top(cur, code: str, periods: int = 4) -> list:
    """从库里读十大股东明细（最近 N 个报告期，chip_correction 的输入格式）。"""
    try:
        cur.execute("SELECT DISTINCT stat_date FROM sa_holder_top WHERE code = %s "
                    "ORDER BY stat_date DESC LIMIT %s", (code, int(periods)))
        ps = [r[0] for r in cur.fetchall()]
        if not ps:
            return []
        cur.execute("SELECT stat_date, holder_name, htype, shares, ratio, "
                    "shares_type, rank_no FROM sa_holder_top "
                    "WHERE code = %s AND stat_date = ANY(%s) "
                    "ORDER BY stat_date DESC, rank_no", (code, ps))
        return [{"period": str(r[0])[:10], "holder": str(r[1] or ""),
                 "htype": str(r[2] or ""), "shares": _num(r[3]),
                 "ratio": _num(r[4]), "shares_type": str(r[5] or ""),
                 "rank": _num(r[6])} for r in cur.fetchall()]
    except Exception:                     # noqa: BLE001
        return []


def load_db_holders(cur, code: str, periods: int = 4) -> list:
    """从 sa_holder_inst 读某只票的十大股东机构明细（最近 N 个报告期）。"""
    try:
        cur.execute("SELECT DISTINCT period FROM sa_holder_inst WHERE code = %s "
                    "ORDER BY period DESC LIMIT %s", (code, int(periods)))
        ps = [r[0] for r in cur.fetchall()]
        if not ps:
            return []
        cur.execute("SELECT period, holder, htype, shares, ratio "
                    "FROM sa_holder_inst WHERE code = %s AND period = ANY(%s) "
                    "ORDER BY period DESC, ratio DESC NULLS LAST", (code, ps))
        return [{"period": str(r[0])[:10], "holder": str(r[1] or ""),
                 "htype": str(r[2] or ""), "shares": _num(r[3]),
                 "ratio": _num(r[4])} for r in cur.fetchall()]
    except Exception:                     # noqa: BLE001
        return []


def duplicated_codes(cur, period) -> dict:
    """同一份股东明细被写到了哪几个 code 下（采集污染检测）。

    返回 {code: [同内容的其它 code]}。判断依据：同一报告期下，各 code 的
    (holder, shares, ratio) 集合完全相同 ⇒ 采集时复制了同一份数据。
    """
    try:
        cur.execute("SELECT code, holder, shares, ratio FROM sa_holder_inst "
                    "WHERE period = %s", (period,))
        rows = cur.fetchall()
    except Exception:                     # noqa: BLE001
        return {}
    sig: dict = {}
    for code, holder, shares, ratio in rows:
        key = (str(holder or ""), str(shares), str(ratio))
        sig.setdefault(str(code), set()).add(key)
    # 少于 3 行的 code 不参与判定（样本太小，撞车是巧合的概率高）
    groups: dict = {}
    for code, keys in sig.items():
        if len(keys) < 3:
            continue
        groups.setdefault(frozenset(keys), []).append(code)
    dup: dict = {}
    for codes in groups.values():
        if len(codes) < 2:
            continue
        for c in codes:
            dup[c] = sorted(x for x in codes if x != c)
    return dup


def trust_note(cur, code: str, rows: list) -> tuple:
    """这批库里股东数据能不能用。返回 (trusted, 说明)。

    2026-12-20 实测：9 个港股代码的 sa_holder_inst 内容完全相同（平安的
    股东明细被写到了所有港股代码下）—— 这种数据一旦进修正层，会算出
    「机构锁仓 49.56%」这种离谱结论。宁可不给修正，也不给错的修正。
    """
    if not rows:
        return False, "库里没有该代码的股东明细"
    period = str(rows[0].get("period") or "")[:10]
    if not period:
        return False, "库里股东明细缺报告期"
    dup = duplicated_codes(cur, period)
    others = dup.get(str(code))
    if others:
        return False, ("库里该代码的股东明细与 %s 完全相同，判定为采集重复污染，"
                       "不用于修正" % "、".join(others[:5]))
    return True, "库里股东明细通过重复污染检测"
