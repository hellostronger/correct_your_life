# -*- coding: utf-8 -*-
"""筹码分布修正层 —— 纯计算、零 IO、可离线测。

为什么需要这一层
----------------
`chip_distribution.py` 的「三角分布 + 换手率衰减」模型有一个**结构性假设**：
流通盘里的每一份筹码都被当成「不知道是谁、在什么价位买的」均匀摊在历史成交上，
于是它只会告诉你「90% 的筹码在 X~Y 元之间」，但它**分不清谁是机构、谁是散户**。

真实盘面上这两件事差别很大：

· 机构（基金/保险/证金/社保/信托/QFII 等）拿的是**低位长期锁仓**的票，成本通常
  远低于现价，机构不会在上方价位割肉 ⇒ **上方价位的筹码基本是散户拿的**，
  模型显示的「上方压力」其实比真实压力**偏轻**。
· 股东户数骤降 = 筹码从散户手里集中到少数账户 = 上方浮筹减少 = 抛压更轻；
  户数上升则反之。

所以这一层做的事很有限、也很克制：
**不重算筹码分布**（那是 `chip_distribution.py` 的活），只在它的输出之上叠一层
「对照口径」：给出机构锁仓比例、按它把成本区间上沿往下平移、把股东户数变化
翻译成一句人话提示。**没有数据就说没有，绝不编数**。

口径纪律（与 AGENTS.md 一致）
----------------------------
1. **缺数据不补**：没有十大流通股东就不做机构修正；没有股东户数就不做集中度修正。
   两者都在 notes 里写明「未做修正」，而不是给一个看起来正常的数字。
2. **修正不是真相**：十大流通股东只有前 10 名，机构锁仓比例是真实机构持股的
   **下限**（还带披露滞后）。所以输出一律给「模型 vs 修正」两套读数，由调用方选。
3. **修正层不碰获利比例**：获利比例来自模型本身，改了就没法归因、也没法对比。
4. **集中度不编数字**：股东户数变化只给方向性提示（`concentration_hint`），
   **不给**一个假的 concentration 数值 —— 那属于凭空捏造口径。

输入契约
--------
base: `compute_chip_distribution(...)` 的输出字典（需 ok=True）。
holders: 十大流通股东明细行列表，每行 {period, holder, htype, shares, ratio}；
  `ratio` = 占**总股本**百分比（6.11 表示 6.11%），`shares` 可为 None；
  `period` = 报告期（如 "2026-09-30" / "2026Q3"），缺失时该行排在所有真实报告期之后。
holder_counts: 股东户数序列 [{date, count}]，按时间升序（内部会再排一次）。
params: 覆盖默认参数（见 DEFAULT_PARAMS）。

公开 API
--------
correct_chip_distribution(base, *, holders=None, holder_counts=None,
                          code="", name="", params=None) -> dict
"""
from __future__ import annotations

import math
import re

# 机构类型白名单：htype 归一化后**精确匹配**这套名字才算机构持仓。
# 为什么只认这几类：它们是「有披露、有季度频率、能查证」的长线资金，
# 它们的成本区间系统性低于现价，正是上方抛压模型要修正的那部分。
INSTITUTIONAL_TYPES = ("基金", "保险", "券商资管", "证金", "社保", "信托", "QFII", "港股通")

# 真实披露的 htype 写法并不统一（"证券投资基金" / "社保基金组合" / "证金公司"…），
# 只认白名单原样字符串会把明显是机构的行判成散户，比例被系统性低估。
# 所以加一张**很小的**别名表，且只映射到明确无疑的机构类型，不做模糊匹配。
_TYPE_ALIASES = {
    "证券投资基金": "基金",
    "公募基金": "基金",
    "券商资管产品": "券商资管",
    "保险公司": "保险",
    "保险资管": "保险",
    "社保基金": "社保",
    "社保基金组合": "社保",
    "中国证券金融": "证金",
    "证金公司": "证金",
    "陆股通": "港股通",
}

DEFAULT_PARAMS = {
    # 机构类型白名单（可被 params 覆盖）
    "institutional_types": list(INSTITUTIONAL_TYPES),
    # 股东户数骤降 / 上升的判定阈值（百分比）
    "count_drop_pct": -5.0,
    "count_rise_pct": 5.0,
    # ratio 的合法区间（占总股本百分比）：越界说明是脏数据，宁可丢掉也不能让比例爆掉
    "ratio_max": 100.0,
    "ratio_min": 0.0,
}

