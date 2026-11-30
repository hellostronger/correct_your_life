# -*- coding: utf-8 -*-
"""日内总资产曲线：某个交易日盘中的总资产变化（折人民币）。

与日级曲线 daily_assets.py 口径逐字对齐，勿改：
  total(t) = Σ 持仓(code, t) × price(code, t) × (hk ? fx : 1) + 真实现金(t)
- 持仓/现金按**成交时刻精确分段**：sa_trades 带时分秒，每笔成交即时切换
  持仓与现金（买入前不计入该股、卖出即减仓、现金同步扣减），与真实账户
  逐段一致；无时刻的老成交（"00:00" / 空 / 坏值）按开盘 09:30 处理。
- fx 统一**当前**汇率折算两端（与日级同款：没有历史日汇率表，不伪造）。
- 缺价：单票全天无价 → 剔除其市值并进 missing_codes、price_complete=False
  （与日级「缺价不猜价、点名透出」同款）；日内中段缺价 → 前向填充最后一价。
- 费用/汇兑损益不计入（现金阶梯按成交记录价，调用方在 notes 注明）。

本模块**纯计算零 IO**（不 import app/psycopg2，与 daily_assets 同款 deps 注入）：

    deps = {
      "trades_on_day":       () -> [{code, side, price, shares, hhmm, is_hk}],
                             # hhmm "HH:MM"；空/None/"00:00"/坏值 → 09:30
      "close_positions":     () -> {code: shares},   # 当日收盘持仓（净>0）
      "close_cash_cny":      () -> float,            # 当日真实现金（折 CNY）
      "prev_close_total_cny":() -> float | None,     # 上一交易日日级 total
      "minute_prices":       (code) -> [(hhmm, price)],  # 升序价序列，缺源回 []
      "fx":                  () -> float,
      "now_hhmm":            () -> str | None,       # 仅今天传，算 stale_min
    }

非交易日判断在调用方（端点）：模块只对给定 date 做重演。
"""
from __future__ import annotations

import re
from bisect import bisect_right

OPEN_HHMM = "09:30"
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_POINTS = 2000          # 防脏数据撑爆输出（正常 1 分钟分时 ~242 点）


def is_hk_code(code: str) -> bool:
    """与 daily_assets.is_hk_code 同款：纯 5 位数字 = 港股。"""
    s = str(code or "")
    return len(s) == 5 and s.isdigit()


def norm_hhmm(v) -> str:
    """归一化到 "HH:MM"。空 / None / "00:00" / 坏值 → 09:30（老成交无时刻按开盘）。"""
    s = str(v or "").strip()
    if not s:
        return OPEN_HHMM
    if " " in s:                        # "2026-11-28 09:35:00" -> "09:35:00"
        s = s.split(" ", 1)[1]
    m = _HHMM_RE.match(s[:5])
    if not m:
        return OPEN_HHMM
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return OPEN_HHMM
    if h == 0 and mi == 0:
        return OPEN_HHMM
    return "%02d:%02d" % (h, mi)


def _hhmm_min(hhmm: str) -> int:
    h, mi = hhmm.split(":")
    return int(h) * 60 + int(mi)


def _step_at(times: list, values: list, t: str):
    """阶梯取值：最后一个 时刻 <= t 的值；没有则返回 None（由调用方回退开盘值）。"""
    i = bisect_right(times, t) - 1
    if i < 0:
        return None
    return values[i]


