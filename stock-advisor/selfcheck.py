# -*- coding: utf-8 -*-
"""上线后自检（2026-12-15 做T引擎全天静默失效事故驱动）。

为什么要有这个模块（实测驱动的补丁）
--------------------------------------
2026-12-15 上午：凌晨连续重建 8 个镜像（1.0.26~1.0.32），每次只 COPY 了 app.py，
**没同步 t_trading.py**。容器里 app.py 调 `t_trading.advisory(..., risk=..., risk_ctx=...)`
而旧版 t_trading.advisory 没这两个参数 → 每轮 TypeError → 守护线程的 except 只
print 到 stdout → **零判定、零提醒、零落库**，用户整整两个交易时段没收到智谱的高抛信号。
同一天模拟盘也全崩：app.py 传 `check_stop_loss(..., anchor_code=)`，而容器里的
paper_trading 没有这个参数 → 9 轮盘中周期全是 TypeError。

这类事故有三个共同特征，正好对应本模块的检查项：
1. **半补丁部署**（跨模块调用签名对不上）→ `cross_module_contracts`（AST + 真实签名比对）
2. **静默失效**（线程死了但没人知道）→ `thread_alive` + `t_engine_freshness`（用**数据库证据**判定）
3. **依赖不可达**（行情/推送/磁盘）→ `data_dependencies` / `wx_outbound_session` / `disk_space`

设计约束（都是本项目的硬规矩，改之前先读 AGENTS.md）
------------------------------------------------------
- **绝不 import app**：app.py 一 import 就连库建表，耗时 80 秒起。
  所有外部依赖一律从 `deps` 注入（get_conn / conf / base_url / role）。
- **绝不依赖 requests**：离线自测必须能跑，所以 HTTP 探测一律用 urllib。
- **不打扰用户**：微信推送通道只**读状态**，绝不为了自检发一条真消息。
- **分级**：blockers（必须回滚）与 actions（只需提示用户）分开。
  微信会话断了是 actions —— 不能因为它把一次好部署回滚掉。

deps 约定（契约 4 个键必须有；其余是可选覆盖项，只为离线自测/部署门禁存在）
-------------------------------------------------------------------------
必填：
  get_conn    可调用，返回 psycopg2 连接上下文（`with get_conn() as conn`）
  conf        配置 dict（整份 config.yaml 的内容）
  base_url    "http://127.0.0.1:8686"（容器内自探测用）
  role        "primary" | "replica"
可选：
  now             datetime：覆盖「当前时间」（默认取北京时间 UTC+8）
  is_trading_day  callable(date) -> bool|None：覆盖交易日判定
  app_path        app.py 路径（默认本文件同目录的 app.py）
  modules         {"paper_trading": 模块对象, ...}：注入模块对象做签名比对
  daemon_names_started / daemon_names_alive  线程名集合（覆盖 sys.sa_started_daemons / threading.enumerate）
  wx_session      dict：覆盖 notifier._wx_session
  disk_path       磁盘路径（默认 /opt/stock-advisor/data）
  disk_usage_pct  float：直接给使用率（自测用）
  data_service_url str：数据服务健康地址（默认 http://127.0.0.1:8080/health；传 "" 跳过探测）
  http_get        callable(url, timeout) -> (code, body)：覆盖 HTTP 探测（自测用）

对外契约（app.py 接线时按这个来）
--------------------------------
run_all(deps) -> dict / persist(deps, result, trigger) -> bool / latest(deps) -> dict
每个 results 条目固定含 name/status/detail/fix 四个键，**额外**多一个 severity
（"blocker"/"action"/""），用来把「必须回滚」和「只需提示用户」两类失败区分开，
也保证 persist 之后 latest() 还能原样还原这两个集合。
"""
from __future__ import annotations

import ast
import inspect
import json
import os
import shutil
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# 自检结果表：一次自检一行，页面/接口直接读它
DDL = """CREATE TABLE IF NOT EXISTS sa_selfcheck_runs (
  id BIGSERIAL PRIMARY KEY,
  ran_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  trigger TEXT NOT NULL DEFAULT 'loop',
  status TEXT NOT NULL DEFAULT 'unknown',
  ok_count INTEGER NOT NULL DEFAULT 0,
  warn_count INTEGER NOT NULL DEFAULT 0,
  fail_count INTEGER NOT NULL DEFAULT 0,
  results JSONB NOT NULL DEFAULT '[]'::jsonb
);"""

# 交易时段（A 股 09:30-11:35 / 13:00-15:20；港股多半小时，统一下探到 15:20）
# 与 app.py 的 _t_advisory_loop / _t_adv_watchdog 保持同一口径。
SESSION_AM = (9 * 60 + 30, 11 * 60 + 35)
SESSION_PM = (13 * 60, 15 * 60 + 20)
# 交易时段内超过这个分钟数没有新的判断记录 → 判定做T引擎没在跑（和 app.py 看门狗同阈值）
FRESH_LIMIT_SEC = 20 * 60
# 必须活着的守护线程（app.py 的 _start_daemon 用的名字）
REQUIRED_DAEMONS = ("sa_t_advisory", "sa_t_adv_watchdog", "sa_paper",
                    "sa_wx_inbound", "sa_strategy_daily", "sa_daily_reports")
# 要做签名比对的跨模块调用目标
CONTRACT_MODULES = ("paper_trading", "t_trading")
# 数据服务健康检查地址（101 上是 sa-data-service 容器）
DEFAULT_DATA_SERVICE = "http://127.0.0.1:8080/health"
# 本文件所在目录（app.py 默认同目录）
APP_DIR = os.path.dirname(os.path.abspath(__file__))
# 北京时间：容器/宿主机时区不一定是中国时区，交易时段判定必须显式用 +08:00
CN_TZ = timezone(timedelta(hours=8))


