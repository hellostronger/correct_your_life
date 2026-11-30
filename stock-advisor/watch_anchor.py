"""自选股「锚定对标」（🧭）：每股自选可绑定一个锚定目标（如 Anthropic），
对比 ARR / 盈利 / P/ARR / P/E，算出「以锚定目标估值为标准，当前应涨/跌多少」。

与模拟盘「🎯 锚定」（paper_anchor.py，锚定持仓轨道）完全无关——那边管的是
模拟盘要不要死磕单票，这边管的是估值对标计算。

口径（勿改）
------------
- 金额单位一律「亿原币」（82.3 亿美元 = 823.3 亿；腾讯 f45 的 market_cap
  A股/港股已是亿原币，美股实测单位见 app._us_quote 注释）。
- 对比前全部折成亿 CNY：HKD/USD 各走实时汇率；**汇率取不到 → 相关 *_cny
  全部 None，绝不拿旧汇率或 1.0 冒充**。
- 乘数 P/ARR = 市值/ARR、P/E = 市值/盈利；**盈利 ≤ 0 → P/E = None**
  （亏损期 P/E 不适用，UI 诚实标注，不算负数假值）。
- 应涨/跌：`chg = 目标乘数 / 自票乘数 − 1`；合理价
  `implied_price = 现价 × (1+chg)`（= 现价 × 合理市值/当前市值，汇率在比值里约掉）。
- **P/GP（2026-11-24 加）**：ARR 是收入不是利润，不同公司毛利率天差地别
  （Anthropic 85.5% vs 智谱 26.4% vs MINIMAX 17.9%），直接比 P/ARR 会系统性
  高估低毛利公司。P/GP = 市值/(ARR×毛利率)，把「每块钱 ARR 的含金量」拉齐。
  目标毛利率有**三种口径**并存展示（GAAP 窄口径 / 含渠道费 / 含全部算力），
  不替用户选，避免单一口径造成假精确；个股毛利率取自身财报 GAAP。
  数学等价于 `P/GP 合理价 = P/ARR 合理价 × (个股毛利率 / 目标毛利率)`。
  毛利率是百分数（0–100），**未录入 → 该口径 P/GP 为 None，不编造**。
- **四个修正视角（2026-11-24 加，全部并列新增，不改老口径）**：静态快照乘数
  漏掉时点/增长/现金/会计口径四类因素，单看 P/ARR 或 P/GP 都会得出荒谬结论
  （如 MINIMAX 104 港元却算「合理价 100」）。新增并列展示，缺数据一律 None：
  1. 前瞻 ARR：`arr_latest`（最新/前瞻值+时点）优先于 `arr`，解决「今天市值配
     三个月前 ARR」错配；老 `arr` 保留作对照，`views.arr_used` 明示用的哪个。
  2. EV/ARR：`净现金 = 现金及等价物 − 有息负债`（可转债不计净现金，对应有负债），
     `EV = 市值 − 净现金`；合理市值 = 目标 EV/ARR × 本票 ARR + 本票净现金，
     合理价 = 现价 × 合理市值/当前市值。`净现金可为负（净债务）`。
  3. 增速调整：`P/ARR ÷ (1+增速%)` 作 PEG 式调整乘数，高增长方应享溢价；
     增速百分数（可为负），任一方未录入 → None。
  4. 口径风险提示：前端固定列出「静态不含增长预期 / 毛利率会计口径不对称 /
     跨市场乘数不可直接套」，避免把折算值当成目标价。
- ARR/盈利是**手工录入**的财务输入（AI 公司无公开接口），预填值来自公开报道，
  每条带 as_of + note 标注来源日期；缺数据 → None 不编造。

设计边界
--------
- 不建表（AGENTS.md §0），侧车 `data/watch_anchor.json`，模块级锁 + tmp 原子写。
- 不 import app，纯标准库；行情/汇率/美股快照全走 deps 注入。
- 目标删除时**级联解绑**引用它的 binding（响应里列出被解绑的代码）。
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
from datetime import datetime
from pathlib import Path

STORE_VERSION = 1
DEFAULT_STORE = Path(__file__).resolve().parent / "data" / "watch_anchor.json"
_LOCK = threading.Lock()

CCYS = ("CNY", "USD", "HKD")
PRIMARY_METRICS = ("p_arr", "p_pe")
# 可作为结论行主口径的选择（2026-11-24）：增速调整升级为可选主口径，
# 但它依赖「前瞻 ARR + 双方增速」都齐备，缺数据时自动回落到基础口径。
PRIMARY_CHOICES = PRIMARY_METRICS + ("p_arr_gadj",)
_METRIC_LABELS = {"p_arr": "P/ARR", "p_pe": "P/E",
                  "p_arr_eff": "P/ARR·前瞻", "ev_arr": "EV/ARR",
                  "p_arr_gadj": "P/ARR·增速调整"}
# 目标毛利率三口径：键名 / 展示名 / 说明（不替用户选，三种都算）
GM_VIEWS = (
    ("gm_gaap", "毛利率·GAAP", "只扣收入成本；与港股财报毛利率口径对称，但对美股偏乐观"),
    ("gm_channel", "毛利率·含渠道", "GAAP 再扣云渠道分成；贴近真实获客成本"),
    ("gm_all", "毛利率·全算力", "训练+推理算力全算服务成本；最严、含大量固定成本"),
)
GM_LABELS = {k: label for k, label, _ in GM_VIEWS}
_METRIC_LABELS.update({k: "P/GP·" + label.split("·")[-1] for k, label, _ in GM_VIEWS})
_TID_RE = re.compile(r"[a-z0-9_-]{1,32}")
_TICKER_RE = re.compile(r"[A-Z][A-Z.\-]{0,5}")
SCEN_MAX = 12                     # 单票情景组数上限（防误贴一大段把侧车撑爆）
_SCEN_SEP = "|"                   # 情景文本分隔符：名称|ARR亿|币种|备注


def _f(v):
    """宽松转 float：非有限数一律 None（读取侧不炸，写入侧另行严格校验）。"""
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _r(v, n=2):
    f = _f(v)
    return None if f is None else round(f, n)


def _s(v, n):
    return str(v or "").strip()[:n]


def empty() -> dict:
    return {"version": STORE_VERSION, "targets": [], "bindings": [],
            "updated_at": None}


# ---------------- 预填种子（据公开报道，全部可编辑可清空） ----------------

def _prefill_store() -> dict:
    now = datetime.now().isoformat(timespec="seconds")
    return {"version": STORE_VERSION,
            "updated_at": now,
            "targets": [{
                "id": "anthropic", "name": "Anthropic", "ticker": "ANT",
                "currency": "USD", "mcap_manual": None,
                "arr": 823.3, "arr_ccy": "USD",
                "profit": -807.0, "profit_ccy": "USD",
                "gm_gaap": 85.5, "gm_channel": 65.0, "gm_all": 45.0,
                "as_of": "2026-10",
                "note": "预填据公开报道(2026-11)：ARR≈823亿美元为2026-10-30报道值；"
                        "盈利为2026H1 S-1净亏损(含约720亿美元非现金支出)。可修改。",
                "updated_at": now}],
            "bindings": [
                {"code": "02513", "target_id": "anthropic",
                 "arr": 16.0, "arr_ccy": "USD",
                 "profit": -20.72, "profit_ccy": "CNY", "gm": 26.4,
                 "primary": "p_arr", "as_of": "2026-08",
                 "note": "ARR=2026-08业绩会披露(突破16亿美元)；"
                         "亏损=2026H1期内亏损20.72亿元(同比收窄12.1%)。",
                 "updated_at": now},
                {"code": "00100", "target_id": "anthropic",
                 "arr": 8.0, "arr_ccy": "USD",
                 "profit": -2.93, "profit_ccy": "USD", "gm": 17.9,
                 "primary": "p_arr", "as_of": "2026-08",
                 "note": "ARR=2026-08业绩会披露(突破8亿美元，B端占80%+)；"
                         "亏损=2026H1经调整净亏损2.93亿美元。",
                 "updated_at": now}]}


# ---------------- 存储：DB 后端（生产） / 文件后端（离线、备份） ----------------
# 2026-11-30 用户要求「锚定配置落 101 数据库」。每个实体一行 + payload JSONB
# （与 trade_snapshot 同款思路）：DB 可按 id/code 增删查，规整逻辑完全复用
# _loose_*（读侧宽容，老数据不炸）。DDL 由 app.init_db 拼接执行（幂等）。
# 读走 load_store（自动分流），写只在末尾分支 _write / _db_upsert_*。

DDL = """
-- 锚定对标配置落库（2026-11-30）：目标 + 绑定各一行/实体
CREATE TABLE IF NOT EXISTS sa_watch_anchor_targets (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  ticker TEXT NOT NULL DEFAULT '',
  payload JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sa_watch_anchor_bindings (
  code TEXT PRIMARY KEY,
  target_id TEXT NOT NULL DEFAULT '',
  payload JSONB NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sa_watch_anchor_bindings_target_idx
  ON sa_watch_anchor_bindings (target_id);
"""

_DB_FACTORY = None      # 由 app 启动时注入；None = 纯文件后端（离线测试）


def configure_db(conn_factory) -> None:
    """注入生产 DB 连接工厂（无参、返回 psycopg2 连接）。不注入即保持文件后端。"""
    global _DB_FACTORY
    _DB_FACTORY = conn_factory


def db_enabled(path=None) -> bool:
    """显式传 path 一律走文件；未传 path 且已注入工厂才走 DB。"""
    return path is None and _DB_FACTORY is not None


def _payload(v):
    return dict(v) if isinstance(v, dict) else json.loads(v)


def _db_load() -> dict:
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute("SELECT payload FROM sa_watch_anchor_targets")
        targets = [_loose_target(_payload(r[0])) for r in cur.fetchall()]
        cur.execute("SELECT payload FROM sa_watch_anchor_bindings")
        bindings = [_loose_binding(_payload(r[0])) for r in cur.fetchall()]
    out = empty()
    out["targets"] = targets
    out["bindings"] = bindings
    return out


def _db_upsert_target(item: dict) -> None:
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_watch_anchor_targets (id, name, ticker, payload) "
            " VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET "
            " name=EXCLUDED.name, ticker=EXCLUDED.ticker,"
            " payload=EXCLUDED.payload, updated_at=now()",
            (item["id"], item.get("name") or "", item.get("ticker") or "",
             json.dumps(item, ensure_ascii=False)))


def _db_upsert_binding(item: dict) -> None:
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO sa_watch_anchor_bindings (code, target_id, payload) "
            " VALUES (%s, %s, %s) ON CONFLICT (code) DO UPDATE SET "
            " target_id=EXCLUDED.target_id, payload=EXCLUDED.payload, updated_at=now()",
            (item["code"], item.get("target_id") or "",
             json.dumps(item, ensure_ascii=False)))


def migrate_file_to_db(path=None) -> tuple[int, int]:
    """把侧车配置导入 DB（**只在两表都为空时**，防删除后复活）。返回 (新增, 已存在)。"""
    if _DB_FACTORY is None:
        return (0, 0)
    with _DB_FACTORY() as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM sa_watch_anchor_targets")
        nt = int(cur.fetchone()[0])
        cur.execute("SELECT count(*) FROM sa_watch_anchor_bindings")
        nb = int(cur.fetchone()[0])
    if nt or nb:
        return (0, nt + nb)
    src = load_store(Path(path) if path else DEFAULT_STORE)
    if src.get("error"):
        return (0, 0)
    added = 0
    for item in src.get("targets") or []:
        if item.get("id"):
            _db_upsert_target(item)
            added += 1
    for item in src.get("bindings") or []:
        if item.get("code"):
            _db_upsert_binding(item)
            added += 1
    return (added, 0)


def ensure_defaults(path=None) -> bool:
    """首次使用时写入预填种子（文件已存在则不动，幂等）。返回是否新建。"""
    if db_enabled(path):
        with _DB_FACTORY() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM sa_watch_anchor_targets")
            nt = int(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM sa_watch_anchor_bindings")
            nb = int(cur.fetchone()[0])
        if nt or nb:
            return False
        seed = _prefill_store()
        for item in seed["targets"]:
            _db_upsert_target(item)
        for item in seed["bindings"]:
            _db_upsert_binding(item)
        return True
    p = Path(path) if path else DEFAULT_STORE
    if p.exists():
        return False
    with _LOCK:
        if not p.exists():
            _write(_prefill_store(), path)
            return True
    return False


# ---------------- 侧车读写 ----------------

def load_store(path=None) -> dict:
    if db_enabled(path):
        return _db_load()          # DB 故障直接抛，绝不静默当空配置
    p = Path(path) if path else DEFAULT_STORE
    if not p.exists():
        return empty()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {**empty(), "error": "锚定对标数据格式不对"}
        out = empty()
        out["targets"] = [_loose_target(t) for t in (data.get("targets") or [])
                          if isinstance(t, dict)]
        out["bindings"] = [_loose_binding(b) for b in (data.get("bindings") or [])
                           if isinstance(b, dict)]
        out["updated_at"] = data.get("updated_at")
        return out
    except (OSError, ValueError) as exc:
        return {**empty(), "error": f"锚定对标数据读取失败: {exc}"}


def _write(data: dict, path=None) -> None:
    p = Path(path) if path else DEFAULT_STORE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _load_writable(path=None) -> dict:
    """写入前先读：文件损坏时拒绝写入（静默覆盖会销毁用户手填的财务数据）。"""
    if db_enabled(path):
        return load_store(path)     # DB 无「文件损坏」分支
    store = load_store(path)
    if store.get("error"):
        raise ValueError(store["error"] + "；未执行写入，请先修复该文件")
    return store


def _norm_ccy(v, field):
    c = _s(v, 4).upper()
    if c not in CCYS:
        raise ValueError(f"{field} 只支持 {'/'.join(CCYS)}")
    return c


def _loose_target(t: dict) -> dict:
    """读取侧宽松规整：脏值兜 None，不炸 UI。"""
    return {"id": _s(t.get("id"), 32), "name": _s(t.get("name"), 40),
            "ticker": _s(t.get("ticker"), 8).upper(),
            "currency": t.get("currency") if t.get("currency") in CCYS else "USD",
            "mcap_manual": _f(t.get("mcap_manual")),
            "arr": _f(t.get("arr")), "arr_ccy": _norm_ccy_read(t.get("arr_ccy"), "USD"),
            "arr_latest": _f(t.get("arr_latest")),
            "arr_latest_ccy": _norm_ccy_read(t.get("arr_latest_ccy"), "USD"),
            "arr_latest_asof": _s(t.get("arr_latest_asof"), 30),
            "net_cash": _f(t.get("net_cash")),
            "net_cash_ccy": _norm_ccy_read(t.get("net_cash_ccy"), "USD"),
            "growth": _f(t.get("growth")),
            "profit": _f(t.get("profit")),
            "profit_ccy": _norm_ccy_read(t.get("profit_ccy"), "USD"),
            "gm_views": _gm_views_from(t),
            "as_of": _s(t.get("as_of"), 30), "note": _s(t.get("note"), 200),
            "updated_at": t.get("updated_at")}


def _loose_binding(b: dict) -> dict:
    code = re.sub(r"\D", "", str(b.get("code") or ""))
    if len(code) in (4, 5):
        code = code.zfill(5)
    return {"code": code if re.fullmatch(r"\d{5,6}", code) else _s(b.get("code"), 8),
            "target_id": _s(b.get("target_id"), 32),
            "arr": _f(b.get("arr")),
            "arr_ccy": _norm_ccy_read(b.get("arr_ccy"), "CNY"),
            "arr_latest": _f(b.get("arr_latest")),
            "arr_latest_ccy": _norm_ccy_read(b.get("arr_latest_ccy"), "USD"),
            "arr_latest_asof": _s(b.get("arr_latest_asof"), 30),
            "net_cash": _f(b.get("net_cash")),
            "net_cash_ccy": _norm_ccy_read(b.get("net_cash_ccy"), "USD"),
            "growth": _f(b.get("growth")),
            "profit": _f(b.get("profit")),
            "profit_ccy": _norm_ccy_read(b.get("profit_ccy"), "CNY"),
            "gm": _norm_gm_read(b.get("gm")),
            "primary": b.get("primary") if b.get("primary") in PRIMARY_CHOICES else "p_arr",
            "as_of": _s(b.get("as_of"), 30), "note": _s(b.get("note"), 200),
            "scenarios": _loose_scenarios(b.get("scenarios")),
            "updated_at": b.get("updated_at")}


def _norm_ccy_read(v, default):
    c = _s(v, 4).upper()
    return c if c in CCYS else default


def _norm_gm(v, field="毛利率"):
    """毛利率百分数：0–100（0 表示毛利为零，允许录入但折算无意义→None）。
    空→None（未录入绝不默认 0）；<0 或 >100 → 拒绝。"""
    if v is None or v == "":
        return None
    f = _f(v)
    if f is None or f < 0 or f > 100:
        raise ValueError(f"{field}需为 0–100 的百分数（当前 {v!r}）")
    return round(f, 4)


def _norm_gm_read(v):
    f = _f(v)
    return round(f, 4) if (f is not None and 0 <= f <= 100) else None


def _gm_views_from(d: dict) -> dict:
    """兼容两种形态：load_store 规整后的 {'gm_views': {...}} 与原始平铺字段。"""
    views = (d or {}).get("gm_views")
    if isinstance(views, dict):
        return {k: _norm_gm_read(views.get(k)) for k, _, _ in GM_VIEWS}
    return {k: _norm_gm_read(d.get(k)) for k, _, _ in GM_VIEWS}


# ---------------- 多组 ARR 情景假设 ----------------

def _scenario_item(name, arr, arr_ccy="USD", note="", gm=None) -> dict:
    """规整一组情景（写入前用）。ARR 可为 None（该组只作占位，算不出会进 reason）。
    gm: 该情景毛利率百分数，省略→继承个股毛利率。"""
    return {"id": _s(name, 24) or "情景", "name": _s(name, 24) or "情景",
            "arr": _r(_f(arr), 4), "arr_ccy": _norm_ccy_read(arr_ccy, "USD"),
            "gm": _norm_gm_read(gm), "note": _s(note, 120)}


def parse_scenarios(raw) -> list[dict]:
    """把前端「每行一组：名称|ARR亿|币种|备注[|毛利率%]」解析成情景列表。

    空行忽略；币种缺省 USD；毛利率第 5 段可省（省略→继承个股毛利率）；
    最多 SCEN_MAX 组。严格校验写入侧调用：
    ARR 必须能转成非负数（留空都不行，情景组必须有 ARR 才有意义）。
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        items = str(raw).splitlines()
    out = []
    for idx, line in enumerate(items):
        if isinstance(line, dict):
            parts = [line.get("name") or f"情景{idx+1}", line.get("arr"),
                     line.get("arr_ccy") or "USD", line.get("note") or "",
                     line.get("gm")]
        else:
            parts = [x.strip() for x in str(line).split(_SCEN_SEP)]
        while len(parts) < 5:
            parts.append("")
        name, arr_s, ccy, note, gm_s = parts[:5]
        if not str(name).strip() and not str(arr_s).strip():
            continue                       # 空行
        a = _f(arr_s)
        if a is None or a < 0:
            raise ValueError(f"第 {idx+1} 组情景 ARR 需为非负数（当前 {arr_s!r}）")
        ccy = _s(ccy, 4).upper() or "USD"
        if ccy not in CCYS:
            raise ValueError(f"第 {idx+1} 组情景币种 {ccy} 不支持（{('/'.join(CCYS))}）")
        gm = _norm_gm(gm_s, f"第 {idx+1} 组情景毛利率")
        out.append(_scenario_item(name or f"情景{idx+1}", a, ccy, note, gm))
        if len(out) >= SCEN_MAX:
            break
    return out


def _loose_scenarios(raw) -> list[dict]:
    """读取侧宽松规整：坏值不炸 UI，跳过不合法组。"""
    if not isinstance(raw, list):
        return []
    out = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        a = _f(s.get("arr"))
        if a is None or a < 0:
            continue
        out.append(_scenario_item(s.get("name"), a, s.get("arr_ccy") or "USD",
                                  s.get("note"), s.get("gm")))
        if len(out) >= SCEN_MAX:
            break
    return out


# ---------------- 写入（严格校验） ----------------

def save_target(tid="", name="", ticker="", currency="USD", mcap_manual=None,
                arr=None, arr_ccy="USD", profit=None, profit_ccy="USD",
                gm_gaap=None, gm_channel=None, gm_all=None,
                arr_latest=None, arr_latest_ccy="USD", arr_latest_asof="",
                net_cash=None, net_cash_ccy="USD", growth=None,
                as_of="", note="", path=None) -> dict:
    """新增/更新锚定目标（按 id upsert；id 缺省时自动生成）。"""
    name = _s(name, 40)
    if not name:
        raise ValueError("目标名称不能为空")
    tid = _s(tid, 32).lower()
    if not tid:
        tid = "t" + datetime.now().strftime("%Y%m%d%H%M%S")
    if not _TID_RE.fullmatch(tid):
        raise ValueError("目标 id 只允许小写字母/数字/_/-（1-32 位）")
    ticker = _s(ticker, 8).upper()
    if ticker and not _TICKER_RE.fullmatch(ticker):
        raise ValueError("美股代码格式不对（字母开头 1-6 位，如 ANT）")
    ccy = _norm_ccy(currency, "市值币种")
    a_ccy = _norm_ccy(arr_ccy, "ARR 币种")
    p_ccy = _norm_ccy(profit_ccy, "盈利币种")
    mc = _f(mcap_manual)
    if mc is not None and mc < 0:
        raise ValueError("市值不能为负")
    a = _f(arr)
    if a is not None and a < 0:
        raise ValueError("ARR 不能为负")
    al = _f(arr_latest)
    if al is not None and al < 0:
        raise ValueError("前瞻 ARR 不能为负")
    al_ccy = _norm_ccy(arr_latest_ccy, "前瞻 ARR 币种")
    nc = _f(net_cash)          # 可为负（净债务）
    nc_ccy = _norm_ccy(net_cash_ccy, "净现金币种")
    gr = _f(growth)            # 可为负（增速下滑）
    if gr is not None and gr <= -100:
        raise ValueError("增速需 > -100%（否则 1+增速 非正，调整乘数无意义）")
    pf = _f(profit)          # 可为负（亏损）
    gm_in = {"gm_gaap": gm_gaap, "gm_channel": gm_channel, "gm_all": gm_all}
    gms = {k: _norm_gm(v, GM_LABELS[k]) for k, v in gm_in.items()}
    item = {"id": tid, "name": name, "ticker": ticker, "currency": ccy,
            "mcap_manual": _r(mc, 4), "arr": _r(a, 4), "arr_ccy": a_ccy,
            "arr_latest": _r(al, 4), "arr_latest_ccy": al_ccy,
            "arr_latest_asof": _s(arr_latest_asof, 30),
            "net_cash": _r(nc, 4), "net_cash_ccy": nc_ccy,
            "growth": _r(gr, 4),
            "profit": _r(pf, 4), "profit_ccy": p_ccy,
            **gms,
            "as_of": _s(as_of, 30), "note": _s(note, 200),
            "updated_at": datetime.now().isoformat(timespec="seconds")}
    with _LOCK:
        store = _load_writable(path)
        rows = [t for t in store["targets"] if t.get("id") != tid]
        rows.append(item)
        store["targets"] = rows
        store["updated_at"] = item["updated_at"]
        if db_enabled(path):
            _db_upsert_target(item)
        else:
            _write(store, path)
    return item


def delete_target(tid: str, path=None) -> dict:
    """删除目标并级联解绑引用它的 binding（返回被解绑的代码列表）。"""
    tid = _s(tid, 32).lower()
    with _LOCK:
        store = _load_writable(path)
        before = len(store["targets"])
        store["targets"] = [t for t in store["targets"] if t.get("id") != tid]
        if len(store["targets"]) == before:
            raise ValueError(f"锚定目标 {tid} 不存在")
        unbound = [b["code"] for b in store["bindings"] if b.get("target_id") == tid]
        store["bindings"] = [b for b in store["bindings"] if b.get("target_id") != tid]
        store["updated_at"] = datetime.now().isoformat(timespec="seconds")
        if db_enabled(path):
            with _DB_FACTORY() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM sa_watch_anchor_bindings WHERE target_id = %s",
                            (tid,))
                cur.execute("DELETE FROM sa_watch_anchor_targets WHERE id = %s", (tid,))
        else:
            _write(store, path)
    return {"ok": True, "removed": tid, "unbound": unbound}


def save_binding(code, target_id, arr=None, arr_ccy="CNY", profit=None,
                 profit_ccy="CNY", gm=None, primary="p_arr", as_of="", note="",
                 scenarios=None, arr_latest=None, arr_latest_ccy="USD",
                 arr_latest_asof="", net_cash=None, net_cash_ccy="USD",
                 growth=None, path=None) -> dict:
    """新增/更新自选股的锚定绑定（按 code upsert）。

    scenarios: 多组 ARR 情景（列表或「名称|ARR亿|币种|备注」多行文本）。
    省略/None 表示**保留原情景**（只改 ARR 等主字段时不误删已录的情景）；
    传空列表/空串表示**清空**全部情景。
    """
    c = re.sub(r"\D", "", str(code or ""))
    if len(c) in (4, 5):
        c = c.zfill(5)
    if not re.fullmatch(r"\d{5,6}", c):
        raise ValueError("代码格式应为 A股 6 位 / 港股 4-5 位")
    tid = _s(target_id, 32).lower()
    if primary not in PRIMARY_CHOICES:
        raise ValueError(f"主指标只支持 {'/'.join(PRIMARY_CHOICES)}")
    a = _f(arr)
    if a is not None and a < 0:
        raise ValueError("ARR 不能为负")
    al = _f(arr_latest)
    if al is not None and al < 0:
        raise ValueError("前瞻 ARR 不能为负")
    al_ccy = _norm_ccy(arr_latest_ccy, "前瞻 ARR 币种")
    nc = _f(net_cash)
    nc_ccy = _norm_ccy(net_cash_ccy, "净现金币种")
    gr = _f(growth)
    if gr is not None and gr <= -100:
        raise ValueError("增速需 > -100%（否则 1+增速 非正，调整乘数无意义）")
    pf = _f(profit)
    gm_v = _norm_gm(gm, "本票毛利率")
    scen_items = None if scenarios is None else parse_scenarios(scenarios)
    with _LOCK:
        store = _load_writable(path)
        if tid and not any(t.get("id") == tid for t in store["targets"]):
            raise ValueError(f"锚定目标 {tid} 不存在，先在「锚定目标」里创建")
        if scen_items is None:
            old = next((b for b in store["bindings"] if b.get("code") == c), {})
            scen_items = _loose_scenarios(old.get("scenarios"))
        item = {"code": c, "target_id": tid,
                "arr": _r(a, 4), "arr_ccy": _norm_ccy(arr_ccy, "ARR 币种") if a is not None else None,
                "arr_latest": _r(al, 4), "arr_latest_ccy": al_ccy,
                "arr_latest_asof": _s(arr_latest_asof, 30),
                "net_cash": _r(nc, 4), "net_cash_ccy": nc_ccy,
                "growth": _r(gr, 4),
                "profit": _r(pf, 4),
                "profit_ccy": _norm_ccy(profit_ccy, "盈利币种") if pf is not None else None,
                "gm": gm_v,
                "primary": primary, "as_of": _s(as_of, 30), "note": _s(note, 200),
                "scenarios": scen_items,
                "updated_at": datetime.now().isoformat(timespec="seconds")}
        rows = [b for b in store["bindings"] if b.get("code") != c]
        rows.append(item)
        store["bindings"] = rows
        store["updated_at"] = item["updated_at"]
        if db_enabled(path):
            _db_upsert_binding(item)
        else:
            _write(store, path)
    return item


def delete_binding(code: str, path=None) -> dict:
    c = re.sub(r"\D", "", str(code or ""))
    if len(c) in (4, 5):
        c = c.zfill(5)
    with _LOCK:
        store = _load_writable(path)
        before = len(store["bindings"])
        store["bindings"] = [b for b in store["bindings"] if b.get("code") != c]
        if len(store["bindings"]) == before:
            raise ValueError(f"{c} 没有锚定绑定")
        store["updated_at"] = datetime.now().isoformat(timespec="seconds")
        if db_enabled(path):
            with _DB_FACTORY() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM sa_watch_anchor_bindings WHERE code = %s", (c,))
        else:
            _write(store, path)
    return {"ok": True, "removed": c}


def status(path=None) -> dict:
    p = Path(path) if path else DEFAULT_STORE
    if db_enabled(path):
        try:
            d = _db_load()
            return {"backend": "postgres", "file": str(p), "exists": p.exists(),
                    "targets": len(d.get("targets") or []),
                    "bindings": len(d.get("bindings") or []), "error": None}
        except Exception as exc:       # noqa: BLE001
            return {"backend": "postgres", "file": str(p), "exists": p.exists(),
                    "targets": 0, "bindings": 0,
                    "error": f"锚定配置库读取失败: {exc}"}
    d = load_store(path)
    return {"backend": "file", "file": str(p), "exists": p.exists(),
            "targets": len(d.get("targets") or []),
            "bindings": len(d.get("bindings") or []),
            "error": d.get("error")}


# ---------------- 估值计算（纯函数，deps 注入） ----------------

def to_cny_yi(amount_yi, ccy, fx) -> float | None:
    """亿原币 → 亿 CNY。fx 形如 {"USD": 7.1, "HKD": 0.85}；CNY 恒 1.0。
    币种未知或对应汇率为 None → None（不编造）。"""
    a = _f(amount_yi)
    if a is None:
        return None
    c = _norm_ccy_read(ccy, "")
    if not c:
        return None
    if c == "CNY":
        return a
    rate = (fx or {}).get(c)
    rate = _f(rate)
    if not rate or rate <= 0:
        return None
    return a * rate


def multiples(mcap_cny_yi, arr_cny_yi, profit_cny_yi) -> dict:
    """乘数：P/ARR、P/E。分母缺失/≤0 → None（亏损 P/E 不适用，不编造）。"""
    def div(m, x):
        if m and m > 0 and x and x > 0:
            return round(m / x, 4)
        return None
    return {"p_arr": div(mcap_cny_yi, arr_cny_yi),
            "p_pe": div(mcap_cny_yi, profit_cny_yi)}


def gp_multiple(mcap_cny_yi, arr_cny_yi, gm_pct) -> float | None:
    """P/GP = 市值 / 毛利（毛利 = ARR × 毛利率）。任一缺失或 ≤0 → None。"""
    gm = _norm_gm_read(gm_pct)
    if gm is None or gm <= 0 or not arr_cny_yi or arr_cny_yi <= 0:
        return None
    gp = arr_cny_yi * gm / 100.0
    return round(mcap_cny_yi / gp, 4) if (mcap_cny_yi and mcap_cny_yi > 0 and gp > 0) else None


# ---------------- 四个修正视角的纯函数（并列，不改老口径） ----------------

def arr_effective(d: dict) -> dict:
    """有效 ARR：arr_latest（最新/前瞻，含自己的时点）优先，回落原 arr。
    返回 {'value': 亿原币 or None, 'ccy':, 'as_of':, 'basis': 'latest'|'original',
    'original': 原 arr 值, 'original_ccy':}。不修改入参。"""
    d = d or {}
    orig = _f(d.get("arr"))
    lat = _f(d.get("arr_latest"))
    if lat is not None:
        return {"value": lat, "ccy": _norm_ccy_read(d.get("arr_latest_ccy"), "USD"),
                "as_of": _s(d.get("arr_latest_asof"), 30), "basis": "latest",
                "original": orig, "original_ccy": _norm_ccy_read(d.get("arr_ccy"), "USD")}
    return {"value": orig, "ccy": _norm_ccy_read(d.get("arr_ccy"), "USD"),
            "as_of": _s(d.get("as_of"), 30), "basis": "original",
            "original": orig, "original_ccy": _norm_ccy_read(d.get("arr_ccy"), None)}


def ev_multiple(mcap_cny_yi, arr_cny_yi, net_cash_cny_yi) -> float | None:
    """EV/ARR = (市值 − 净现金) / ARR。净现金可为负（净债务 → EV 更大）。
    任一缺失、或折算后 EV ≤ 0、或 ARR ≤ 0 → None（不编造）。"""
    ev = None
    if mcap_cny_yi is not None and net_cash_cny_yi is not None:
        ev = mcap_cny_yi - net_cash_cny_yi
    if ev is None or ev <= 0 or not arr_cny_yi or arr_cny_yi <= 0:
        return None
    return round(ev / arr_cny_yi, 4)


def growth_adj_multiple(p_arr, growth_pct) -> float | None:
    """增速调整乘数 = P/ARR ÷ (1 + 增速%/100)。增速 > -100 校验在写入侧。
    缺 P/ARR 或增速 → None。"""
    g = _f(growth_pct)
    if p_arr is None or p_arr <= 0 or g is None or g <= -100:
        return None
    return round(p_arr / (1 + g / 100.0), 4)


CAVEATS = (
    "静态乘数不含增长预期：ARR/毛利率都是某一时点快照，跨增速公司直接比会失真。",
    "毛利率会计口径不对称：美股 GAAP 毛利率常把训练算力计入研发（分母偏小、毛利偏高），"
    "港股毛利率多已含推理算力成本，三者不可直接划等号。",
    "跨市场乘数不可直接套：美股龙头与港股新贵的流动性、投资者结构、稀缺性溢价不同。",
    "折算合理价只是「按目标估值乘数定价」的假设值，不是目标价，请结合情景与自身判断。",
)


def _metric_row(key, stock_m, target_m, price):
    """一条指标对比行：chg=目标乘数/自票乘数−1（>0 应涨 / <0 应跌）。"""
    if not stock_m or not target_m or stock_m <= 0 or target_m <= 0:
        return None
    ratio = target_m / stock_m
    chg = ratio - 1
    return {"metric": key, "label": _METRIC_LABELS[key],
            "stock": round(stock_m, 4), "target": round(target_m, 4),
            "chg": round(chg, 4), "chg_pct": round(chg * 100, 2),
            "implied_price": _r(price * ratio, 3) if price else None}


def build_comparison(deps: dict, store: dict) -> dict:
    """对所有绑定逐票算对标结果。

    deps: {"quotes": (codes) -> {code: quote},
           "us_quote": (ticker) -> {...market_cap 亿USD...},
           "fx": {"HKD": rate|None, "USD": rate|None}}
    """
    fx = deps.get("fx") or {}
    bindings = [b for b in (store or {}).get("bindings") or [] if b.get("code")]
    targets = {t.get("id"): t for t in (store or {}).get("targets") or []}
    codes = list(dict.fromkeys(b["code"] for b in bindings))
    quotes = {}
    if codes:
        quotes = deps.get("quotes")(codes) or {}
    # 目标市值：手填优先，否则按 ticker 拉（去重，少量目标）
    tcap: dict[str, dict] = {}
    for tid, t in targets.items():
        if t.get("mcap_manual") is not None:
            tcap[tid] = {"source": "manual",
                         "native": t["mcap_manual"], "ccy": t.get("currency") or "USD"}
        elif t.get("ticker"):
            try:
                q = deps.get("us_quote")(t["ticker"]) or {}
            except Exception:
                q = {}
            mc = _f(q.get("market_cap"))
            if mc:
                tcap[tid] = {"source": "auto", "native": mc,
                             "ccy": (q.get("currency") or "USD").upper()}
    out = {}
    for b in bindings:
        q = quotes.get(b["code"]) or {}
        res = _compute_one(b, targets, tcap, q, fx)
        res["scenarios"] = _compute_scenarios(b, targets, tcap, q, fx)
        out[b["code"]] = res
    return out


def _compute_scenarios(b: dict, targets: dict, tcap: dict, quote: dict, fx: dict) -> list[dict]:
    """多组 ARR 情景：每组只换本票 ARR，目标乘数/市值/现价/CNY 口径全复用现状。

    情景只给 ARR，所以结论一律走 P/ARR（忽略主指标是否选了 P/E）。
    每组结果字段与现状 p_arr 行同构，另带 name / arr 供前端列示。
    """
    rows = []
    for s in (b.get("scenarios") or []):
        sb = dict(b)
        sb["arr"] = s.get("arr")
        sb["arr_ccy"] = s.get("arr_ccy")
        # 情景明确替换 ARR → 必须清掉 arr_latest，否则前瞻值会盖过情景假设
        sb["arr_latest"] = None
        sb["arr_latest_ccy"] = None
        sb["arr_latest_asof"] = ""
        # 情景毛利率：本组显式给了就用，未给则继承个股（None 表示未录入，不编 0）
        sgm = s.get("gm")
        if sgm is not None:
            sb["gm"] = sgm
        sb["primary"] = "p_arr"
        sb["scenarios"] = []                 # 防递归
        r = _compute_one(sb, targets, tcap, quote, fx)
        prow = r["metrics"]["p_arr"]
        pgp = r.get("pgp") or {}
        vw = r.get("views") or {}
        rows.append({"name": s.get("name") or "情景", "note": s.get("note") or "",
                     "arr": _r(s.get("arr"), 4), "arr_ccy": s.get("arr_ccy"),
                     "arr_cny_yi": r["arr"]["stock_cny_yi"],
                     "stock_multiple": prow.get("stock"), "target_multiple": prow.get("target"),
                     "chg_pct": prow.get("chg_pct"), "implied_price": prow.get("implied_price"),
                     "gm": pgp.get("stock_gm"),
                     "pgp_rows": pgp.get("rows") or {},
                     "view_ev": vw.get("ev_arr"), "view_growth": vw.get("growth_adj"),
                     "missing": [m for m in r["missing"] if m != "未录入本票 ARR"]})
    return rows


def _compute_one(b: dict, targets: dict, tcap: dict, quote: dict, fx: dict) -> dict:
    code = b["code"]
    missing = []
    t = targets.get(b.get("target_id"))
    price = _f(quote.get("price"))
    q_ccy = (quote.get("currency") or "").upper()
    mcap_native = _f(quote.get("market_cap"))
    if not quote:
        missing.append("自票行情未返回")
        mcap_native = None
    elif quote.get("error"):
        missing.append(f"自票行情取不到（{quote.get('error')}）")
        mcap_native = None
    elif not mcap_native:
        missing.append("行情缺总市值字段")
    mcap_cny = to_cny_yi(mcap_native, q_ccy, fx)
    if mcap_native and mcap_cny is None:
        missing.append(f"自票市值折算失败（汇率缺 {q_ccy}）")
    arr_s = to_cny_yi(b.get("arr"), b.get("arr_ccy"), fx)
    if b.get("arr") is None:
        missing.append("未录入本票 ARR")
    elif arr_s is None:
        missing.append(f"本票 ARR 折算失败（汇率缺 {b.get('arr_ccy')}）")
    pf_s = to_cny_yi(b.get("profit"), b.get("profit_ccy"), fx)

    tinfo = {"id": (t or {}).get("id"), "name": (t or {}).get("name") or b.get("target_id"),
             "ticker": (t or {}).get("ticker") or "", "mcap_cny_yi": None,
             "mcap_source": None}
    if t is None:
        missing.append(f"绑定目标 {b.get('target_id')} 不存在")
    else:
        tc = tcap.get(t["id"])
        if tc:
            tinfo["mcap_source"] = tc["source"]
            tinfo["mcap_cny_yi"] = _r(to_cny_yi(tc["native"], tc["ccy"], fx), 4)
            if tinfo["mcap_cny_yi"] is None:
                missing.append(f"目标市值折算失败（汇率缺 {tc['ccy']}）")
        else:
            missing.append(f"目标 {t['name']} 无市值（ticker 行情取不到且未手填）")
    arr_t = to_cny_yi(t.get("arr"), t.get("arr_ccy"), fx) if t else None
    pf_t = to_cny_yi(t.get("profit"), t.get("profit_ccy"), fx) if t else None
    if t and t.get("arr") is None:
        missing.append("目标未录入 ARR")

    ms = multiples(mcap_cny, arr_s, pf_s)
    mt = multiples(tinfo["mcap_cny_yi"], arr_t, pf_t)
    metrics = {}
    for key in PRIMARY_METRICS:
        row = _metric_row(key, ms[key], mt[key], price)
        if row is None:
            reason = None
            if key == "p_arr":
                reason = "缺 ARR 或市值" if not (mcap_cny and arr_s and tinfo["mcap_cny_yi"] and arr_t) else ""
            else:
                # P/E：任一方亏损/缺数都不适用，写清是哪一方
                if pf_s is not None and pf_s <= 0:
                    reason = "本票亏损，P/E 不适用"
                elif pf_t is not None and pf_t <= 0:
                    reason = "目标亏损，P/E 不适用"
                else:
                    reason = "缺盈利或市值数据"
            row = {"metric": key, "label": _METRIC_LABELS[key], "stock": ms[key],
                   "target": mt[key], "chg": None, "chg_pct": None,
                   "implied_price": None, "reason": reason}
        else:
            row["reason"] = ""
        metrics[key] = row
    arr_ratio = (round(arr_t / arr_s, 3)
                 if (arr_s and arr_s > 0 and arr_t and arr_t > 0) else None)

    # P/GP：个股毛利率 × 目标三种口径毛利率，各算一行（与 P/ARR 并列的第三类指标）
    gm_s = _norm_gm_read(b.get("gm"))
    t_gms = _gm_views_from(t or {})
    pgp = {"stock_gm": gm_s,
           "target_gms": t_gms,
           "rows": {}}
    for key, _, desc in GM_VIEWS:
        gm_t = t_gms.get(key)
        ms_gp = gp_multiple(mcap_cny, arr_s, gm_s)
        mt_gp = gp_multiple(tinfo["mcap_cny_yi"], arr_t, gm_t)
        row = _metric_row(key, ms_gp, mt_gp, price)
        if row is None:
            reason = ("未录入本票毛利率" if gm_s is None else
                      "目标未录入该口径毛利率" if gm_t is None else
                      "缺 ARR 或市值或毛利率为 0")
            row = {"metric": key, "label": _METRIC_LABELS[key],
                   "stock": ms_gp, "target": mt_gp,
                   "chg": None, "chg_pct": None, "implied_price": None,
                   "reason": reason}
        else:
            row["reason"] = ""
        row["gm_target"] = gm_t
        row["desc"] = desc
        pgp["rows"][key] = row

    # ---- 四个修正视角（并列新增；缺数据 None，不编造，不改上面的老口径） ----
    es, et = arr_effective(b), arr_effective(t or {})
    arr_s_eff = to_cny_yi(es["value"], es["ccy"], fx)
    arr_t_eff = to_cny_yi(et["value"], et["ccy"], fx)
    # (1) 前瞻 ARR 下的 P/ARR（主口径之一，明示 basis/时点）
    p_arr_eff_s = None
    p_arr_eff_t = None
    if arr_s_eff and arr_s_eff > 0:
        p_arr_eff_s = round(mcap_cny / arr_s_eff, 4) if (mcap_cny and mcap_cny > 0) else None
    if arr_t_eff and arr_t_eff > 0:
        p_arr_eff_t = round(tinfo["mcap_cny_yi"] / arr_t_eff, 4) if (tinfo["mcap_cny_yi"] and tinfo["mcap_cny_yi"] > 0) else None
    v_arr = _metric_row("p_arr_eff", p_arr_eff_s, p_arr_eff_t, price)
    if v_arr is None:
        v_arr = {"metric": "p_arr_eff", "label": "P/ARR·前瞻", "stock": p_arr_eff_s,
                 "target": p_arr_eff_t, "chg": None, "chg_pct": None,
                 "implied_price": None, "reason": "缺前瞻 ARR/市值（可编辑补录）"}
    else:
        v_arr["reason"] = ""
    # (2) EV/ARR：净现金各自折 CNY；合理市值 = 目标EV/ARR×本票ARR + 本票净现金
    nc_s = to_cny_yi(b.get("net_cash"), b.get("net_cash_ccy"), fx)
    nc_t = to_cny_yi((t or {}).get("net_cash"), (t or {}).get("net_cash_ccy"), fx)
    ev_s = ev_multiple(mcap_cny, arr_s_eff, nc_s)
    ev_t = ev_multiple(tinfo["mcap_cny_yi"], arr_t_eff, nc_t)
    v_ev = _metric_row("ev_arr", ev_s, ev_t, None)
    v_ev_reason = ""
    if not b.get("net_cash") and b.get("net_cash") != 0:
        v_ev_reason = "本票未录净现金"
    elif not (t or {}).get("net_cash") and (t or {}).get("net_cash") != 0:
        v_ev_reason = "目标未录净现金"
    elif ev_s is None or ev_t is None:
        v_ev_reason = "缺 ARR/市值（或净现金折算失败）"
    fair_mcap_s = None
    fair_price_ev = None
    if (ev_t and ev_t > 0 and arr_s_eff and arr_s_eff > 0 and nc_s is not None
            and mcap_cny and mcap_cny > 0 and price):
        fair_mcap_s = ev_t * arr_s_eff + nc_s
        fair_price_ev = _r(price * fair_mcap_s / mcap_cny, 3)
    if v_ev is None:
        v_ev = {"metric": "ev_arr", "label": "EV/ARR", "stock": ev_s, "target": ev_t,
                "chg": None, "chg_pct": None, "implied_price": None, "reason": v_ev_reason or "不适用"}
    else:
        v_ev["reason"] = v_ev_reason
        v_ev["implied_price"] = fair_price_ev   # _metric_row 的现价比例不适用 EV，改为严格推导
        if fair_price_ev is not None and mcap_cny and fair_mcap_s is not None:
            v_ev["chg"] = round(fair_mcap_s / mcap_cny - 1, 4)
            v_ev["chg_pct"] = round((fair_mcap_s / mcap_cny - 1) * 100, 2)
    v_ev["stock_ev_cny_yi"] = _r(mcap_cny - nc_s, 4) if (mcap_cny is not None and nc_s is not None) else None
    v_ev["target_ev_cny_yi"] = _r(tinfo["mcap_cny_yi"] - nc_t, 4) if (tinfo["mcap_cny_yi"] is not None and nc_t is not None) else None
    v_ev["stock_net_cash_cny_yi"] = _r(nc_s, 4)
    v_ev["target_net_cash_cny_yi"] = _r(nc_t, 4)
    v_ev["fair_mcap_cny_yi"] = _r(fair_mcap_s, 4)
    # (3) 增速调整乘数：P/ARR ÷ (1+增速)；两家都录了增速才可比
    g_s = _f(b.get("growth"))
    g_t = _f((t or {}).get("growth"))
    ga_s = growth_adj_multiple(p_arr_eff_s, g_s)
    ga_t = growth_adj_multiple(p_arr_eff_t, g_t)
    v_growth = _metric_row("p_arr_gadj", ga_s, ga_t, price)
    v_growth_reason = ""
    if g_s is None:
        v_growth_reason = "本票未录增速"
    elif g_t is None:
        v_growth_reason = "目标未录增速"
    elif ga_s is None or ga_t is None:
        v_growth_reason = "缺前瞻 P/ARR 或增速 ≤ -100%"
    if v_growth is None:
        v_growth = {"metric": "p_arr_gadj", "label": "P/ARR·增速调整", "stock": ga_s,
                    "target": ga_t, "chg": None, "chg_pct": None, "implied_price": None,
                    "reason": v_growth_reason or "不适用"}
    else:
        v_growth["reason"] = ""
    v_growth["growth_stock"] = _r(g_s, 4)
    v_growth["growth_target"] = _r(g_t, 4)
    # 增速调整可作为结论行主口径（2026-11-24）：塞进 metrics 供前端 effRow 取用。
    # 若用户选它但缺增速/前瞻 ARR（chg_pct 为 None），自动回落到可用的基础口径，仍如实标注。
    metrics["p_arr_gadj"] = v_growth
    primary = b.get("primary") if b.get("primary") in PRIMARY_CHOICES else "p_arr"
    primary_row = metrics.get(primary)
    primary_fallback = None
    # 用 `is None` 而不是 falsy 判断：双方乘数恰好相等时 chg/chg_pct 都是 0，
    # 「持平 0%」是有效结论，不该被误判成不可用而回落到另一指标。
    if primary_row is None or primary_row.get("chg_pct") is None:
        for key in PRIMARY_METRICS:   # 只回落到两条基础口径，不回落到另一个修正视角
            if metrics[key].get("chg_pct") is not None:
                primary_fallback = key
                break
    views = {"arr_used": {"stock": es, "target": et,
                          "stock_cny_yi": _r(arr_s_eff, 4), "target_cny_yi": _r(arr_t_eff, 4)},
             "p_arr_eff": v_arr, "ev_arr": v_ev, "growth_adj": v_growth,
             "caveats": list(CAVEATS)}

    return {"code": code,
            "name": quote.get("name") or code,
            "price": _r(price, 3),
            "currency": q_ccy or None,
            "mcap_native_yi": _r(mcap_native, 4),
            "mcap_cny_yi": _r(mcap_cny, 4),
            "target": tinfo,
            "arr": {"stock": _r(b.get("arr"), 4), "stock_ccy": b.get("arr_ccy"),
                    "stock_cny_yi": _r(arr_s, 4),
                    "target": _r(t.get("arr"), 4) if t else None,
                    "target_ccy": t.get("arr_ccy") if t else None,
                    "target_cny_yi": _r(arr_t, 4), "ratio": arr_ratio},
            "profit": {"stock": _r(b.get("profit"), 4), "stock_ccy": b.get("profit_ccy"),
                       "stock_cny_yi": _r(pf_s, 4),
                       "target": _r(t.get("profit"), 4) if t else None,
                       "target_ccy": t.get("profit_ccy") if t else None,
                       "target_cny_yi": _r(pf_t, 4)},
            "metrics": metrics, "primary": primary,
            "primary_effective": (primary if (primary_row and primary_row.get("chg_pct") is not None)
                                  else (primary_fallback or primary)),
            "pgp": pgp,
            "views": views,
            "missing": missing,
            "note": b.get("note") or "", "as_of": b.get("as_of") or "",
            "updated_at": b.get("updated_at")}