# 报告期解析：日期型（2026-09-30 / 20260930）与季度型（2026Q3 / 2026年三季度里的数字季）
_PERIOD_DATE_RE = re.compile(r"(\d{4})\D{0,2}(\d{1,2})\D{0,2}(\d{1,2})?")
_PERIOD_QUARTER_RE = re.compile(r"(\d{4})\s*[Qq季]\s*([1-4])")


# ---------------------------------------------------------------------------
# 基础工具（脏数据都在这一层被拦下）
# ---------------------------------------------------------------------------

def _norm_text(value) -> str:
    """去首尾空白 + 去掉内部所有空白字符（"券 商 资 管" → "券商资管"）。"""
    if value is None:
        return ""
    return "".join(str(value).split())


def _norm_type(value) -> str:
    """htype 归一化：纯 ASCII（QFII）统一大写，中文原样保留。"""
    s = _norm_text(value)
    if not s:
        return ""
    if all(ord(ch) < 128 for ch in s):
        return s.upper()
    return s


def _to_float(value):
    """安全转 float，返回 (值, 是否成功)。

    bool 不算数（True 不是 1% 的持股比例）；带 % 的字符串按百分数数值处理
    （"6.11%" → 6.11）；nan/inf 一律判失败。
    """
    if value is None or isinstance(value, bool):
        return None, False
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        s = str(value).strip()
        if not s:
            return None, False
        if s.endswith("%"):
            s = s[:-1].strip()
        try:
            v = float(s)
        except (TypeError, ValueError):
            return None, False
    if not math.isfinite(v):
        return None, False
    return v, True


def _period_key(period):
    """报告期 → 可比较的排序键 (年, 月, 日, 原串)。

    缺报告期返回 (-1,-1,-1,"")，**排在所有真实报告期之前**：这样同一 holder
    只要有一行带报告期，带报告期的那条永远胜出；全都缺报告期时则只剩一条
    （去重阶段会被点名），不会因为无法排序而把多期持股重复累加。
    """
    s = _norm_text(period)
    if not s:
        return (-1, -1, -1, "")
    m = _PERIOD_QUARTER_RE.search(s)
    if m:
        return (int(m.group(1)), int(m.group(2)) * 3, 0, s)
    m = _PERIOD_DATE_RE.search(s)
    if m:
        year = int(m.group(1))
        month = int(m.group(2))
        day = int(m.group(3) or 0)
        if 1 <= month <= 12:
            return (year, month, day, s)
    return (-1, -1, -1, s)


def _is_institutional(htype: str, types: set) -> bool:
    """htype 是否属于机构白名单（精确匹配 + 小别名表）。"""
    if not htype:
        return False
    if htype in types:
        return True
    canonical = _TYPE_ALIASES.get(htype)
    return bool(canonical) and canonical in types


# ---------------------------------------------------------------------------
# 十大流通股东 -> 机构锁仓比例
# ---------------------------------------------------------------------------

