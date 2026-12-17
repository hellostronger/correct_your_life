# -*- coding: utf-8 -*-
"""把「全项目单测闸门」装成 git 的 pre-push 钩子。

为什么（2026-12-16，用户：上次推送把代码改坏，一天亏 1w）
-----------------------------------------------------
仓库里已经有 49 个 *_test.py，但**没有一个统一出口** —— 推送时靠人肉回忆
「这文件改过没有、对应测试跑了吗」，这正是事故温床。
本钩子把闸门接到 push 上：

    git push  ->  跑 stock-advisor/run_tests.py  ->  全绿才放行

三条设计（每条都有代价，不是白加的保险）：
  1. **只跑离线测试**：run_tests.py 默认跳过需真库/联网的 ——
     闸门绝不能碰生产库（AGENTS.md：import app 会起守护线程、连生产库）
  2. **失败即拦**，并列出失败的文件 —— 拦的是「测试没过」，不是「没写注释」
  3. **留逃生口**：SKIP_TEST_GATE=1 git push ... 可跳过 —— 闸门是保险丝不是手刹，
     线上救火时必须能手动放行；否则大家会直接把钩子删掉，那才是真没保护

用法：
    cd stock-advisor && python scripts/install_push_gate.py
    python scripts/install_push_gate.py --check       # 只看当前状态
    python scripts/install_push_gate.py --uninstall    # 卸掉

（.git/hooks 不入库，换机器要重装 —— 与 install_git_hook.py 同一约定）
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".git" / "hooks" / "pre-push"
MARK = "stock-advisor/run_tests.py"

HOOK_BODY = """#!/bin/sh
# Full-project test gate (2026-12-16).
# ASCII-only on purpose: this file is executed by sh, and non-ASCII bytes
# turn into mojibake in a Windows console (GBK vs UTF-8).
repo_root=$(git rev-parse --show-toplevel) || exit 0
cd "$repo_root" || exit 0

if [ "${SKIP_TEST_GATE:-}" = "1" ]; then
  echo "[test-gate] SKIP_TEST_GATE=1 - skipping the test gate"
  exit 0
fi

if ! command -v python >/dev/null 2>&1 && ! command -v python3 >/dev/null 2>&1; then
  echo "[test-gate] python not found - skipping (push NOT blocked)"
  exit 0
fi
if command -v python >/dev/null 2>&1; then PY=python; else PY=python3; fi

if [ ! -f stock-advisor/run_tests.py ]; then
  echo "[test-gate] stock-advisor/run_tests.py missing - skipping (push NOT blocked)"
  exit 0
fi

echo "[test-gate] running the full offline test suite before push (~35s)..."
if ! "$PY" stock-advisor/run_tests.py; then
  echo ""
  echo "[test-gate] FAILED - push blocked."
  echo "[test-gate] Fix the failing tests first. Emergency bypass:"
  echo "[test-gate]   SKIP_TEST_GATE=1 git push ..."
  exit 1
fi
echo "[test-gate] OK - all tests passed, push allowed"
exit 0
"""


def _installed() -> bool:
    try:
        return MARK in HOOK.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return False


def main() -> int:
    if "--check" in sys.argv:
        print("pre-push 闸门已装 OK" if _installed()
              else "pre-push 闸门未安装")
        return 0
    if "--uninstall" in sys.argv:
        if not HOOK.exists():
            print("没有 pre-push 钩子，无需卸载")
            return 0
        HOOK.write_text("", encoding="utf-8")
        print("已清空 pre-push（想彻底删掉可手动删 .git/hooks/pre-push）")
        return 0
    if not (ROOT / ".git").exists():
        print("不是 git 仓库，跳过")
        return 0
    HOOK.parent.mkdir(parents=True, exist_ok=True)
    HOOK.write_text(HOOK_BODY, encoding="utf-8", newline="\n")
    try:
        HOOK.chmod(0o755)
    except OSError:
        pass
    print("pre-push 单测闸门已装 OK ->", HOOK)
    print("（推之前会自动跑 stock-advisor/run_tests.py；"
          "急用 SKIP_TEST_GATE=1 git push ...）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
