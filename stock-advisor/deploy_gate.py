#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署门禁：叠层构建 → 原样复刻容器参数 → 起新容器 → 跑自检 → 有 blocker 就自动回滚。

为什么要有这个脚本（2026-12-15 事故驱动）
-------------------------------------------
那天凌晨连续重建 8 个镜像，每次只 COPY 了 app.py、没同步 t_trading.py，
做T引擎整个上午每轮 TypeError 静默死亡（异常只 print 到 stdout，不推送不落库），
用户直接亏钱。**光有自检不够**：自检是"上线后发现问题"，门禁是"**上线前就不让上**"。

门禁做三件事：
1. **叠层构建**：从 %%(BT%%--compose-from` 的基线镜像只 COPY %%(BT%%--files` 指定的文件。
   强制把 app.py / t_trading.py / paper_trading.py / selfcheck.py 放在同一批里 ——
   半补丁部署就是从这一步漏掉的。
2. **原样复刻容器参数**：用 %%(BT%%docker inspect` 把现有容器的 name/restart/log-opt/
   health-cmd/interval/timeout/start-period/retries/-v/-p/-e/-u/-w/Cmd **全部照抄**，
   只换镜像 tag。手工重敲 docker run 一定会漏参数（踩过：漏 --health-cmd 会永远 unhealthy，
   漏 --log-opt 会在只剩 800M 的磁盘上慢性自杀）。
3. **上线后自检 + 自动回滚**：调 %%(BT%%/api/selfcheck/run`（没有这个端点就退化成容器内
   `docker exec python -c "import selfcheck; ..."`）。只要有 blocker 就
   **自动回滚**到旧容器；只有 actions（需要用户操作，比如微信会话断了）就打印醒目警告、
   退出码 0 —— 不能因为"让用户在微信里发条消息"就把一次好部署回滚掉。

用法（跑在 101 宿主机上，不是容器里）：
    cd /opt/build/stock-advisor
    python3 deploy_gate.py --image stock-advisor:1.0.34 --compose-from stock-advisor:1.0.33 \
        --files app.py,t_trading.py,paper_trading.py,selfcheck.py,static/index.html \
        [--endpoint http://127.0.0.1:18686] [--container stock-advisor] \
        [--app-root /opt/stock-advisor] [--health-timeout 240] [--dry-run]

退出码：
    0  部署成功（可能有 actions 需要人工处理）
    1  部署失败或自检有 blocker（已自动回滚）

⚠️ 只用标准库（subprocess / urllib / json …）：101 宿主上不一定装了第三方包。
"""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime

DEFAULT_CONTAINER = "stock-advisor"
DEFAULT_OLD_NAME = "stock-advisor-old-gate"
DEFAULT_APP_ROOT = "/opt/stock-advisor"
DEFAULT_ENDPOINT = "http://127.0.0.1:18686"
DEFAULT_HEALTH_TIMEOUT = 240

# 建议每次部署都带上这几个文件 —— 半补丁事故的根源就是漏了 t_trading.py
RECOMMENDED_FILES = ("app.py", "t_trading.py", "paper_trading.py", "selfcheck.py")

# 必需挂载：门禁**强制补齐**，不再只靠"原样复刻旧容器"（2026-12-16 事故驱动）
#
# 12-16 上午做T引擎与模拟盘同时"静默半死"：重建容器时漏了 config.yaml 的 bind，
# 应用读的是**镜像层里 12-08 的旧 config.yaml** ⇒ llm.tiers 还指向已下线的
# nvidia/nemotron-3-ultra-550b-a55b ⇒ 模拟盘每轮 522 秒全是 400 失败；
# 用户在对话里改过的配置也**全部没生效**（页面/日志都看不出异常）。
#
# 为什么门禁没拦住：门禁的职责是"原样复刻旧容器参数"，而**旧容器本身就没这个
# 挂载** ⇒ 缺陷被一起复刻，复制得越忠实，错得越彻底。
# 所以关键挂载必须**断言 + 补齐**，而不是跟着旧容器走。
REQUIRED_MOUNTS = (
    # (宿主源, 容器内目标, 只读)
    ("/opt/stock-advisor-data/config.yaml", "/opt/stock-advisor/config.yaml", False),
)

# 容器内自检的 fallback 脚本（没有 /api/selfcheck/run 端点时用）
FALLBACK_CODE = r"""
import json, os, sys
sys.path.insert(0, "/opt/stock-advisor")
import selfcheck                     # 必须放在 sys.path.insert 之后
try:
    import psycopg2
except Exception:
    psycopg2 = None


def _env(path):
    env = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return env


ENV = _env("/opt/.env")


def get_conn():
    if psycopg2 is None:
        raise RuntimeError("容器里没有 psycopg2")
    return psycopg2.connect(
        host=ENV.get("DB_HOST", "127.0.0.1"),
        port=int(ENV.get("DB_PORT", "5432")),
        user=ENV.get("DB_USERNAME", "postgres"),
        password=ENV.get("DB_PASSWORD", ""),
        dbname=ENV.get("DB_DATABASE", "postgres"),
        connect_timeout=20)


conf = {}
try:
    import yaml
    for _p in ("/opt/stock-advisor/config.yaml", "/opt/stock-advisor/data/config.yaml"):
        try:
            with open(_p, encoding="utf-8") as f:
                conf = yaml.safe_load(f) or {}
            break
        except Exception:
            continue
except Exception:
    conf = {}

deps = {"get_conn": get_conn, "conf": conf,
        "base_url": "http://127.0.0.1:8686", "role": "primary"}
print(json.dumps(selfcheck.run_all(deps), ensure_ascii=False, default=str))
"""


# =============================================================================
# 命令执行：失败必须带得上诊断信息
# =============================================================================

def sh(args, check=True, input_text=None):
    """跑一条命令。失败抛 RuntimeError，并把 stdout/stderr 一起带出去。

    为什么要这么啰嗦：门禁脚本跑在生产机上，报错只说"失败了"等于没报。
    """
    proc = subprocess.run(args, input=input_text, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(
            "命令失败（rc=%d）：%s\n--- stdout ---\n%s\n--- stderr ---\n%s"
            % (proc.returncode, " ".join(args), (proc.stdout or "").strip(),
               (proc.stderr or "").strip()))
    return proc


def log(msg):
    print("[deploy_gate] %s" % msg, flush=True)


def err(msg):
    print("[deploy_gate] %s" % msg, file=sys.stderr, flush=True)


# =============================================================================
# 第 1 步：叠层构建
# =============================================================================

def build_image(tag, base, files, app_root, dry_run=False):
    """从 base 叠层 COPY files，打上 tag。返回 (构建上下文目录, Dockerfile 内容)。"""
    ctx = tempfile.mkdtemp(prefix="sa_gate_build_")
    lines = ["FROM %s" % base, ""]
    copied = []
    # ⚠️ **按目标目录合并成一条 COPY**（2026-12-16）：overlay2 的层数上限是 128，
    # 而基线镜像 1.0.33-tfix 已经叠到 **118 层** —— 一个文件一条 COPY 时，
    # 13 个文件就撞上限，构建报 "max depth exceeded"（12-16 午休部署实测）。
    # 合并后同样这 13 个文件只占 **2 层**（根目录 + mcp/）。
    groups = {}
    for f in files:
        src = os.path.abspath(f)
        if not os.path.isfile(src):
            raise RuntimeError("找不到要打进镜像的文件：%s（当前目录 %s）" % (f, os.getcwd()))
        rel = os.path.relpath(src, os.getcwd()).replace("\\", "/")
        if rel.startswith(".."):
            raise RuntimeError(
                "文件 %s 不在当前目录（%s）下面；请先 cd 到代码根目录再跑门禁，"
                "否则 COPY 的路径会错位" % (f, os.getcwd()))
        dest = os.path.join(ctx, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(src, dest)
        grp = os.path.dirname(rel) or "."
        groups.setdefault(grp, []).append(rel)
        copied.append(rel)
    for grp, rels in groups.items():
        target = os.path.join(app_root, "" if grp == "." else grp)
        # 多个源必须配目录目标（结尾带 /）
        lines.append("COPY %s %s/" % (" ".join(rels), target))
    lines.append("")
    # 层数护栏：基线太深时提前喊出来，别等构建报 max depth exceeded
    try:
        base_layers = len((json.loads(sh(["docker", "image", "inspect", base]).stdout) or [{}])[0]
                          .get("RootFS", {}).get("Layers") or [])
    except Exception:
        base_layers = 0
    if base_layers:
        plan_layers = base_layers + len(groups)
        log("基线 %s = %d 层，本次加 %d 层 → 共 %d 层（上限 128）"
            % (base, base_layers, len(groups), plan_layers))
        if plan_layers > 124:
            err("⚠️ 层数逼近上限（%d/128）：再叠几次就得**压平镜像**"
                "（docker export | docker import 生成单层基线），否则下次构建会报 "
                "max depth exceeded" % plan_layers)
    dockerfile = "\n".join(lines)
    with open(os.path.join(ctx, "Dockerfile"), "w", encoding="utf-8") as f:
        f.write(dockerfile)
    log("构建上下文：%s" % ctx)
    for c in copied:
        log("  COPY %s → %s" % (c, os.path.join(app_root, c)))
    log("  （按目录合并成 %d 条 COPY，避免撞 overlay2 的 128 层上限）" % len(groups))
    if not dry_run:
        sh(["docker", "build", "-t", tag, ctx])
        log("镜像构建完成：%s" % tag)
    else:
        log("--dry-run：跳过 docker build")
    return ctx, dockerfile


# =============================================================================
# 第 2 步：原样复刻 docker run 参数
# =============================================================================

def _ns_to_sec(ns):
    try:
        n = int(ns)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    return max(1, int(round(n / 1000000000.0)))


def build_run_args(ins, image, name):
    """从 docker inspect 的结果复刻出一套 docker run 参数（只换镜像 tag）。

    抄全的原因是踩过的坑：
    - 漏 `--health-cmd` → 容器永远 unhealthy（镜像自带的是 8080 那个错端口）
    - 漏 `--log-opt` → json-file 无上限，磁盘只剩 800M 的机器上是慢性自杀
    - 漏 CMD 覆盖 → dash 不支持 `wait -n`，容器起来就退出循环
    """
    cfg = ins.get("Config") or {}
    host = ins.get("HostConfig") or {}
    args = ["docker", "run", "-d", "--name", name]

    rp = host.get("RestartPolicy") or {}
    rname = rp.get("Name") or ""
    if rname and rname != "no":
        args += ["--restart", rname]
        if rp.get("MaximumRetryCount"):
            args += ["--restart-max-retries", str(rp["MaximumRetryCount"])]

    log_cfg = host.get("LogConfig") or {}
    ltype = log_cfg.get("Type") or ""
    if ltype and ltype != "json-file":
        args += ["--log-driver", ltype]
    for k, v in (log_cfg.get("Config") or {}).items():
        args += ["--log-opt", "%s=%s" % (k, v)]

    hc = cfg.get("Healthcheck") or {}
    test = hc.get("Test") or []
    if test and test[0] == "NONE":
        args += ["--no-healthcheck"]
    elif test:
        if test[0] == "CMD-SHELL" and len(test) > 1:
            args += ["--health-cmd", test[1]]
        elif test[0] == "CMD" and len(test) > 2:
            args += ["--health-cmd", " ".join(test[1:])]
        for key, flag in (("Interval", "--health-interval"),
                          ("Timeout", "--health-timeout"),
                          ("StartPeriod", "--health-start-period")):
            sec = _ns_to_sec(hc.get(key))
            if sec:
                args += [flag, "%ds" % sec]
        if hc.get("Retries"):
            args += ["--health-retries", str(hc["Retries"])]

    # 挂载：Binds + Mounts 都抄（Binds 覆盖绝大多数情况，Mounts 兜住 volume 类型）
    seen_targets = set()
    for b in host.get("Binds") or []:
        parts = b.split(":")
        if len(parts) >= 2:
            seen_targets.add(parts[1])
        args += ["-v", b]
    for m in host.get("Mounts") or []:
        if (m.get("Type") or "") not in ("bind", "volume"):
            continue
        target = m.get("Destination") or ""
        if not target or target in seen_targets:
            continue
        seen_targets.add(target)
        src = m.get("Source") or ""
        spec = "%s:%s" % (src, target)
        if m.get("ReadOnly"):
            spec += ":ro"
        args += ["-v", spec]

    # 必需挂载补齐：照抄旧容器参数会把"旧容器也漏了 config.yaml"这个缺陷一起
    # 复刻，所以这里断言关键挂载在位，缺了就补上（宿主源不存在时只告警不硬塞）。
    for src, dst, ro in REQUIRED_MOUNTS:
        if dst in seen_targets:
            continue
        if not os.path.exists(src):
            # 不能硬塞：宿主源不存在时 docker 会把它建成目录，容器里就是"半个文件"。
            # 这里跳过 + 报错，由上线后的 check_config_mount 判 blocker 拦下。
            err("⚠️ 必需挂载的宿主源不存在，本次先跳过：%s → %s"
                "（上线后会被判 blocker，请先把宿主 config.yaml 准备好）" % (src, dst))
            continue
        spec = "%s:%s" % (src, dst) + (":ro" if ro else "")
        args += ["-v", spec]
        seen_targets.add(dst)
        log("门禁补上了缺失的必需挂载：%s" % spec)

    for cport, binds in (host.get("PortBindings") or {}).items():
        for b in binds or []:
            hp = b.get("HostPort") or ""
            args += ["-p", ("%s:%s" % (hp, cport)) if hp else cport]

    for e in cfg.get("Env") or []:
        args += ["-e", e]

    if cfg.get("User"):
        args += ["-u", cfg["User"]]
    if cfg.get("WorkingDir"):
        args += ["-w", cfg["WorkingDir"]]

    nm = host.get("NetworkMode") or ""
    if nm and nm not in ("default", "bridge", "host", "none"):
        args += ["--network", nm]

    ep = cfg.get("Entrypoint")
    if ep:
        if isinstance(ep, list):
            args += ["--entrypoint", shlex.join([str(x) for x in ep])]
        else:
            args += ["--entrypoint", str(ep)]

    args.append(image)
    cmd = cfg.get("Cmd")
    if isinstance(cmd, list):
        args += [str(x) for x in cmd]
    elif cmd:
        args += shlex.split(str(cmd))
    return args


def docker_inspect(name):
    proc = sh(["docker", "inspect", name])
    data = json.loads(proc.stdout)
    if not data:
        raise RuntimeError("docker inspect %s 返回空" % name)
    return data[0]


# =============================================================================
# 第 3 步：等健康
# =============================================================================

def wait_healthy(name, timeout=DEFAULT_HEALTH_TIMEOUT, interval=3):
    """轮询容器健康状态，最多 timeout 秒。没有 healthcheck 就看 Running。"""
    deadline = time.time() + timeout
    last = "未知"
    while time.time() < deadline:
        ins = docker_inspect(name)
        state = ins.get("State") or {}
        health = (state.get("Health") or {}).get("Status") or ""
        if health:
            last = health
            if health == "healthy":
                log("容器健康：healthy")
                return health
            if health == "unhealthy":
                logs = sh(["docker", "logs", "--tail", "80", name], check=False)
                raise RuntimeError("新容器 unhealthy：\n%s\n%s"
                                   % ((logs.stdout or "")[-4000:], (logs.stderr or "")[-2000:]))
        else:
            if state.get("Running"):
                log("容器没有 healthcheck，按 Running 判定通过")
                return "running"
            last = "not running: %s" % (state.get("Status") or "?")
        time.sleep(interval)
    logs = sh(["docker", "logs", "--tail", "80", name], check=False)
    raise RuntimeError("等健康超时（%d 秒），最后状态 %s：\n%s"
                       % (timeout, last, (logs.stdout or "")[-4000:]))


# =============================================================================
# 第 4 步：跑自检
# =============================================================================

def fallback_selfcheck(container):
    """端点不可用时：在容器内直接跑 selfcheck.run_all。"""
    log("端点不可用，退化为容器内自检（docker exec）")
    proc = sh(["docker", "exec", "-i", container, "python", "-"], input_text=FALLBACK_CODE)
    out = (proc.stdout or "").strip()
    if not out:
        raise RuntimeError("容器内自检没有任何输出：\n%s" % ((proc.stderr or "")[-2000:]))
    # 容器里可能有别的日志行，取最后一行能解析成 JSON 的
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception as exc:
                raise RuntimeError("容器内自检输出不是合法 JSON：%s（%s）" % (line[:300], exc))
    raise RuntimeError("容器内自检输出里找不到 JSON：\n%s" % out[-2000:])


def call_selfcheck(endpoint, container):
    """优先打 `<endpoint>/api/selfcheck/run`，不行就退化到容器内跑。返回 (结果, 来源)。"""
    url = endpoint.rstrip("/") + "/api/selfcheck/run"
    req = urllib.request.Request(url, data=b"{}",
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            body = resp.read().decode("utf-8", "replace")
        return json.loads(body), "HTTP %s" % url
    except urllib.error.HTTPError as exc:
        code = exc.code
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        if code in (404, 405, 501):
            log("自检端点返回 HTTP %s（%s）→ 用容器内 fallback" % (code, detail))
            return fallback_selfcheck(container), "容器内 fallback（端点 HTTP %s）" % code
        raise RuntimeError("自检端点 HTTP %s：%s" % (code, detail))
    except Exception as exc:
        log("自检端点不可用（%s）→ 用容器内 fallback" % exc)
        return fallback_selfcheck(container), "容器内 fallback（%s）" % exc


def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_config_mount(container, src="/opt/stock-advisor-data/config.yaml",
                       dst="/opt/stock-advisor/config.yaml"):
    """校验容器里的 config.yaml 与宿主当前的是同一份（sha256 一致）。

    2026-12-16 事故：容器漏了 config.yaml 的 bind ⇒ 应用跑的是镜像层里的旧
    配置（LLM 档位指向已下线的模型 ⇒ 模拟盘全崩；对话改配置全部失效），
    而页面/日志都看不出异常 —— **纯静默失效，只能靠哈希比对发现**。
    返回 (ok, detail)；ok=False 时应视为 blocker（回滚，别让坏配置上线）。
    """
    try:
        if not os.path.exists(src):
            # 宿主没有这份配置 = 容器内必然是镜像层里的旧配置 ⇒ 直接判 blocker。
            return False, ("宿主 %s 不存在 —— 容器里只可能是镜像层里的旧 config.yaml"
                           "（对话改配置不生效、LLM 档位可能已下线）" % src)
        host = _sha256_file(src)
    except Exception as exc:
        return False, "宿主 %s 读不出来（%s）" % (src, exc)
    proc = sh(["docker", "exec", container, "sha256sum", dst], check=False)
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out:
        return False, ("容器内 %s 取不到 sha256（%s）—— 极可能没挂载 config.yaml"
                       % (dst, (proc.stderr or "").strip()[-200:]))
    inner = out.split()[0]
    if inner != host:
        return False, ("容器内 %s 与宿主 %s 不是同一份（sha256 %s vs %s）"
                       "—— 应用正在用旧配置：对话改配置不生效、LLM 档位可能已下线"
                       % (dst, src, inner[:12], host[:12]))
    return True, "容器内 %s 与宿主一致（sha256 %s）" % (dst, host[:12])


# =============================================================================
# 第 5 步：打印 & 落盘 & 回滚
# =============================================================================

ICON = {"ok": "✅", "warn": "⚠️", "fail": "❌", "na": "➖"}


def print_table(result, source):
    print("")
    print("=" * 78)
    print("上线自检结果（来源：%s）" % source)
    print("整体：%s   ok=%s warn=%s fail=%s na=%s"
          % (str(result.get("status")).upper(), result.get("ok"),
             result.get("warn"), result.get("fail"), result.get("na")))
    print("=" * 78)
    for r in result.get("results") or []:
        status = r.get("status") or "?"
        print("%s %-24s %s" % (ICON.get(status, "·"), r.get("name"), status.upper()))
        detail = str(r.get("detail") or "")
        if detail:
            print("    %s" % detail)
        if r.get("fix"):
            print("    → %s" % r.get("fix"))
    blockers = result.get("blockers") or []
    actions = result.get("actions") or []
    print("-" * 78)
    print("blockers（必须回滚）：%s" % ("、".join(blockers) if blockers else "无"))
    print("actions（需要人工处理）：%s" % ("、".join(actions) if actions else "无"))
    print("=" * 78)


def save_result(result, extra=None):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = "/tmp/deploy_gate_%s.json" % ts
    payload = dict(result)
    payload["_gate_meta"] = extra or {}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        log("自检结果已落盘：%s" % path)
    except Exception as exc:
        err("自检结果落盘失败（不影响部署判定）：%s" % exc)
        path = ""
    return path


def rollback(container, old_name, new_name):
    """把旧容器恢复成正式容器。**任何一步都要尽力做完，不能半途而废。**"""
    log("开始回滚：删除新容器 %s，把 %s 恢复成 %s" % (new_name, old_name, container))
    try:
        sh(["docker", "rm", "-f", new_name], check=False)
    except Exception as exc:
        err("回滚时删除新容器失败：%s" % exc)
    try:
        sh(["docker", "rename", old_name, container], check=False)
    except Exception as exc:
        err("回滚时改名失败：%s" % exc)
    try:
        sh(["docker", "start", container], check=False)
        log("回滚完成：%s 已恢复运行（镜像为旧版本）" % container)
    except Exception as exc:
        err("回滚时启动旧容器失败：%s" % exc)
        raise


# =============================================================================
# 主流程
# =============================================================================

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="部署门禁：叠层构建 → 复刻容器参数 → 上线自检 → 有 blocker 自动回滚")
    p.add_argument("--image", required=True, help="要构建/部署的镜像 tag，例如 stock-advisor:1.0.34")
    p.add_argument("--compose-from", required=True, dest="compose_from",
                   help="基线镜像（叠层的 FROM），例如 stock-advisor:1.0.33")
    p.add_argument("--files", required=True,
                   help="要打进镜像的文件，逗号分隔（相对当前目录）")
    p.add_argument("--endpoint", default=DEFAULT_ENDPOINT, help="自检接口地址")
    p.add_argument("--container", default=DEFAULT_CONTAINER, help="正式容器名")
    p.add_argument("--old-name", default=DEFAULT_OLD_NAME, help="旧容器保留时的名字")
    p.add_argument("--app-root", default=DEFAULT_APP_ROOT, help="镜像里应用代码的根目录")
    p.add_argument("--health-timeout", type=int, default=DEFAULT_HEALTH_TIMEOUT,
                   help="等健康的秒数上限")
    p.add_argument("--dry-run", action="store_true", help="只打印将执行的命令，不动容器")
    p.add_argument("--no-rollback", action="store_true", help="有 blocker 时也不回滚（只调试用）")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    files = [x.strip() for x in (args.files or "").split(",") if x.strip()]
    if not files:
        err("没有指定 --files")
        return 1
    missing = [f for f in RECOMMENDED_FILES
               if not any(os.path.basename(f) == os.path.basename(x) for x in files)]
    if missing:
        log("⚠️ 这次部署没带上 %s —— 2026-12-15 的半补丁事故就是这么来的" % "、".join(missing))
    if not any(os.path.basename(f) == "selfcheck.py" for f in files):
        log("⚠️ 没带上 selfcheck.py：容器内 fallback 自检会直接失败")

    old_renamed = False
    ctx = None
    try:
        ctx, dockerfile = build_image(args.image, args.compose_from, files,
                                      args.app_root, dry_run=args.dry_run)
        if args.dry_run:
            print(dockerfile)
        ins = docker_inspect(args.container)
        run_args = build_run_args(ins, args.image, args.container)
        log("新容器启动参数（从 %s 原样复刻，只换镜像 tag）：" % args.container)
        log("  %s" % " ".join(shlex.quote(a) for a in run_args))
        if args.dry_run:
            log("--dry-run：不执行 docker stop/rename/run")
            return 0

        # 旧容器改名保留（可回滚）
        old_exists = sh(["docker", "inspect", args.old_name], check=False).returncode == 0
        if old_exists:
            log("旧的 %s 已存在，先删掉" % args.old_name)
            sh(["docker", "rm", "-f", args.old_name], check=False)
        log("停旧容器并改名保留：%s → %s" % (args.container, args.old_name))
        sh(["docker", "stop", "-t", "30", args.container])
        sh(["docker", "rename", args.container, args.old_name])
        old_renamed = True

        log("起新容器：%s" % args.image)
        sh(run_args)
        wait_healthy(args.container, timeout=args.health_timeout)

        result, source = call_selfcheck(args.endpoint, args.container)

        # 配置一致性：容器里跑的 config.yaml 必须就是宿主当前那份。
        # 漏挂载 = 应用用旧配置（12-16 事故），页面完全看不出来 ⇒ 只能哈希比对。
        cfg_ok, cfg_detail = check_config_mount(args.container)
        if cfg_ok:
            log("配置挂载校验通过：%s" % cfg_detail)
        else:
            err("配置挂载校验失败：%s" % cfg_detail)
            result.setdefault("blockers", []).append("config_mount")
            result["fail"] = int(result.get("fail") or 0) + 1
            result["status"] = "fail"
            result.setdefault("results", []).append({
                "name": "config_mount", "status": "fail", "detail": cfg_detail,
                "fix": "重建容器时加 -v /opt/stock-advisor-data/config.yaml:"
                       "/opt/stock-advisor/config.yaml（门禁会自动补，"
                       "这里是兜底告警）"})
        print_table(result, source)
        save_result(result, extra={"image": args.image, "compose_from": args.compose_from,
                                   "files": files, "endpoint": args.endpoint,
                                   "source": source, "at": datetime.now().isoformat(timespec="seconds")})

        blockers = list(result.get("blockers") or [])
        actions = list(result.get("actions") or [])
        if blockers:
            err("自检有 blocker：%s —— 这次部署**不算成功**" % "、".join(blockers))
            if not args.no_rollback:
                rollback(args.container, args.old_name, args.container)
                err("已回滚到旧容器（%s 仍是旧镜像），请修完再发。" % args.container)
            return 1
        if actions:
            print("")
            print("!" * 78)
            print("! 需要人工处理（不影响部署成功，也**不需要回滚**）：%s" % "、".join(actions))
            for r in result.get("results") or []:
                if r.get("name") in actions:
                    print("!   %s：%s" % (r.get("name"), r.get("fix") or r.get("detail")))
            print("!" * 78)
            return 0
        log("自检全绿，部署成功（旧容器保留为 %s，可随时回滚）" % args.old_name)
        return 0
    except Exception as exc:
        err("部署失败：%s" % exc)
        if old_renamed and not args.no_rollback:
            try:
                rollback(args.container, args.old_name, args.container)
                err("已回滚：旧容器恢复运行。")
            except Exception as rb_exc:
                err("回滚也失败了（需要人工处理！）：%s" % rb_exc)
        return 1
    finally:
        if ctx and os.path.isdir(ctx) and not args.dry_run:
            shutil.rmtree(ctx, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