def _collect_institutional(holders, params, notes, warnings):
    """解析十大流通股东，算出机构锁仓比例。

    返回 (institutional_lock_pct|None, breakdown, rows_total)：
    · pct = None 表示「一条有效数据都没有」→ 不做机构修正（没有证据 ≠ 没有机构）
    · pct = 0.0 表示「数据有效但前十名里没有机构」→ 这是真实结论，不是缺数据
    """
    types = set()
    for t in (params.get("institutional_types") or []):
        nt = _norm_type(t)
        if nt:
            types.add(nt)
    if not types:
        types = set(_norm_type(t) for t in INSTITUTIONAL_TYPES)
    ratio_max, _ = _to_float(params.get("ratio_max"))
    ratio_min, _ = _to_float(params.get("ratio_min"))
    if ratio_max is None:
        ratio_max = 100.0
    if ratio_min is None:
        ratio_min = 0.0

    rows = []
    anon_seq = 0
    for raw in (holders or []):
        if not isinstance(raw, dict):
            warnings.append("十大流通股东里出现非字典行，已跳过")
            continue
        value, ok = _to_float(raw.get("ratio"))
        if not ok:
            warnings.append("十大流通股东行 ratio 缺失或不是数字（%r），已跳过"
                            % (raw.get("ratio"),))
            continue
        if value > ratio_max or value < ratio_min:
            warnings.append("十大流通股东行 ratio 越界（%.4f 不在 [%.1f, %.1f]），已跳过"
                            % (value, ratio_min, ratio_max))
            continue
        name = _norm_text(raw.get("holder"))
        if not name:
            anon_seq += 1
            key = "#匿名%d" % anon_seq
            warnings.append("十大流通股东行缺 holder 名称，按独立行计入（无法按名去重）")
        else:
            key = name
        rows.append({"key": key, "holder": name, "htype": _norm_type(raw.get("htype")),
                     "ratio": value, "period": _norm_text(raw.get("period")),
                     "pkey": _period_key(raw.get("period"))})

    if not rows:
        return None, [], 0

    # 去重一：同一 holder 同一报告期出现多行 → 只留一行。
    # 若两行类型不一致，保留**机构类型**那条（宁可少算也不能把机构持股漏掉）。
    seen = {}
    deduped = []
    for r in rows:
        key = (r["key"], r["pkey"])
        prev = seen.get(key)
        if prev is None:
            seen[key] = r
            deduped.append(r)
            continue
        prev_inst = _is_institutional(prev["htype"], types)
        new_inst = _is_institutional(r["htype"], types)
        if new_inst and not prev_inst:
            prev["htype"] = r["htype"]
            prev["ratio"] = r["ratio"]
            warnings.append("同一 holder 同一报告期出现多行且类型不一致，已改取机构类型那条")
        else:
            warnings.append("同一 holder 同一报告期出现多行，已按首次出现去重")

    # 去重二：同一 holder 只取**最新报告期**那一条（老报告期的持股已变，
    # 累加进去等于把同一家机构在几个季度里的持股数加在一起 → 比例爆掉）。
    latest = {}
    stale = 0
    for r in deduped:
        cur = latest.get(r["key"])
        if cur is None or r["pkey"] > cur["pkey"]:
            if cur is not None:
                stale += 1
            latest[r["key"]] = r
        else:
            stale += 1
    if stale:
        notes.append("同一 holder 只取最新报告期那一条，去掉 %d 行旧报告期/重复行"
                     % stale)

    inst_rows = [r for r in latest.values() if _is_institutional(r["htype"], types)]
    total = sum(r["ratio"] for r in inst_rows)
    breakdown = [{"holder": r["holder"], "htype": r["htype"],
                  "period": r["period"], "ratio": round(r["ratio"], 4)}
                 for r in sorted(inst_rows, key=lambda x: -x["ratio"])]

    if inst_rows:
        kinds = sorted(set(r["htype"] for r in inst_rows))
        notes.append("机构锁仓比例 %.4f%%：%d 家机构最新报告期持股占总股本之和"
                     "（类型：%s）" % (total, len(inst_rows), "/".join(kinds)))
    else:
        notes.append("十大流通股东前 10 名里没有机构类型持股，机构锁仓比例 0%")
    return round(total, 4), breakdown, len(rows)


# ---------------------------------------------------------------------------
# 股东户数 -> 筹码集中度方向
# ---------------------------------------------------------------------------

def _parse_counts(holder_counts, warnings):
    """股东户数序列 → 升序列表 [{date, count}]。脏行直接丢弃并记 warning。"""
    items = []
    for raw in (holder_counts or []):
        if not isinstance(raw, dict):
            warnings.append("股东户数里出现非字典行，已跳过")
            continue
        value, ok = _to_float(raw.get("count"))
        if not ok:
            warnings.append("股东户数行 count 缺失或不是数字（%r），已跳过"
                            % (raw.get("count"),))
            continue
        if value <= 0:
            warnings.append("股东户数行 count 非正数（%.4f），已跳过" % value)
            continue
        items.append({"date": _norm_text(raw.get("date")), "count": value})
    items.sort(key=lambda x: x["date"])
    return items


# ---------------------------------------------------------------------------
# 修正层主入口
# ---------------------------------------------------------------------------

def _error_out(message, code="", name="", notes=None, warnings=None):
    """统一的失败返回：字段名与成功路径保持一致，别让调用方到处 if/else。"""
    return {
        "ok": False,
        "error": message,
        "code": code,
        "name": name,
        "base_ok": False,
        "base_method": None,
        "base_data": None,
        "institutional_lock_pct": None,
        "institutional_holders": [],
        "count_change_pct": None,
        "count_period": None,
        "corrected_cost_90": None,
        "corrected_avg_cost": None,
        "pressure_shift_pct": None,
        "concentration_hint": None,
        "comparison": {"model": {}, "corrected": {}, "diff": {}},
        "notes": list(notes or []),
        "caveats": [],
        "warnings": list(warnings or []),
        "params": {},
        "method": "",
    }


