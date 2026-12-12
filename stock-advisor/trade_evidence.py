"""交易记录截图存证（2026-12-13 用户需求 id 8「交易记录挂截图存证」）。

背景
----
`sa_trades` 原来只有 `note VARCHAR(255)` 纯文字备注；网页「记一笔」和「交易流水」
弹窗都没有上传入口 → 用户在券商 App 截的「成交明细」存不进台账，只能手打数字。
本模块只管**截图文件本体**，不碰数据库（表结构在 app.py 的 DDL 里）。

分工
----
- 文件落盘在 `data/trade_evidence/`，数据库里**只存文件名**（`sa_trades.img_name`）。
  不把图片塞进 PG：base64 进库行会很丑，取出来还得再解一遍。
- 与聊天附件（`data/chat_uploads/`）**分开**：聊天附件是一次性的，
  交易存证是长期证据，得跟着交易记录一起被增删。

安全边界
--------
- 文件名白名单 `[A-Za-z0-9_.-]{1,160}` 且禁 `..`：名字会从前端/DB 回来，
  必须挡住路径穿越（否则 `/api/trades/evidence/../app.py` 就能读源码）。
- 扩展名白名单 + 文件头魔数校验 + 单文件大小上限：别把 exe/脚本当「截图」存进来。
- `image_path()` 只认**存证目录下的真实文件**，别的路径一律 None。
"""
from __future__ import annotations

import re
import shutil
import time
import uuid
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
EVIDENCE_DIR = BASE_DIR / "data" / "trade_evidence"

MAX_BYTES = 10 * 1024 * 1024          # 单张上限，与聊天上传一致
_IMG_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_NAME_RE = re.compile(r"[A-Za-z0-9_.\-]{1,160}")

MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

# 文件头魔数：扩展名能骗人，字节骗不了。截图只收真图片。
_MAGIC = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".webp": (b"RIFF",),
    ".bmp": (b"BM",),
}


def media_type(name: str) -> str:
    """按扩展名给 MIME；认不出来就当二进制流（绝不猜成 text/html）。"""
    return MIME.get(Path(name or "").suffix.lower(), "application/octet-stream")


def _norm_ext(ext: str) -> str:
    ext = (ext or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    return ext


def _looks_like_image(data: bytes, ext: str) -> bool:
    """按扩展名校验文件头。webp 还要看第 8~12 字节是不是 WEBP。"""
    heads = _MAGIC.get(ext)
    if not heads or not data:
        return False
    if not any(data.startswith(h) for h in heads):
        return False
    if ext == ".webp" and data[8:12] != b"WEBP":
        return False
    return True


def save_image(data: bytes, ext: str) -> str:
    """落盘一张截图，返回可放进 sa_trades.img_name 的文件名。

    格式/大小/文件头都在这里闸住；不合法就抛 ValueError（调用方转 422）。
    """
    ext = _norm_ext(ext)
    if ext not in _IMG_EXT:
        raise ValueError("不支持的图片格式（只收 png/jpg/jpeg/gif/webp/bmp）")
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError("空文件")
    if len(data) > MAX_BYTES:
        raise ValueError(f"图片超过 {MAX_BYTES // (1024 * 1024)} MB 上限")
    if not _looks_like_image(bytes(data), ext):
        raise ValueError("内容不是图片（文件头对不上扩展名）")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    name = f"t{int(time.time())}-{uuid.uuid4().hex[:8]}{ext}"
    (EVIDENCE_DIR / name).write_bytes(bytes(data))
    return name


def image_path(name: str) -> Path | None:
    """文件名白名单 → 绝对路径；不合法/不存在返回 None。"""
    if not name or not _NAME_RE.fullmatch(name) or ".." in name:
        return None
    p = EVIDENCE_DIR / name
    try:
        # 再确认落点确实在存证目录里（挡住符号链接等怪情况）
        if p.resolve().parent != EVIDENCE_DIR.resolve():
            return None
    except OSError:
        return None
    if not p.is_file():
        return None
    return p


def delete_image(name: str) -> bool:
    """删一张存证截图。文件本来就不在也算成功（幂等，便于清理路径统一调用）。"""
    p = image_path(name)
    if p is None:
        return False
    try:
        p.unlink()
        return True
    except OSError:
        return False


def copy_in(src) -> str:
    """把一个已在本地磁盘上的图片复制进存证目录（聊天附件 → 交易存证）。

    复制而不是软链/直接引用：存证文件要跟交易行同生共死，
    聊天附件目录随时可能被清理策略扫掉。
    """
    src = Path(src)
    if not src.is_file():
        raise ValueError("源文件不存在")
    ext = src.suffix.lower()
    if ext not in _IMG_EXT:
        raise ValueError("不支持的图片格式（只收 png/jpg/jpeg/gif/webp/bmp）")
    if src.stat().st_size > MAX_BYTES:
        raise ValueError(f"图片超过 {MAX_BYTES // (1024 * 1024)} MB 上限")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    name = f"t{int(time.time())}-{uuid.uuid4().hex[:8]}{ext}"
    shutil.copyfile(src, EVIDENCE_DIR / name)
    return name
