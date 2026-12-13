# -*- coding: utf-8 -*-
"""仓库密钥扫描：提交前挡一道（配合 .git/hooks/pre-commit）。

为什么需要（2026-12-13 用户要求「token 这些机密的不能进仓库」）：
config.yaml / .env 已被 .gitignore 挡住，但**一次 git add -A**、或有人临时改了 ignore 规则，
就可能把真实 key 推进历史 —— 而**进了历史就撤不回来**（改历史会破坏别人的克隆，
已泄漏的 key 也会继续有效）。所以在**提交前**做一次机械检查。

判定原则：
- 默认扫**已跟踪文件**（git ls-files）；--staged 扫**这次要提交的内容**
  （读 index 里的 blob，不是工作区文件）；
- 命中就 exit 1，输出**掩码**（不回显完整密钥）；
- 占位/示例不算：空串、环境变量引用、compose 的 VAR 默认值、代码表达式、xxx、your_key…

跑法：
    cd stock-advisor && python scripts/check_secrets.py            # 全仓审计
    cd stock-advisor && python scripts/check_secrets.py --staged   # 提交前（pre-commit 用）
    cd stock-advisor && python scripts/check_secrets.py --self-test
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # 仓库根
SKIP_DIR = {"node_modules", ".venv", "__pycache__", ".git", "site-packages",
            "dist", "build", ".next"}

# ① 形如 sk-xxxxxxxxxxxxxxxx 的长串（OpenAI / MiniMax / Anthropic / 各类中转网关）
# 阈值定在 sk- + 15 位：真 key 都是 40+ 位；sk-xxx / sk-test 这类占位靠白名单滤掉
RE_SK = re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_\-]{14,}\b")
# ② 其它平台 token
RE_OTHER = re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_\-]{20,}"
                      r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9\-]{10,})\b")
# ③ URL 里内嵌的凭据 postgres://user:pass@host
RE_URL_CRED = re.compile(r"://[^/\s:@\"']{1,40}:([^@\s\"']{6,})@")
# ④ 密钥字段后面跟**字面量**
#    值只允许「字母数字 + / + = + _ + . + -」，且必须以字母数字开头 ——
#    这样 os.environ.get( / {q(...} / compose 的 VAR 默认值 / app.DB_CONF[...] 都不会被当成字面量。
RE_FIELD = re.compile(
    r"""(?ix)
    \b(api[_-]?key|apikey|access[_-]?key|secret[_-]?key|client[_-]?secret
       |auth[_-]?code|bearer[_-]?token|access[_-]?token|refresh[_-]?token
       |password|passwd|token|secret|private[_-]?key)
    \b\s*[:=]\s*["']?([A-Za-z0-9][A-Za-z0-9+/=_.-]{11,})
    """)
# ⑤ x-api-key: <字面量>
RE_HEADER = re.compile(r"""(?i)x-api-key["']?\s*:\s*["']?([A-Za-z0-9][A-Za-z0-9+/=_.-]{11,})["']?""")

PLACEHOLDER = re.compile(
    r"""(?ix)^(
        |x{3,}|\*+|\.\.\.|-+|none|null|true|false|0+
        |\$[a-z_][a-z0-9_]*|\{[a-z_].*\}|%[a-z_]+
        |<[^>]*>|test|dummy|fake|example|placeholder|sample|changeme|your[_-].*
        |yourkeyhere|redacted|masked|secret|token|password|passwd
        |sk[-_]?test.*|sk[-_]?fake.*|notset|unset|na|none
    )$""")
# 代码表达式/系统对象前缀（不是字面量）
CODE_PREFIX = ("os.", "sys.", "self.", "cls.", "config.", "conf.", "env.",
               "secrets.", "hashlib.", "uuid.", "base64.", "get(")

# 前缀/片段型白名单：值里包含就算占位
ALLOW_SUBSTR = (
    "sk-test", "sk-fake", "sk-dummy", "sk-2", "sk-1", "sk-xxx",
    "your-api-key", "your_api_key",
)
# 整值型白名单：**必须完全相等**才算占位
# （不能用「包含」—— 真实 key 里也可能出现 0123456789 这种连续数字）
ALLOW_EXACT = (
    "example", "placeholder", "xxxx", "0000", "1111", "abcdef",
    "0123456789", "changeme", "redacted", "masked", "notset", "unset",
)


def _is_placeholder(val: str) -> bool:
    v = (val or "").strip().strip("\"'")
    if not v:
        return True
    if PLACEHOLDER.match(v):
        return True
    low = v.lower()
    if any(a.lower() in low for a in ALLOW_SUBSTR):
        return True
    if low in ALLOW_EXACT:
        return True
    if low.startswith(CODE_PREFIX) or ".environ" in low or ".get" in low:
        return True
    return False


def _mask(val: str) -> str:
    v = val.strip()
    if len(v) <= 8:
        return v[:2] + "*" * 4
    return v[:4] + "*" * (len(v) - 8) + v[-4:]


def _run(cmd: list[str]) -> bytes:
    return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, timeout=180).stdout


def scan_text(text: str, path: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if len(line) > 4000:
            line = line[:4000]
        for m in RE_SK.finditer(line):
            if not _is_placeholder(m.group(0)):
                hits.append((f"{path}:{i}", "疑似 API key 字面量 " + _mask(m.group(0))))
        for m in RE_OTHER.finditer(line):
            hits.append((f"{path}:{i}", "疑似平台 token " + _mask(m.group(0))))
        for m in RE_URL_CRED.finditer(line):
            if not _is_placeholder(m.group(1)):
                hits.append((f"{path}:{i}", "URL 内嵌凭据 " + _mask(m.group(1))))
        for m in RE_HEADER.finditer(line):
            if not _is_placeholder(m.group(1)):
                hits.append((f"{path}:{i}", "x-api-key 字面量 " + _mask(m.group(1))))
        for m in RE_FIELD.finditer(line):
            if not _is_placeholder(m.group(2)):
                hits.append((f"{path}:{i}",
                             f"{m.group(1)} 字段的字面量 " + _mask(m.group(2))))
    return hits


def _scan_blobs(blobs: list[tuple[str, bytes]]) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for path, raw in blobs:
        if any(part in SKIP_DIR for part in Path(path).parts):
            continue
        if b"\x00" in raw[:8192]:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        hits.extend(scan_text(text, path))
    return hits


def scan_tracked() -> list[tuple[str, str]]:
    blobs: list[tuple[str, bytes]] = []
    for rel in _run(["git", "ls-files", "-z"]).decode("utf-8", "ignore").split("\0"):
        if not rel:
            continue
        p = ROOT / rel
        if not p.is_file():
            continue
        try:
            blobs.append((rel, p.read_bytes()))
        except Exception:
            continue
    return _scan_blobs(blobs)


def scan_staged() -> list[tuple[str, str]]:
    """扫**这次要提交的内容**（读 index 里的 blob，而不是工作区文件）。"""
    names = _run(["git", "diff", "--cached", "--name-only", "-z"]).decode("utf-8", "ignore")
    blobs: list[tuple[str, bytes]] = []
    for rel in [x for x in names.split("\0") if x]:
        raw = subprocess.run(["git", "show", ":" + rel], cwd=str(ROOT),
                              capture_output=True, timeout=60).stdout
        if raw:
            blobs.append((rel, raw))
    return _scan_blobs(blobs)


def self_test() -> int:
    # ⚠️ 样本一律**运行时拼出来**，源码里不留任何 key 形状的完整串。
    #    原因：扫描器自己也要入库，还会被 pre-commit 扫到 ——
    #    源码里写死哪怕一个同形状的假串，自己扫自己就会炸 → 提交永远过不去。
    #    这里只留碎片，运行时拼出来才是完整形状（值本身仍是假串，绝非真 key）。
    k1 = "sk-cp-" + "FAKEfake" * 4 + "123"
    k2 = "sk-Riby" + "FAKEfake" * 4 + "12"
    k3 = "sk-AbCdEf" + "0123456789" + "XYZ"
    pw1 = "Sup3r" + "SecretPwd" + "123"
    pw2 = "Passw0rd" + "Here"
    cases = [
        (f"x = '{k1}'", True, "真 key 形态要被抓"),
        (f'{{"api_key": "{k2}"}}', True, "网关 token 要被抓"),
        (f'password: "{pw1}"', True, "明文密码要被抓"),
        (f'"x-api-key": "{k3}"', True, "header 字面量要被抓"),
        (f'db = "postgres://u:{pw2}@10.0.0.1:5432/x"', True, "URL 内嵌凭据要被抓"),
        ('api_key: ""', False, "空值不算"),
        ('api_key: "sk-test"', False, "占位不算"),
        ('api_key: "your-api-key-here"', False, "示例值不算"),
        ('token = "xxxxxxxxxxxxxxxxxxxx"', False, "打码不算"),
        ('api_key = os.environ["LLM_API_KEY"]', False, "环境变量不算"),
        ('PASSWORD: ${WERSS_PASSWORD:-admin@123}', False, "compose 默认值不算"),
        ('secret=d9f4aa7e…fd5234', False, "文档里已打码的示例不算"),
        ('token = ++_counter_token;', False, "代码表达式不算"),
        ('password=app.DB_CONF["password"]', False, "取配置不算"),
    ]
    bad = 0
    for line, want, label in cases:
        got = bool(scan_text(line, "selftest"))
        ok = (got == want)
        print(("  ok  " if ok else "  FAIL") + ": " + label)
        if not ok:
            bad += 1
    print(f"自检：{len(cases) - bad}/{len(cases)} 通过")
    return 1 if bad else 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    staged = "--staged" in sys.argv
    hits = scan_staged() if staged else scan_tracked()
    scope = "本次提交内容" if staged else "已跟踪文件"
    if not hits:
        print(f"[secrets] {scope}里没有密钥字面量 ✅")
        return 0
    print(f"[secrets] {scope}里发现疑似密钥（已掩码）：")
    for where, what in hits[:50]:
        print("  -", where, "->", what)
    print(f"[secrets] 共 {len(hits)} 处。**先确认是不是占位**，是则加进 ALLOW_SUBSTR；")
    print("[secrets] 确认是真密钥 → 立刻去服务商后台吊销重发，别只删文件。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
