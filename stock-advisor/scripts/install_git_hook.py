# -*- coding: utf-8 -*-
"""把密钥扫描装成 git 的 pre-commit 钩子（.git/hooks 不入库，换机器要重装）。

用法：
    cd stock-advisor && python scripts/install_git_hook.py
    python scripts/install_git_hook.py --check     # 只看当前状态
    python scripts/install_git_hook.py --uninstall  # 卸掉

为什么要有这个（2026-12-13）：
.gitignore 挡得住「正常流程」，挡不住「一次 git add -A」或「有人临时改 ignore 规则」。
真实 key 一旦进了 git 历史就撤不回来，所以提交前机械拦一道最省事。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".git" / "hooks" / "pre-commit"
MARK = "scripts/check_secrets.py --staged"

HOOK_BODY = """#!/bin/sh
# 仓库密钥扫描（2026-12-13，用户要求「token 这些机密的不能进仓库」）
# 扫**这次要提交的内容**（index 里的 blob），发现疑似密钥就拦下提交。
repo_root=$(git rev-parse --show-toplevel) || exit 0
cd "$repo_root" || exit 0
if command -v python >/dev/null 2>&1; then
  python stock-advisor/scripts/check_secrets.py --staged || exit 1
elif command -v python3 >/dev/null 2>&1; then
  python3 stock-advisor/scripts/check_secrets.py --staged || exit 1
else
  echo "[secrets] 没找到 python/python3，本次跳过扫描（未拦提交）"
fi
exit 0
"""


def _installed() -> bool:
    try:
        return MARK in HOOK.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return False


def main() -> int:
    if "--check" in sys.argv:
        print("pre-commit 已装 ✅" if _installed() else "pre-commit 未安装")
        return 0
    if "--uninstall" in sys.argv:
        if not HOOK.exists():
            print("没有 pre-commit 钩子，无需卸载")
            return 0
        HOOK.write_text("", encoding="utf-8")
        print("已清空 pre-commit（想彻底删掉可手动删 .git/hooks/pre-commit）")
        return 0
    if not (ROOT / ".git").exists():
        print("不是 git 仓库，跳过")
        return 0
    HOOK.parent.mkdir(parents=True, exist_ok=True)
    if _installed():
        print("pre-commit 已经是密钥扫描钩子，无需重装")
        return 0
    HOOK.write_text(HOOK_BODY, encoding="utf-8", newline="\n")
    try:
        HOOK.chmod(0o755)
    except Exception:
        pass
    print("已安装 .git/hooks/pre-commit ✅（提交前自动扫密钥）")
    # 立刻证明它能用
    r = subprocess.run(["sh", str(HOOK)], cwd=str(ROOT), capture_output=True)
    print("自检输出:", (r.stdout.decode("utf-8", "ignore") or "").strip()[:200])
    print("hook exit =", r.returncode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