# =============================================================================
# 小工具
# =============================================================================

def _now_cn(deps: dict) -> datetime:
    """当前北京时间。deps["now"] 可注入（离线自测需要确定性的时间）。"""
    n = deps.get("now")
    if isinstance(n, datetime):
        if n.tzinfo is None:
            return n.replace(tzinfo=CN_TZ)
        return n.astimezone(CN_TZ)
    return datetime.now(CN_TZ)


def _http_get(url: str, timeout: int = 5):
    """默认 HTTP 探测实现（只依赖标准库）。

    返回 (status_code, note)。**连接失败/超时都返回错误而不是抛异常** ——
    自检不能因为探不到服务就自己崩掉（崩了就看不到真正的故障原因）。
    """
    req = urllib.request.Request(url, headers={"User-Agent": "sa-selfcheck/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            try:
                resp.read(2048)
            except Exception:      # noqa: BLE001  读 body 失败不影响「可达」这个结论
                pass
            return int(getattr(resp, "status", 0) or 0), ""
    except urllib.error.HTTPError as exc:
        # 4xx/5xx 也是「服务在」，只是状态不对 —— 交给调用方按 200 要求判
        return int(exc.code), "HTTP %s" % exc.code
    except Exception as exc:       # noqa: BLE001  URLError/timeout/socket 错误
        return 0, "%s: %s" % (type(exc).__name__, exc)


def _query(deps: dict, sql: str, params=None, one: bool = False):
    """跑一条 SQL。返回 list[tuple]（one=True 时返回单行或 None）。

    get_conn 缺失/连接失败都**抛出去**给调用方判 —— 各检查项要区分
    「查不到证据」和「查到了证据说明没问题」。
    """
    get_conn = deps.get("get_conn")
    if not callable(get_conn):
        raise RuntimeError("deps 里没有 get_conn")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            if one:
                return cur.fetchone()
            return list(cur.fetchall() or [])


def _trading_day_state(d, deps: dict):
    """今天是不是交易日。返回 (is_trading_day: bool, note: str)。

    note 会说明判定依据 —— 日历不可得时按「周一~周五」近似，**必须在 detail 里说清楚**，
    否则用户会以为这是精确结论。
    """
    fn = deps.get("is_trading_day")
    if callable(fn):
        try:
            v = fn(d)
        except Exception as exc:      # noqa: BLE001
            v = None
            note = "交易日判定函数异常（%s）" % exc
        else:
            note = "交易日历：deps 注入的判定函数"
        if v is not None:
            return bool(v), note
        return (d.weekday() < 5), note + "；判定不可得，按周一~周五近似"
    try:
        import holiday_calendar
        v = holiday_calendar.is_trading_day(d)
        if v is not None:
            return bool(v), "交易日历：holiday_calendar.is_trading_day"
    except Exception as exc:          # noqa: BLE001
        return (d.weekday() < 5), "交易日历不可用（%s），按周一~周五近似判定" % exc
    return (d.weekday() < 5), "交易日历不可得，按周一~周五近似判定"


# =============================================================================
# 检查项 1：跨模块调用签名（半补丁部署的照妖镜）
# =============================================================================

class _Sig(object):
    """函数签名的统一表示（inspect 解析出来的与 AST 解析出来的长得一样）。

    为什么不用 inspect 一把梭：容器里那个「旧版 t_trading.py」**导进来就报错**
    （依赖版本对不上）的时候，inspect 根本拿不到签名 —— 而那恰恰是最需要报警的场合。
    所以运行时优先 inspect，兜底解析磁盘源码。
    """

    __slots__ = ("pos", "kwonly", "vararg", "varkw", "src")

    def __init__(self, pos, kwonly=(), vararg=None, varkw=None, src=""):
        self.pos = list(pos)          # [(name, has_default), ...] 位置参数
        self.kwonly = list(kwonly)     # [name, ...] 仅关键字参数
        self.vararg = vararg
        self.varkw = varkw
        self.src = src

    @property
    def positional_count(self) -> int:
        return len(self.pos)

    @property
    def has_varargs(self) -> bool:
        return bool(self.vararg)

    def accepts_kw(self, name: str) -> bool:
        if self.varkw:
            return True
        if any(n == name for n, _ in self.pos):
            return True
        return name in self.kwonly

    def text(self) -> str:
        parts = [n for n, _ in self.pos]
        if self.kwonly:
            parts.append("*, " + ", ".join(self.kwonly))
        if self.vararg:
            parts.append("*" + self.vararg)
        if self.varkw:
            parts.append("**" + self.varkw)
        return "(%s)" % ", ".join(parts)


def _sig_from_inspect(fn, src: str) -> _Sig:
    sig = inspect.signature(fn)
    pos, kwonly = [], []
    vararg = varkw = None
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_POSITIONAL:
            vararg = p.name
        elif p.kind == inspect.Parameter.VAR_KEYWORD:
            varkw = p.name
        elif p.kind == inspect.Parameter.KEYWORD_ONLY:
            kwonly.append(p.name)
        else:
            pos.append((p.name, p.default is not inspect.Parameter.empty))
    return _Sig(pos, kwonly, vararg, varkw, src)


def _sig_from_ast(node, src: str) -> _Sig:
    a = node.args
    posargs = list(getattr(a, "posonlyargs", []) or []) + list(a.args)
    ndef = len(a.defaults)
    pos = []
    for i, arg in enumerate(posargs):
        pos.append((arg.arg, i >= len(posargs) - ndef))
    kwonly = [x.arg for x in (a.kwonlyargs or [])]
    vararg = a.vararg.arg if a.vararg else None
    varkw = a.kwarg.arg if a.kwarg else None
    return _Sig(pos, kwonly, vararg, varkw, src)


_MOD_FUNCS_CACHE: dict = {}


def _module_top_functions(path: str) -> dict:
    """解析模块源码，返回 {函数名: ast.FunctionDef}（只取模块级定义）。

    为什么要缓存：paper_trading.py 有 21 万字符，解析一次 ~1 秒；app.py 里有
    39 处跨模块调用，不缓存就是 39 次重复解析 = 40 秒白等（自检是要在接口里
    同步跑的，不能慢到把请求拖死）。
    """
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0
    key = (path, mtime)
    hit = _MOD_FUNCS_CACHE.get(key)
    if hit is not None:
        return hit
    with open(path, encoding="utf-8-sig") as f:
        tree = ast.parse(f.read())
    out = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = node
    _MOD_FUNCS_CACHE.clear()      # 只留最新一份：换镜像后不会读到旧缓存
    _MOD_FUNCS_CACHE[key] = out
    return out


def _collect_sites(tree, modules):
    """**一次**遍历同时收集：模块别名 / from-import / 跨模块调用点。

    为什么必须一次遍历完：app.py 有 8 万多个 AST 节点，一次 ast.walk 要 2.2 秒；
    分三次走就是 6.6 秒白等 —— 自检是要在接口里同步跑的，不能把请求拖死。
    """
    aliases = {}
    from_imports = {}
    raw = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                if al.asname:
                    aliases[al.asname] = al.name
                else:
                    aliases[al.name.split(".")[0]] = al.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            if node.module in modules:
                for al in node.names:
                    if al.name == "*":
                        continue
                    from_imports[al.asname or al.name] = (node.module, al.name)
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                raw.append(("attr", fn.value.id, fn.attr, node))
            elif isinstance(fn, ast.Name):
                raw.append(("name", fn.id, None, node))
    # 别名/导入要在遍历结束后再解析：BFS 顺序不能保证 import 语句一定先被看到
    calls = []
    for kind, base, attr, node in raw:
        if kind == "attr":
            mod = aliases.get(base)
            if mod in modules:
                calls.append((mod, attr, node))
        else:
            hit = from_imports.get(base)
            if hit:
                calls.append((hit[0], hit[1], node))
    return calls


def _resolve_sig(mod, fname, app_dir, deps):
    """拿到目标函数的真实签名。返回 (_Sig|None, 说明文字)。

    优先级：运行时已加载的模块（inspect，最权威 —— 那就是容器真正会跑的代码）
    → deps 注入的模块 → 磁盘上的模块源码（AST，import 失败时的兜底）。
    """
    modules_map = deps.get("modules") or {}
    obj = None
    src = ""
    if mod in modules_map:
        obj = modules_map[mod]
        src = "注入的 %s 模块" % mod
    else:
        obj = sys.modules.get(mod)
        if obj is not None:
            src = "已加载的 %s 模块" % mod
    if obj is not None:
        fn = getattr(obj, fname, None)
        if fn is None:
            return None, "%s 里**没有** %s 这个函数（%s）" % (mod, fname, src)
        try:
            return _sig_from_inspect(fn, src), src
        except Exception as exc:      # noqa: BLE001
            return None, "%s.%s 签名读取失败（%s）" % (mod, fname, exc)
    path = os.path.join(app_dir, mod + ".py")
    if not os.path.exists(path):
        return None, "找不到 %s（既没加载，也没有 %s 源码）" % (mod, path)
    try:
        funcs = _module_top_functions(path)
    except Exception as exc:          # noqa: BLE001
        return None, "解析 %s 失败：%s" % (path, exc)
    node = funcs.get(fname)
    if node is None:
        return None, "%s 源码里**没有** %s 这个函数（%s）" % (mod, fname, path)
    return _sig_from_ast(node, "磁盘源码 " + path), "磁盘源码 " + path


def _contract_scan(deps):
    """app.py 里对 paper_trading/t_trading 的调用，参数必须被目标函数接受。

    这就是 2026-12-15 那次半补丁部署的照妖镜：容器里 app.py 是新版、t_trading.py 是旧版，
    `advisory(..., risk=..., risk_ctx=...)` 直接 TypeError，做T引擎死了一上午。
    """
    app_path = deps.get("app_path") or os.path.join(APP_DIR, "app.py")
    modules = tuple(deps.get("contract_modules") or CONTRACT_MODULES)
    if not os.path.exists(app_path):
        return ("fail", "找不到 app.py：%s" % app_path,
                "确认部署目录里有 app.py（自检读的是磁盘上的源码，不是镜像里的旧版本）。",
                "blocker")
    try:
        with open(app_path, encoding="utf-8-sig") as f:
            tree = ast.parse(f.read())
    except Exception as exc:          # noqa: BLE001
        return ("fail", "解析 app.py 失败：%s" % exc,
                "app.py 语法有问题，先把它编译通过。", "blocker")
    app_dir = os.path.dirname(os.path.abspath(app_path))
    calls = _collect_sites(tree, modules)
    problems = []
    srcs = set()
    for mod, fname, node in calls:
        sig, desc = _resolve_sig(mod, fname, app_dir, deps)
        if sig is None:
            problems.append("app.py:%d 调用 %s.%s，但%s" % (node.lineno, mod, fname, desc))
            continue
        srcs.add(sig.src)
        npos = len(node.args)
        if npos > sig.positional_count and not sig.has_varargs:
            problems.append("app.py:%d 调用 %s.%s 传了 %d 个位置参数，目标函数只接受 %d 个（签名 %s）"
                            % (node.lineno, mod, fname, npos, sig.positional_count, sig.text()))
        for kw in node.keywords:
            if kw.arg is None:
                continue      # **kwargs 展开，静态不可判定，跳过（不假装能判）
            if not sig.accepts_kw(kw.arg):
                problems.append("app.py:%d 调用 %s.%s(..., %s=...)，目标函数**不接受**该参数（签名 %s）"
                                % (node.lineno, mod, fname, kw.arg, sig.text()))
    if problems:
        # 前 3 条直接列出来 —— 只列第一条的话，另一处不匹配（比如 anchor_code）
        # 就被藏进计数里，用户还得自己再翻一遍才知道要一起补哪个文件。
        shown = problems[:3]
        detail = "跨模块调用签名对不上（%d 处）：%s" % (len(problems), "；".join(shown))
        if len(problems) > len(shown):
            detail += "；还有 %d 处没列出来" % (len(problems) - len(shown))
        return ("fail",
                detail,
                "把 app.py 与 %s **一起**打进同一个镜像重新部署（叠层构建时这几个文件都要 COPY 进去）——"
                "只更新 app.py 会让整条链路每轮 TypeError 静默死亡。" % "、".join(modules),
                "blocker")
    if not calls:
        return ("na", "app.py 里没有找到对 %s 的调用点（签名无从比对）" % "、".join(modules), "", "")
    return ("ok",
            "检查了 %d 处 %s 跨模块调用，签名全部对得上（来源：%s）"
            % (len(calls), "、".join(modules), "、".join(sorted(srcs)) or "未知"),
            "", "")


# 跨模块签名的**结果**缓存：{(app路径, mtime, 模块mtime...): (status, detail, fix, severity)}。
# 为什么缓存结果而不是 AST：app.py 的 AST 有 8 万个节点、常驻内存太大；
# 而自检是循环跑的，文件没变就没必要重算（第一次 ~6 秒，之后是毫秒级）。
_CONTRACT_CACHE: dict = {}


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _check_cross_module_contracts(deps):
    """app.py 里对 paper_trading/t_trading 的调用，参数必须被目标函数接受。

    这就是 2026-12-15 那次半补丁部署的照妖镜：容器里 app.py 是新版、t_trading.py 是旧版，
    advisory(..., risk=..., risk_ctx=...) 直接 TypeError，做T引擎死了一上午。
    """
    deps = deps or {}
    app_path = deps.get("app_path") or os.path.join(APP_DIR, "app.py")
    modules = tuple(deps.get("contract_modules") or CONTRACT_MODULES)
    app_dir = os.path.dirname(os.path.abspath(app_path))
    key = (os.path.abspath(app_path), _mtime(app_path),
           tuple((m, _mtime(os.path.join(app_dir, m + ".py"))) for m in modules))
    if not deps.get("modules"):     # 注入了模块对象时结果依赖注入内容，不缓存
        hit = _CONTRACT_CACHE.get(key)
        if hit is not None:
            return hit
    out = _contract_scan(deps)
    if not deps.get("modules"):
        _CONTRACT_CACHE.clear()
        _CONTRACT_CACHE[key] = out
    return out


# =============================================================================
# 检查项 2：守护线程还活着吗
# =============================================================================

def _check_thread_alive(deps):
    """进程内关键守护线程是否都还活着。

    ⚠️ 「活着」不等于「在干活」：线程空转、循环里每轮 TypeError 但线程没退出，
    线程依然是活的。所以干活与否由第 3 项（数据库证据）判定。
    """
    started = deps.get("daemon_names_started")
    alive = deps.get("daemon_names_alive")
    if started is None:
        started = getattr(sys, "sa_started_daemons", None) or set()
    started = set(started)
    if alive is None:
        alive = {t.name for t in threading.enumerate() if t.is_alive()}
    alive = set(alive)
    required = tuple(deps.get("daemon_names") or REQUIRED_DAEMONS)
    dead = [n for n in required if n in started and n not in alive]
    missing = [n for n in required if n not in started]
    extra_dead = sorted((started - alive) - set(required))
    if dead:
        detail = "关键守护线程**已死**：%s（启动记录里有，线程却不在了）" % "、".join(dead)
        if extra_dead:
            detail += "；另外还有非关键线程已死：%s" % "、".join(extra_dead)
        return ("fail", detail,
                "看容器日志里对应线程的异常栈；线程死掉 = 那条业务链路整条停摆"
                "（2026-12-15 做T引擎就是这样死的）。",
                "blocker")
    if not started:
        return ("na", "当前进程没有 sa_started_daemons 记录（不是主应用进程，无法判定守护线程）", "", "")
    detail = "关键守护线程 %d/%d 存活" % (len(required) - len(missing), len(required))
    if missing:
        detail += "（未启动：%s —— 按配置或角色本来就该没起，比如 replica 不跑 sa_paper）" % "、".join(missing)
    if extra_dead:
        detail += "；另外有非关键线程已死：%s" % "、".join(extra_dead)
    return ("ok", detail, "", "")


# =============================================================================
# 检查项 3：做T引擎有没有真在跑（数据库证据）
# =============================================================================

def _check_t_engine_freshness(deps):
    """做T引擎的新鲜度：用 sa_t_advisory_log 的 max(created_at) 判定。

    为什么用落库而不是看线程：落库即跑过（AGENTS.md 的硬证据），
    docker logs 会随换容器清空，DB 不会。
    """
    now = _now_cn(deps)
    td, cal_note = _trading_day_state(now.date(), deps)
    hm = now.hour * 60 + now.minute
    in_session = ((SESSION_AM[0] <= hm <= SESSION_AM[1])
                  or (SESSION_PM[0] <= hm <= SESSION_PM[1]))
    if not td:
        return ("na", "今天（%s）不是交易日，不判定做T引擎新鲜度。%s" % (now.date(), cal_note), "", "")
    if not in_session:
        return ("na",
                "当前北京时间 %s 不在交易时段（09:30-11:35 / 13:00-15:20），不判定。%s"
                % (now.strftime("%H:%M"), cal_note),
                "", "")
    sql = ("SELECT max(created_at), EXTRACT(EPOCH FROM (now() - max(created_at)))::float8 "
           "FROM sa_t_advisory_log")
    try:
        row = _query(deps, sql, one=True)
    except Exception as exc:          # noqa: BLE001
        return ("warn", "查不到做T判断记录（%s）—— 无法判定引擎是否在跑。" % exc,
                "确认 sa_t_advisory_log 表存在（init_db 要带上 t_trading.DDL）。", "")
    if not row:
        return ("warn", "sa_t_advisory_log 查不到任何行，无法判定。", "确认数据库可读。", "")
    last_at, age = row[0], row[1]
    extra = ""
    app_mod = sys.modules.get("app")
    st = getattr(app_mod, "_T_ADV_STATE", None) if app_mod else None
    if isinstance(st, dict) and st.get("last_ok"):
        extra = "；进程内看门狗状态：最后一次成功判定 %.1f 分钟前" % (
            (now.timestamp() - float(st.get("last_ok"))) / 60.0)
    if last_at is None:
        return ("fail",
                "sa_t_advisory_log **一条记录都没有** —— 做T引擎在交易时段内从未跑过%s。"
                "若当前没有实盘持仓，引擎无事可判也会是空的，先确认持仓非空。" % extra,
                "查容器日志的 [t-adv] 段；多半是 advisory 的调用参数与容器里的 t_trading.py 对不上。",
                "blocker")
    try:
        age_s = float(age)
    except (TypeError, ValueError):
        age_s = None
    if age_s is None:
        return ("warn", "算不出判断记录的时间差（last_at=%s）" % last_at, "确认 created_at 列正常。", "")
    if age_s > FRESH_LIMIT_SEC:
        return ("fail",
                "距最近一条做T判断记录已 %.1f 分钟（阈值 %d 分钟）—— 交易时段内引擎没在跑%s。"
                % (age_s / 60.0, FRESH_LIMIT_SEC // 60, extra),
                "查容器日志的 [t-adv] 段（每轮 TypeError 会打一行）；"
                "确认 app.py 与 t_trading.py 是同一版本一起部署的。",
                "blocker")
    return ("ok",
            "最近一条做T判断记录是 %.1f 分钟前（%s）%s" % (age_s / 60.0, last_at, extra),
            "", "")


# =============================================================================
# 检查项 4：模拟盘周期台账
# =============================================================================

def _check_paper_cycle_health(deps):
    """sa_paper_cycles 今天的周期有没有报错。

    2026-12-15 模拟盘 9 轮盘中周期全是 TypeError（check_stop_loss 的 anchor_code 参数），
    而这个错只落在 sa_paper_cycles.error 里 —— 界面上看不出「整条链路挂了」。
    """
    now = _now_cn(deps)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = day0 + timedelta(days=1)
    sql = ("SELECT slot, kind, error, created_at FROM sa_paper_cycles "
           "WHERE trade_date >= %s AND trade_date < %s ORDER BY created_at DESC LIMIT 100")
    try:
        rows = _query(deps, sql, params=(day0.replace(tzinfo=None), day1.replace(tzinfo=None)))
    except Exception as exc:          # noqa: BLE001
        return ("warn", "查不到模拟盘周期台账（%s）" % exc,
                "确认 sa_paper_cycles 表存在。", "")
    errs = []
    for r in rows:
        err = (r[2] or "") if len(r) > 2 else ""
        if str(err).strip():
            errs.append((r[0], r[1] if len(r) > 1 else "", str(err).strip()))
    if errs:
        slot, kind, err = errs[0]
        detail = "今天有 %d 个周期带 error（intraday %d 个）；最近一条：slot=%s kind=%s error=%s" % (
            len(errs), len([e for e in errs if (e[1] or "") == "intraday"]), slot, kind, err[:300])
        if len(errs) > 1:
            detail += "；另外 %d 个周期也带 error" % (len(errs) - 1)
        return ("fail", detail,
                "按 error 里的异常名对症修（多半又是跨模块参数对不上）；"
                "修完确认 app.py 与 paper_trading.py 一起部署。",
                "blocker")
    if not rows:
        return ("warn", "今天还没有跑过任何模拟盘周期。",
                "看 _paper_loop 线程有没有起；如果模拟盘是你刻意关掉的，忽略本项。", "")
    kinds = {}
    for r in rows:
        kinds[r[1] if len(r) > 1 else ""] = kinds.get(r[1] if len(r) > 1 else "", 0) + 1
    return ("ok",
            "今天已跑 %d 个周期（%s），最近一次 slot=%s，无 error"
            % (len(rows), "、".join("%s×%d" % (k or "?", v) for k, v in sorted(kinds.items())), rows[0][0]),
            "", "")


# =============================================================================
# 检查项 5：微信出站会话
# =============================================================================

def _check_wx_outbound_session(deps):
    """推送通道是否可用。**只读状态，绝不为了自检发一条真消息**（会打扰用户）。

    iLink 的规矩：容器一重启，iLink 侧认为客户端离线，出站 sendmessage 一直
    ret=-2 prepare failed；**程序化 notifystart / notifystop+notifystart 都救不回来**，
    必须用户在微信里给 bot 发一条任意消息。这条属 actions（提示用户），**不该回滚部署**。
    """
    state = deps.get("wx_session")
    src = "deps.wx_session"
    if state is None:
        mod = deps.get("notifier_module") or sys.modules.get("notifier")
        if mod is None:
            try:
                import notifier as mod          # 运行时才导入，别拖慢其它检查
                src = "import notifier"
            except Exception as exc:             # noqa: BLE001
                mod = None
                src = "notifier 不可用（%s）" % exc
        if mod is not None:
            for attr in ("_wx_session", "_session_state", "_wx_state"):
                v = getattr(mod, attr, None)
                if isinstance(v, dict):
                    state = v
                    src = "notifier.%s" % attr
                    break
    if not isinstance(state, dict):
        return ("na", "拿不到 notifier 的模块级会话状态（%s）" % src, "", "")
    since = state.get("prepare_failed_since")
    count = state.get("prepare_failed_count")
    last_ok = state.get("last_ok_at")
    # 字段名兜底：不同版本的 notifier 可能把「失败发生时刻」叫别的名字，
    # 凡是 fail/error 结尾于 since/at 且有值的键都按「会话已断」算。
    alt = None
    for k, v in state.items():
        kl = str(k).lower()
        if kl in ("prepare_failed_since", "prepare_failed_count", "last_ok_at"):
            continue
        if ("fail" in kl or "error" in kl) and (kl.endswith("since") or kl.endswith("at")) and v:
            alt = (k, v)
            break
    if since not in (None, 0, "", False) or alt:
        return ("fail",
                "微信出站会话已断（prepare_failed_since=%s%s，失败计数 %s，最后成功 %s）"
                % (since, ("，%s=%s" % alt) if alt else "", count, last_ok),
                "在微信里给 bot 发一条任意消息即可恢复出站会话"
                "（程序化 notifystart / notifystop+notifystart **救不回来**）。",
                "action")
    if count:
        return ("warn",
                "历史上出现过 %s 次 prepare failed（当前没有进行中的失败），最后成功 %s" % (count, last_ok),
                "若微信推不出去，在微信里给 bot 发一条任意消息即可恢复出站会话。",
                "")
    known = ("prepare_failed_since", "prepare_failed_count", "last_ok_at")
    if not any(k in state for k in known):
        return ("na",
                "拿到了 notifier 的会话状态字典，但里面没有 %s 这些可判字段（现有键：%s）"
                % ("/".join(known), "、".join(sorted(str(k) for k in state)) or "空"),
                "确认 notifier 暴露的会话状态字段名与自检约定一致。", "")
    return ("ok", "出站会话状态正常（最后成功 %s）" % (last_ok or "未知"), "", "")


# =============================================================================
# 检查项 6：数据依赖（数据库 + 行情/数据服务）
# =============================================================================

def _check_data_dependencies(deps):
    """数据库、行情服务、数据服务是否可达。

    超时/失败**不抛异常**，一律记进结果里。数据库/应用不可达 → 必须回滚；
    数据服务挂了是运维问题 → 提示就行，回滚应用没用。
    """
    problems = []
    db_ok = True
    try:
        _query(deps, "SELECT 1", one=True)
    except Exception as exc:          # noqa: BLE001
        db_ok = False
        problems.append("数据库不可达：%s: %s" % (type(exc).__name__, exc))
    http_get = deps.get("http_get") or _http_get
    base = (deps.get("base_url") or "").rstrip("/")
    app_ok = True
    if base:
        try:
            # 30 秒不是随便给的：101 上首页要拼自选/持仓/行情，实测接近 10 秒，
            # 用 5 秒的短超时会把「慢」误判成「挂了」，然后门禁把好部署回滚掉。
            code, note = http_get(base + "/", timeout=30)
            if code == 0 or code >= 500:
                app_ok = False
                problems.append("应用不可达/异常：%s/ → %s" % (base, note or ("HTTP %s" % code)))
        except Exception as exc:      # noqa: BLE001
            app_ok = False
            problems.append("应用探测异常：%s/%s" % (type(exc).__name__, exc))
    ds_url = deps.get("data_service_url")
    if ds_url is None:
        # ⚠️ 2026-12-16 修：默认的 127.0.0.1:8080 是**宿主回环**，容器内根本不通
        # （数据服务 sa-data-service 是**另一个容器**，端口发布在宿主 8080）⇒ 自检在
        # 容器内每次都误报「数据服务不可达」（12-16 午休部署时实测：配置里明明是
        # http://101.43.25.101:8080，容器内实测 200，但自检报 FAIL）。
        # 真实地址在 config.yaml 的 sector.data_service_url —— 优先按配置走；
        # 配置里没有才退回回环地址（本地开发时 127.0.0.1 才是对的）。
        _conf = deps.get("conf") or {}
        _sector = _conf.get("sector") or {}
        _cfg_url = (_sector.get("data_service_url") or "").strip()
        if _cfg_url:
            ds_url = _cfg_url.rstrip("/")
            if not ds_url.endswith("/health"):
                ds_url += "/health"
        else:
            ds_url = DEFAULT_DATA_SERVICE
    ds_ok = True
    if ds_url:
        try:
            code, note = http_get(ds_url, timeout=5)
            if code == 0 or code >= 500:
                ds_ok = False
                problems.append("数据服务不可达/异常：%s → %s" % (ds_url, note or ("HTTP %s" % code)))
        except Exception as exc:      # noqa: BLE001
            ds_ok = False
            problems.append("数据服务探测异常：%s/%s" % (type(exc).__name__, exc))
    if problems:
        severity = "blocker" if (not db_ok or not app_ok) else "action"
        fix = ("查数据库连接（DB_* 与云库可用性）和应用日志；"
               "数据服务那台（sa-data-service）是独立容器，挂了回滚应用也没用。")
        return ("fail", "；".join(problems), fix, severity)
    detail = "数据库、应用（%s）、数据服务（%s）都可达" % (base or "未配置", ds_url or "已跳过")
    return ("ok", detail, "", "")


# =============================================================================
# 检查项 7：磁盘
# =============================================================================

def _check_disk_space(deps):
    """磁盘使用率。101 磁盘 98% 时曾差点让整机 IO 饱和。"""
    pct_override = deps.get("disk_usage_pct")
    path = None
    for cand in (deps.get("disk_path"), deps.get("data_path"),
                 "/opt/stock-advisor/data", APP_DIR):
        if cand and os.path.isdir(cand):
            path = cand
            break
    if pct_override is not None:
        pct = float(pct_override)
        src = "注入的使用率"
    elif path is None:
        return ("na", "找不到可测的磁盘路径（/opt/stock-advisor/data 不存在）", "", "")
    else:
        try:
            du = shutil.disk_usage(path)
            pct = (du.used / du.total * 100.0) if du.total else 0.0
            src = path
        except Exception as exc:      # noqa: BLE001
            return ("na", "读磁盘用量失败：%s" % exc, "", "")
    if pct > 97.0:
        # ⚠️ 磁盘满**不是 blocker**：blocker 的语义是「这次部署的应用本身坏了，
        # 回滚能解决」。磁盘满回滚一点用没有（还是满的），只会把好容器换成旧容器
        # 再叠一层风险 —— 所以它是 action（要人去清），门禁只报警不自动回滚。
        # 真到写不进库的时候，data_dependencies 那项会因为数据库不可达报 blocker。
        return ("fail",
                "磁盘使用率 %.1f%%（%s）—— 已经到要出事的区间了"
                "（**这条要人工清理，回滚没用**）" % (pct, src),
                "清理旧镜像/构建缓存（docker builder prune -f、删旧容器），"
                "磁盘满了会导致整机 IO 饱和、数据库写不进去。",
                "action")
    if pct > 90.0:
        return ("warn", "磁盘使用率 %.1f%%（%s），偏高" % (pct, src),
                "尽快清理旧镜像与构建缓存（101 上只剩 1G 出头就会出事）。", "")
    return ("ok", "磁盘使用率 %.1f%%（%s）" % (pct, src), "", "")


# =============================================================================
# 检查项 8：关键开关
# =============================================================================

def _check_config_switches(deps):
    """关键开关被显式关掉 → warn（不是故障，是「你确定吗」）。"""
    conf = deps.get("conf") or {}
    if not isinstance(conf, dict):
        return ("na", "deps.conf 不是 dict，跳过开关检查", "", "")
    issues = []
    t_adv = conf.get("t_adv") if isinstance(conf.get("t_adv"), dict) else {}
    if "enabled" in t_adv and not t_adv.get("enabled"):
        issues.append("t_adv.enabled=false（实盘做T/趋势建议总开关被关）")
    paper = conf.get("paper") if isinstance(conf.get("paper"), dict) else {}
    if "enabled" in paper and not paper.get("enabled"):
        issues.append("paper.enabled=false（模拟盘总开关被关）")
    notify = conf.get("notify") if isinstance(conf.get("notify"), dict) else {}
    events = notify.get("events") if isinstance(notify.get("events"), dict) else {}
    ev = events.get("t_advisory")
    if isinstance(ev, dict):
        chans = {k: bool(v) for k, v in ev.items() if isinstance(v, bool)}
        if chans and not any(chans.values()):
            issues.append("notify.events.t_advisory 的所有渠道都是关的（%s）" % "、".join(sorted(chans)))
    else:
        try:
            import notify_events
            dflt = notify_events.event_default("t_advisory")
            if not any(dflt.values()):
                issues.append("t_advisory 通知事件的默认路由全是关的")
        except Exception:             # noqa: BLE001
            pass
    wx = notify.get("wx") if isinstance(notify.get("wx"), dict) else {}
    if "enabled" in wx and not wx.get("enabled"):
        issues.append("notify.wx.enabled=false（微信渠道总开关被关，任何微信推送都发不出去）")
    if issues:
        return ("warn", "；".join(issues),
                "确认这些开关是你自己关的；关掉 t_adv 就等于没有实盘做T提醒了。", "")
    return ("ok", "关键开关都在开启状态（t_adv / paper / notify 事件矩阵）", "", "")


# =============================================================================
# 检查项 9：接口
# =============================================================================

def _check_api_endpoints(deps):
    """应用自己的两个关键接口必须 200。"""
    base = (deps.get("base_url") or "").rstrip("/")
    if not base:
        return ("na", "deps 里没有 base_url，跳过接口探测", "", "")
    http_get = deps.get("http_get") or _http_get
    bad = []
    for path in ("/", "/api/holdings"):
        try:
            # 同上：首页在 101 上实测接近 10 秒，短超时会误判
            code, note = http_get(base + path, timeout=30)
            if code != 200:
                bad.append("%s → %s" % (path, note or ("HTTP %s" % code)))
        except Exception as exc:      # noqa: BLE001
            bad.append("%s → %s: %s" % (path, type(exc).__name__, exc))
    if bad:
        return ("fail",
                "接口探测失败：%s" % "；".join(bad),
                "看容器日志（启动就崩 / 建表卡住 / 端口没监听）；这类问题多半也是半补丁部署。",
                "blocker")
    return ("ok", "接口正常：/ 与 /api/holdings 均返回 200", "", "")


# =============================================================================
# 汇总
# =============================================================================

# 检查项顺序 = 出问题时最该先看的顺序
_CHECKS = (
    ("cross_module_contracts", _check_cross_module_contracts),
    ("thread_alive", _check_thread_alive),
    ("t_engine_freshness", _check_t_engine_freshness),
    ("paper_cycle_health", _check_paper_cycle_health),
    ("wx_outbound_session", _check_wx_outbound_session),
    ("data_dependencies", _check_data_dependencies),
    ("disk_space", _check_disk_space),
    ("config_switches", _check_config_switches),
    ("api_endpoints", _check_api_endpoints),
)

# 默认分级（results 里没有 severity 字段时的兜底）
_DEFAULT_SEVERITY = {
    "cross_module_contracts": "blocker",
    "thread_alive": "blocker",
    "t_engine_freshness": "blocker",
    "paper_cycle_health": "blocker",
    "wx_outbound_session": "action",
    "data_dependencies": "blocker",
    "disk_space": "blocker",
    "config_switches": "",
    "api_endpoints": "blocker",
}


def _classify(results) -> tuple:
    """把 results 里的 fail 分成 blockers（必须回滚）与 actions（提示用户即可）。"""
    blockers = []
    actions = []
    for r in results or []:
        if not isinstance(r, dict) or r.get("status") != "fail":
            continue
        sev = r.get("severity") or _DEFAULT_SEVERITY.get(r.get("name") or "", "action")
        if sev == "blocker":
            blockers.append(r.get("name") or "?")
        else:
            actions.append(r.get("name") or "?")
    return blockers, actions


def run_all(deps: dict) -> dict:
    """执行全部检查项。

    返回 {"status": "ok"|"warn"|"fail", "ok": n, "warn": n, "fail": n,
           "results": [{"name","status","detail","fix"}...],
           "blockers": [...], "actions": [...]}

    **任何检查项自己抛异常都不会让 run_all 崩**：那一项记成 fail
    （自检代码坏了也要有人看见，不能静默）。
    """
    deps = deps or {}
    results = []
    for name, fn in _CHECKS:
        try:
            status, detail, fix, severity = fn(deps)
        except Exception as exc:      # noqa: BLE001
            status = "fail"
            detail = "自检项自身抛异常：%s: %s" % (type(exc).__name__, exc)
            fix = "看 [selfcheck] 日志 —— 这是自检代码本身的问题。"
            severity = "blocker"
        item = {"name": name, "status": status, "detail": detail, "fix": fix}
        item["severity"] = severity if status == "fail" else ""
        results.append(item)
    blockers, actions = _classify(results)
    n_ok = len([r for r in results if r["status"] == "ok"])
    n_warn = len([r for r in results if r["status"] == "warn"])
    n_fail = len([r for r in results if r["status"] == "fail"])
    n_na = len([r for r in results if r["status"] == "na"])
    if n_fail:
        status = "fail"
    elif n_warn:
        status = "warn"
    else:
        status = "ok"
    out = {
        "status": status,
        "ok": n_ok,
        "warn": n_warn,
        "fail": n_fail,
        "na": n_na,
        "results": results,
        "blockers": blockers,
        "actions": actions,
        "at": _now_cn(deps).isoformat(timespec="seconds"),
        "role": deps.get("role") or "",
    }
    return out


def persist(deps: dict, result: dict, trigger: str = "loop") -> bool:
    """把一次结果写进 sa_selfcheck_runs。

    写失败**不抛异常**，返回 False —— 落库是观测，绝不能把调用方（守护线程/接口）拖崩。
    """
    try:
        get_conn = (deps or {}).get("get_conn")
        if not callable(get_conn):
            raise RuntimeError("deps 里没有 get_conn")
        payload = json.dumps((result or {}).get("results") or [], ensure_ascii=False, default=str)
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sa_selfcheck_runs "
                    "(trigger, status, ok_count, warn_count, fail_count, results) "
                    "VALUES (%s, %s, %s, %s, %s, CAST(%s AS jsonb))",
                    (trigger or "loop",
                     (result or {}).get("status") or "unknown",
                     int((result or {}).get("ok") or 0),
                     int((result or {}).get("warn") or 0),
                     int((result or {}).get("fail") or 0),
                     payload))
        return True
    except Exception as exc:          # noqa: BLE001
        print("[selfcheck] persist 失败（不抛异常）: %s: %s" % (type(exc).__name__, exc), flush=True)
        return False


def latest(deps: dict) -> dict:
    """读最近一次结果。没有就返回空结构（**不假装有数据**）。"""
    empty = {"status": "none", "ok": 0, "warn": 0, "fail": 0, "na": 0,
             "results": [], "blockers": [], "actions": [],
             "at": "", "trigger": "", "error": ""}
    try:
        get_conn = (deps or {}).get("get_conn")
        if not callable(get_conn):
            raise RuntimeError("deps 里没有 get_conn")
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT ran_at, trigger, status, ok_count, warn_count, fail_count, results "
                    "FROM sa_selfcheck_runs ORDER BY id DESC LIMIT 1")
                row = cur.fetchone()
    except Exception as exc:          # noqa: BLE001
        empty["error"] = "%s: %s" % (type(exc).__name__, exc)
        return empty
    if not row:
        return empty
    ran_at, trigger, status, ok_c, warn_c, fail_c, results = row
    if isinstance(results, (str, bytes)):
        try:
            results = json.loads(results)
        except Exception:             # noqa: BLE001
            results = []
    results = results or []
    blockers, actions = _classify(results)
    return {
        "status": status or "unknown",
        "ok": int(ok_c or 0),
        "warn": int(warn_c or 0),
        "fail": int(fail_c or 0),
        "na": len([r for r in results if isinstance(r, dict) and r.get("status") == "na"]),
        "results": results,
        "blockers": blockers,
        "actions": actions,
        "at": ran_at.isoformat() if hasattr(ran_at, "isoformat") else str(ran_at or ""),
        "trigger": trigger or "",
        "error": "",
    }