def _day_trades(trades) -> dict:
    """当日成交按 code 聚成 [(hhmm, side, shares, cash_delta_cny)]（原币×fx 由调用方折好）。"""
    out: dict[str, list] = {}
    for t in (trades or []):
        code = str(t.get("code") or "")
        side = str(t.get("side") or "").lower()
        try:
            shares = int(t.get("shares") or 0)
            price = float(t.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if not code or shares <= 0 or price <= 0 or side not in ("buy", "sell"):
            continue
        out.setdefault(code, []).append(
            (norm_hhmm(t.get("hhmm")), side, shares, t))
    for lst in out.values():
        lst.sort(key=lambda x: x[0])     # 稳定：同刻保持传入顺序
    return out


def build_intraday(deps: dict, date: str) -> dict:
    """重演某交易日的日内总资产。输出见模块 docstring；异常路径 ready=False。"""
    out = {"ready": False, "error": None, "date": date, "points": [],
           "open_total_cny": None, "close_total_cny": None,
           "prev_close_total_cny": None, "change_vs_prev_close_cny": None,
           "change_vs_open_cny": None, "peak": None, "lowest": None,
           "missing_codes": [], "price_complete": True, "codes_used": [],
           "stale_min": None, "notes": []}
    if not date or not _DATE_RE.match(str(date)):
        out["error"] = "date 必须是 YYYY-MM-DD"
        return out
    try:
        import datetime as _dt
        _dt.date.fromisoformat(str(date))     # 2026-13-01 过正则过不了这里
    except ValueError:
        out["error"] = "date 不是真实日历日：%s" % date
        return out
    try:
        fx = float(deps["fx"]())
    except Exception as exc:                          # noqa: BLE001
        out["error"] = "fx 不可用：%s" % str(exc)[:80]
        return out
    if not (0.1 < fx < 10):
        out["error"] = "fx 越界（%r），拒绝计算" % fx
        return out

    close_pos = {str(c): int(s or 0)
                 for c, s in (deps["close_positions"]() or {}).items()
                 if int(s or 0) > 0}
    close_cash = float(deps["close_cash_cny"]() or 0.0)
    trades = _day_trades(deps["trades_on_day"]())
    prev_total = deps["prev_close_total_cny"]()
    prev_total = float(prev_total) if prev_total is not None else None

    # ---- 开盘前状态：收盘 反推（当日成交回退）----
    open_pos = dict(close_pos)
    open_cash = close_cash
    for code, lst in trades.items():
        k = fx if is_hk_code(code) else 1.0
        for _, side, shares, t in lst:
            try:
                px = float(t.get("price") or 0)
            except (TypeError, ValueError):
                px = 0.0
            if px <= 0:
                continue
            sign = -1 if side == "buy" else 1
            open_cash -= sign * px * shares * k       # 反向回退现金
        buys = sum(x[2] for x in lst if x[1] == "buy")
        sells = sum(x[2] for x in lst if x[1] == "sell")
        open_pos[code] = open_pos.get(code, 0) - buys + sells

    held = set(close_pos) | set(open_pos) | set(trades)
    # ---- 价格序列（缺价票剔除并点名）----
    px_by_code: dict[str, tuple] = {}
    missing, empty_price = [], []
    for code in sorted(held):
        try:
            seq = deps["minute_prices"](code) or []
        except Exception as exc:                      # noqa: BLE001
            seq = []
            out["notes"].append("取 %s 分时价失败：%s" % (code, str(exc)[:60]))
        pts = []
        for hhmm, price in seq:
            try:
                p = float(price)
            except (TypeError, ValueError):
                continue
            if p <= 0:
                continue
            pts.append((norm_hhmm(hhmm), p))
        pts.sort(key=lambda x: (_hhmm_min(x[0]), x[1]))
        if pts:
            # 预存分钟整数，避免逐点重演时反复解析
            px_by_code[code] = ([_hhmm_min(x[0]) for x in pts],
                                [x[1] for x in pts])
        else:
            empty_price.append(code)
    for code in sorted(held):
        # 盘中买入又全部卖出的票（开盘/收盘都是 0）全天有持仓，缺价同样要点名
        nonzero = (open_pos.get(code, 0) > 0 or close_pos.get(code, 0) > 0
                   or code in trades)
        if code in px_by_code:
            out["codes_used"].append(code)
        elif nonzero:
            missing.append(code)
    if missing:
        out["missing_codes"] = missing
        out["price_complete"] = False
        out["notes"].append(
            "缺价票剔除（不猜价）：%s" % "、".join(missing))

    # ---- 阶梯：持仓 / 现金 ----
    sh_steps: dict[str, tuple] = {}
    for code in out["codes_used"]:
        ev = trades.get(code) or []
        times, vals, cur = [], [], open_pos.get(code, 0)
        for hhmm, side, shares, _t in ev:
            cur += shares if side == "buy" else -shares
            times.append(hhmm)
            vals.append(cur)
        sh_steps[code] = (times, vals)
    cash_times, cash_vals = [], []
    cash_cur = open_cash
    ev_all: dict[str, list] = {}
    for code, lst in trades.items():
        k = fx if is_hk_code(code) else 1.0
        for hhmm, side, shares, t in lst:
            try:
                px = float(t.get("price") or 0)
            except (TypeError, ValueError):
                continue
            if px <= 0:
                continue
            sign = -1 if side == "buy" else 1
            ev_all.setdefault(hhmm, []).append(sign * px * shares * k)
    for hhmm in sorted(ev_all, key=_hhmm_min):
        cash_cur += sum(ev_all[hhmm])
        cash_times.append(hhmm)
        cash_vals.append(cash_cur)

    def cash_at(t: str) -> float:
        v = _step_at(cash_times, cash_vals, t)
        return open_cash if v is None else v

    def shares_at(code: str, t: str) -> int:
        st = sh_steps.get(code)
        if not st:
            return open_pos.get(code, 0)
        v = _step_at(st[0], st[1], t)
        return open_pos.get(code, 0) if v is None else v

    # ---- 时间轴：活跃票价格时刻并集 ----
    grid = sorted({tm for c in out["codes_used"] for tm in px_by_code[c][0]})
    if not grid:
        out["error"] = "没有任何分时/分钟价格（非交易日或数据源不可用）"
        return out
    if len(grid) > _MAX_POINTS:
        step = -(-len(grid) // _MAX_POINTS)
        grid = grid[::step]
        out["notes"].append("时间点过多，已降采样至 %d 点" % len(grid))

    def px_at(code: str, tmin: int) -> float:
        times, vals = px_by_code[code]
        i = bisect_right(times, tmin) - 1
        return vals[i] if i >= 0 else vals[0]         # 首点前回填开盘价

    # ---- 逐点重演 ----
    points = []
    for tmin in grid:
        hhmm = "%02d:%02d" % (tmin // 60, tmin % 60)
        mv = 0.0
        for code in out["codes_used"]:
            sh = shares_at(code, hhmm)
            if sh:
                mv += sh * px_at(code, tmin) * (fx if is_hk_code(code) else 1.0)
        cash = cash_at(hhmm)
        total = mv + cash
        points.append({"t": hhmm, "total_cny": round(total, 2),
                       "mv_cny": round(mv, 2), "cash_cny": round(cash, 2)})
    if not points:
        out["error"] = "无有效数据点"
        return out

    totals = [p["total_cny"] for p in points]
    pk_i = max(range(len(points)), key=lambda i: totals[i])
    lo_i = min(range(len(points)), key=lambda i: totals[i])
    last = points[-1]
    out.update({
        "ready": True,
        "open_total_cny": points[0]["total_cny"],
        "close_total_cny": last["total_cny"],
        "prev_close_total_cny": prev_total,
        "change_vs_prev_close_cny": (round(last["total_cny"] - prev_total, 2)
                                     if prev_total is not None else None),
        "change_vs_open_cny": round(last["total_cny"] - points[0]["total_cny"], 2),
        "peak": {"t": points[pk_i]["t"], "total_cny": totals[pk_i]},
        "lowest": {"t": points[lo_i]["t"], "total_cny": totals[lo_i]},
        "points": points,
    })
    now_hhmm = None
    try:
        now_hhmm = deps.get("now_hhmm") and deps["now_hhmm"]()
    except Exception:                                 # noqa: BLE001
        now_hhmm = None
    if now_hhmm:
        try:
            out["stale_min"] = max(0, _hhmm_min(norm_hhmm(now_hhmm))
                                   - _hhmm_min(last["t"]))
        except Exception:                             # noqa: BLE001
            out["stale_min"] = None
    if cash_times:
        out["notes"].append("现金按成交记录价分段（未计佣金/费用）")
    return out