def correct_chip_distribution(base: dict, *, holders: list = None,
                              holder_counts: list = None,
                              code: str = "", name: str = "",
                              params: dict = None) -> dict:
    """在筹码分布模型输出之上叠一层「对照口径」修正。

    做四件事（每件都写进 notes，可逐条追溯）：
    1. 机构锁仓比例 institutional_lock_pct：十大流通股东里机构类型的最新持股之和；
    2. 上方抛压修正：机构筹码在下方 ⇒ 上方价位多为散户持仓 ⇒ 实际压力重于模型，
       按 `upper_shift = (cost_90[1] - avg_cost) * institutional_lock_pct / 100`
       把成本区间上沿往下平移、平均成本下移一半偏移；
    3. 股东户数方向提示：骤降 = 筹码集中（上方浮筹少），上升 = 筹码分散（抛压更重）；
    4. 对照口径：model / corrected / diff 同时输出，两套读数都由调用方选。

    **不做 IO、不联网、不碰数据库、不导入 app 模块**。
    **不修改传入的 base / holders / holder_counts**（只读不改）。
    """
    p = dict(DEFAULT_PARAMS)
    for k, v in (params or {}).items():
        if k in p:
            p[k] = v

    if not isinstance(base, dict) or not base:
        return _error_out("筹码分布模型输出为空，无法做修正", code, name,
                          notes=["模型输出为空，未做任何修正"])
    if base.get("ok") is not True:
        msg = base.get("error") or "ok 不为 True"
        return _error_out("筹码分布模型输出不可用：%s" % msg,
                          code or _norm_text(base.get("code")),
                          name or _norm_text(base.get("name")),
                          notes=["模型层未给出可用读数，未做任何修正"])

    code = code or _norm_text(base.get("code"))
    name = name or _norm_text(base.get("name"))

    notes: list = []
    warnings: list = []

    # ---------------- 1. 机构锁仓比例 ----------------
    if not holders:
        notes.append("无十大流通股东数据，未做机构修正")
        institutional_lock_pct = None
        breakdown = []
    else:
        institutional_lock_pct, breakdown, _rows = _collect_institutional(
            holders, p, notes, warnings)
        if institutional_lock_pct is None:
            notes.append("十大流通股东数据无一条可用，未做机构修正")

    # ---------------- 2. 上方抛压修正 ----------------
    avg_cost, _ = _to_float(base.get("avg_cost"))
    cost90_raw = base.get("cost_90")
    cost90 = None
    if isinstance(cost90_raw, (list, tuple)) and len(cost90_raw) >= 2:
        lo, ok_lo = _to_float(cost90_raw[0])
        hi, ok_hi = _to_float(cost90_raw[1])
        if ok_lo and ok_hi:
            cost90 = [lo, hi]

    corrected_cost90 = None
    corrected_avg = None
    pressure_pct = None
    upper_shift = None

    if institutional_lock_pct is None:
        notes.append("无机构锁仓比例，未平移成本区间")
    elif avg_cost is None or cost90 is None:
        notes.append("模型未给出平均成本/成本区间，无法做上方抛压修正")
    else:
        lo, hi = cost90
        if hi <= avg_cost:
            upper_shift = 0.0
            corrected_cost90 = [round(lo, 4), round(hi, 4)]
            corrected_avg = round(avg_cost, 4)
            pressure_pct = 0.0
            notes.append("模型成本区间上沿不高于平均成本，上方抛压修正无意义（未平移）")
        else:
            upper_shift = (hi - avg_cost) * institutional_lock_pct / 100.0
            corrected_cost90 = [round(lo, 4), round(hi - upper_shift, 4)]
            corrected_avg = round(avg_cost - upper_shift / 2.0, 4)
            if avg_cost > 0:
                pressure_pct = round(upper_shift / avg_cost * 100.0, 4)
            notes.append(
                "上方抛压修正：模型假设流通盘均匀分布，机构筹码成本低于现价且集中在下方 ⇒ "
                "上方价位筹码多为散户持仓，实际压力重于模型。"
                "公式 upper_shift = (cost_90上沿 %.4f - avg_cost %.4f) × %.4f%% = %.4f 元；"
                "corrected_cost_90 = [%.4f, %.4f]；"
                "corrected_avg_cost = avg_cost - upper_shift/2 = %.4f"
                % (hi, avg_cost, institutional_lock_pct, upper_shift,
                   lo, hi - upper_shift, corrected_avg))
            if corrected_cost90[1] < corrected_cost90[0]:
                warnings.append("修正后成本区间上沿低于下沿（区间倒挂），该票以模型值为准")

    # ---------------- 3. 股东户数方向提示 ----------------
    count_change_pct = None
    count_period = None
    concentration_hint = None
    if not holder_counts:
        notes.append("无股东户数数据，未做集中度修正")
    else:
        items = _parse_counts(holder_counts, warnings)
        if len(items) < 2:
            notes.append("股东户数样本不足 2 期，未做集中度修正")
        else:
            prev, latest = items[-2], items[-1]
            count_change_pct = round((latest["count"] / prev["count"] - 1.0) * 100.0, 4)
            count_period = {"prev_date": prev["date"], "prev_count": prev["count"],
                            "latest_date": latest["date"], "latest_count": latest["count"]}
            drop_pct, _ = _to_float(p.get("count_drop_pct"))
            rise_pct, _ = _to_float(p.get("count_rise_pct"))
            if drop_pct is None:
                drop_pct = -5.0
            if rise_pct is None:
                rise_pct = 5.0
            notes.append("股东户数变化 %+.2f%%（%s: %.0f 户 → %s: %.0f 户，样本 %d 期）"
                         % (count_change_pct, prev["date"], prev["count"],
                            latest["date"], latest["count"], len(items)))
            if count_change_pct <= drop_pct:
                notes.append("股东户数骤降 %+.2f%%（减少 %.2f%%），筹码集中，上方浮筹减少"
                             % (count_change_pct, abs(count_change_pct)))
                concentration_hint = (
                    "股东户数骤降 %.2f%%：筹码集中，上方浮筹减少，实际抛压可能弱于模型"
                    % abs(count_change_pct))
            elif count_change_pct >= rise_pct:
                notes.append("股东户数上升 %+.2f%%（增加 %.2f%%），筹码分散，上方抛压更重"
                             % (count_change_pct, abs(count_change_pct)))
                concentration_hint = (
                    "股东户数上升 %.2f%%：筹码分散，上方浮筹增加，实际抛压可能重于模型"
                    % abs(count_change_pct))
            else:
                notes.append("股东户数变化 %+.2f%%，在 ±%.0f%% 常态区间内，未做集中度方向修正"
                             % (count_change_pct, abs(drop_pct)))
                concentration_hint = (
                    "股东户数变化 %+.2f%%：在 ±%.0f%% 常态区间内，未做集中度方向修正"
                    % (count_change_pct, abs(drop_pct)))

    # ---------------- 4. 对照口径 ----------------
    profit_ratio = base.get("profit_ratio")
    concentration_90 = base.get("concentration_90")
    comparison = {
        "model": {
            "profit_ratio": profit_ratio,
            "avg_cost": avg_cost,
            "cost_90": [round(cost90[0], 4), round(cost90[1], 4)] if cost90 else None,
            "concentration_90": concentration_90,
        },
        "corrected": {
            "avg_cost": corrected_avg,
            "cost_90": list(corrected_cost90) if corrected_cost90 else None,
            "institutional_lock_pct": institutional_lock_pct,
            "count_change_pct": count_change_pct,
            "concentration_hint": concentration_hint,
        },
        "diff": {
            "avg_cost": (round(corrected_avg - avg_cost, 4)
                         if corrected_avg is not None and avg_cost is not None else None),
            "cost_90_low": (round(corrected_cost90[0] - cost90[0], 4)
                            if corrected_cost90 and cost90 else None),
            "cost_90_high": (round(corrected_cost90[1] - cost90[1], 4)
                             if corrected_cost90 and cost90 else None),
            "pressure_shift_pct": pressure_pct,
        },
    }

    caveats = [
        "这是修正口径，不是真实持仓成本：机构锁仓比例来自十大流通股东披露，有滞后且不完整",
        "十大流通股东只有前 10 名，机构锁仓比例是真实机构持股的下限，不是全量",
        "股东户数是季度频率，与日 K 模型的时间尺度不一致，只能作方向性提示",
        "修正只平移成本区间上沿与平均成本，不改获利比例、不改筹码峰、不改集中度数值",
        "对照口径同时给出模型值与修正值：对外引用时必须写明用的是哪一套",
    ]

    method = ("筹码分布修正层：三角衰减模型 + 机构锁仓上方抛压修正 + 股东户数方向提示"
              "（不改动模型获利比例与筹码峰）")

    return {
        "ok": True,
        "code": code,
        "name": name,
        "base_ok": True,
        "base_method": base.get("method"),
        "base_data": base.get("data"),
        "base_warnings": list(base.get("warnings") or []),
        "institutional_lock_pct": institutional_lock_pct,
        "institutional_holders": breakdown,
        "count_change_pct": count_change_pct,
        "count_period": count_period,
        "corrected_cost_90": corrected_cost90,
        "corrected_avg_cost": corrected_avg,
        "pressure_shift_pct": pressure_pct,
        "concentration_hint": concentration_hint,
        "comparison": comparison,
        "notes": notes,
        "caveats": caveats,
        "warnings": warnings,
        "params": p,
        "method": method,
    }
