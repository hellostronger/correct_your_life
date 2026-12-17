# -*- coding: utf-8 -*-
"""全项目单测闸门：一条命令跑完 stock-advisor 下的所有离线测试。

为什么要有这个
--------------
用户 2026-12-16：上次推送把代码改坏，一天亏 1w。问题不是"没有测试"，
而是**测试散落在各个 *_test.py 里，没人跑、也没有统一出口** ——
推送时靠人肉回忆"这文件好像改过"，这正是事故的温床。

所以这里做三件事：
  1. **发现**：扫出全部 *_test.py（排除第三方目录）
  2. **分流**：会连库 / 会 import app 的测试**默认跳过**并说明原因
     —— 离线闸门绝不能碰生产库（AGENTS.md 纪律：import app 会起守护线程、
     连生产库，单测里 import app 是禁止的）
  3. **汇总**：逐文件 PASS/FAIL/SKIP + 耗时 + 断言数，任一失败退出码非 0
     —— 可以直接挂进 git pre-push hook，**推之前先过这道闸**

跑法：
    python stock-advisor/run_tests.py                # 全跑（默认跳过需连库的）
    python stock-advisor/run_tests.py --list         # 只列清单
    python stock-advisor/run_tests.py --only t_trading   # 只跑匹配的文件
    python stock-advisor/run_tests.py --with-db      # 连库测试也跑（需真库）
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# 第三方目录 / 其它子项目：一律不碰
SKIP_DIRS = {
    "xhs-mcp-temp", "MediaCrawler", "TradingAgents-astock", "nanobot",
    ".git", "__pycache__", "node_modules", ".venv", "venv",
}

# 需要真数据库的测试：默认跳过（离线闸门不许碰生产库）
DB_PAT = re.compile(r"db_test|_db.py$", re.I)

# 会 import app 的测试：import app 会起守护线程并连生产库 —— 默认跳过
IMPORT_APP_PAT = re.compile(r"^\s*(import app\b|from app\b)", re.M)

# 需要联网 / 外部服务的测试关键词
NET_PAT = re.compile(r"db_test|integration_test", re.I)


def discover(only: str = "") -> list[str]:
    """找出全部脚本式测试（*_test.py）。"""
    out = []
    for base, dirs, files in os.walk(HERE):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fn in sorted(files):
            if not fn.endswith("_test.py"):
                continue
            if fn.startswith("test_"):
                continue          # pytest 风格，另行处理
            p = os.path.join(base, fn)
            if only and only not in p:
                continue
            out.append(p)
    return sorted(out)


def classify(path: str) -> tuple[str, str]:
    """返回 (类别, 原因)。类别：run / skip-db / skip-app / skip-net"""
    try:
        src = open(path, encoding="utf-8-sig", errors="replace").read()
    except OSError as exc:
        return "skip-app", "读不了：%s" % exc
    if IMPORT_APP_PAT.search(src):
        return "skip-app", "import app（会连生产库/起守护线程）"
    if DB_PAT.search(path) or DB_PAT.search(src[:4000]):
        return "skip-db", "需要真数据库"
    if NET_PAT.search(path):
        return "skip-net", "需要外部服务"
    return "run", ""


def run_one(path: str, timeout: int) -> tuple[str, float, str]:
    t0 = time.time()
    try:
        p = subprocess.run([sys.executable, os.path.relpath(path, HERE)],
                           cwd=HERE, capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
        out = (p.stdout or "") + (p.stderr or "")
        code = p.returncode
    except subprocess.TimeoutExpired:
        return "TIMEOUT", time.time() - t0, "超过 %ds 未结束" % timeout
    except Exception as exc:                      # noqa: BLE001
        return "ERROR", time.time() - t0, str(exc)[:200]
    dt = time.time() - t0
    if code == 0:
        return "PASS", dt, out
    return "FAIL", dt, out


def count_asserts(text: str) -> str:
    m = re.findall(r"(\d+)\s*项断言", text)
    if m:
        return m[-1] + " 断言"
    m = re.findall(r"(\d+) passed", text)
    if m:
        return m[-1] + " passed"
    return ""


def tail(text: str, n: int = 18) -> str:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return "\n".join(lines[-n:])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑路径里含该子串的测试")
    ap.add_argument("--list", action="store_true", help="只列清单")
    ap.add_argument("--with-db", action="store_true", help="连库测试也跑")
    ap.add_argument("--timeout", type=int, default=300, help="单文件超时秒数")
    ap.add_argument("--verbose", action="store_true", help="失败时打印完整输出")
    args = ap.parse_args()

    files = discover(args.only)
    if not files:
        print("没找到测试文件")
        return 1

    plan = [(p,) + classify(p) for p in files]
    if args.list:
        print("共 %d 个脚本式测试：\n" % len(plan))
        for p, kind, why in plan:
            mark = {"run": "跑  ", "skip-db": "跳过", "skip-app": "跳过",
                    "skip-net": "跳过"}.get(kind, "跳过")
            print("  [%s] %-46s %s" % (mark, os.path.relpath(p, HERE), why))
        return 0

    passed = failed = skipped = 0
    fails = []
    t_all = time.time()
    print("=" * 68)
    print("全项目单测闸门  |  目录：%s" % HERE)
    print("=" * 68)
    for p, kind, why in plan:
        rel = os.path.relpath(p, HERE)
        if kind != "run":
            if args.with_db and kind == "skip-db":
                pass
            else:
                skipped += 1
                print("  SKIP  %-46s %s" % (rel, why))
                continue
        status, dt, out = run_one(p, args.timeout)
        extra = count_asserts(out)
        if status == "PASS":
            passed += 1
            print("  PASS  %-46s %6.1fs  %s" % (rel, dt, extra))
        else:
            failed += 1
            fails.append((rel, status, out))
            print("  %-4s  %-46s %6.1fs  %s" % (status, rel, dt, extra))

    print("-" * 68)
    for rel, status, out in fails:
        print("\n### %s %s" % (status, rel))
        print(out if args.verbose else tail(out))
    print("-" * 68)
    print("合计：PASS %d / FAIL %d / SKIP %d  用时 %.1fs"
          % (passed, failed, skipped, time.time() - t_all))
    if skipped:
        print("（SKIP 的都是需要真库/联网的测试，闸门默认不碰生产库；"
              "要跑加 --with-db）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
