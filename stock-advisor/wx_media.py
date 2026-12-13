"""微信入站图片：CDN 下载 + AES-128-ECB 解密（wx_media.py）。

抄官方 @tencent-weixin/openclaw-weixin@2.4.8 的实现：

  dist/src/media/media-download.js  图片 item 的取字段方式
  dist/src/cdn/pic-decrypt.js      下载 + 解密 + 密钥的两种编码
  dist/src/cdn/aes-ecb.js          AES-128-ECB（PKCS7 填充）
  dist/src/cdn/cdn-url.js          下载 URL 拼法
  dist/src/auth/accounts.js        CDN_BASE_URL

**为什么自己写**：官方那套是 Node/TS、跑在 openclaw 上；本项目是 Python +
nanobot（OpenAI 兼容、只收纯文本 user 消息），本来没有媒体下载代码。
协议是公开的，按官方实现逐字对齐即可，不用猜。

## 消息体长什么样

一条图片消息的 item（item_list 里 type=2 = MessageItemType.IMAGE）：

    {"type": 2,
     "image_item": {
        "aeskey": "<32 个十六进制字符>",
        "media": {
            "encrypt_query_param": "<CDN 加密参数>",
            "aes_key": "<base64>",
            "full_url": "<可选，直接可下的 URL>"
        }}}

## 密钥的两种编码（官方 parseAesKey）

    base64(16 字节原始 key)     → 图片走这个
    base64(32 个十六进制字符)   → 文件/语音/视频走这个 → 还要再 hex 解一次

图片另有 image_item.aeskey（十六进制字符串），官方先 hex→base64 再走同一解析。

## 解密

AES-128-ECB + PKCS7（Node 的 createDecipheriv 默认填充就是 PKCS7）。
"""

from __future__ import annotations

import base64
import binascii
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent
MEDIA_DIR = BASE_DIR / "data" / "wx_media"

CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"

ITEM_TYPE_IMAGE = 2          # MessageItemType.IMAGE
MAX_IMAGE_BYTES = 10 * 1024 * 1024
_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
# 文件名白名单（和 trade_evidence.py 同一套口径）：只允许字母数字下划线点横线，
# 不含路径分隔符 → 挡掉 ../ 穿越。
_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,160}$")


# ---------------- 依赖（cryptography） ----------------

def crypto_ready() -> bool:
    """cryptography 是否可用。不可用时**不炸**，由调用方如实说「取不到图」。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher  # noqa: F401
        return True
    except Exception:
        return False


# ---------------- 密钥解析（官方 parseAesKey） ----------------

def parse_aes_key(aes_key_b64: str) -> bytes:
    """base64 密钥 → 16 字节原始 key。

    两种编码（官方 pic-decrypt.js 的 parseAesKey）：
      1. base64 解出 16 字节 → 直接用（图片）
      2. base64 解出 32 个十六进制字符 → 再 hex 解一次（文件/语音/视频）

    都不是就抛错 —— **不猜**：猜错会解出一堆乱码，比失败更糟。
    """
    s = str(aes_key_b64 or "").strip()
    if not s:
        raise ValueError("aes_key 为空")
    try:
        raw = base64.b64decode(s + "=" * (-len(s) % 4))   # Node 的 Buffer.from 容忍缺 padding
    except (binascii.Error, ValueError) as exc:
        raise ValueError("aes_key 不是合法 base64: %s" % exc) from exc
    if len(raw) == 16:
        return raw
    if len(raw) == 32 and _HEX32_RE.match(raw.decode("ascii", "ignore")):
        return bytes.fromhex(raw.decode("ascii"))
    raise ValueError("aes_key 解出 %d 字节，既不是 16 字节原始 key 也不是 32 位十六进制" % len(raw))


def aes_ecb_decrypt(data: bytes, key: bytes) -> bytes:
    """AES-128-ECB + PKCS7 解密（官方 aes-ecb.js 的 decryptAesEcb）。"""
    if len(key) != 16:
        raise ValueError("AES-128 的 key 必须是 16 字节，收到 %d" % len(key))
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    plain = decryptor.update(data) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(plain) + unpadder.finalize()


# ---------------- 取字段（官方 media-download.js） ----------------

def image_items(msg: dict) -> list:
    """抽出消息里的图片 item（type=2），返回 image_item 字典列表。"""
    out = []
    for item in ((msg or {}).get("item_list") or []):
        if not isinstance(item, dict):
            continue
        try:
            itype = int(item.get("type") or 0)
        except (TypeError, ValueError):
            continue
        if itype != ITEM_TYPE_IMAGE:
            continue
        img = item.get("image_item")
        if isinstance(img, dict) and img:
            out.append(img)
    return out


def _aes_key_b64(img: dict, media: dict) -> str:
    """官方口径：image_item.aeskey（hex）优先，转成 base64 再走 parse_aes_key。"""
    aeskey = str((img or {}).get("aeskey") or "").strip()
    if aeskey:
        try:
            raw = bytes.fromhex(aeskey)
        except ValueError:
            raw = b""
        if len(raw) == 16:
            return base64.b64encode(raw).decode("ascii")
    return str((media or {}).get("aes_key") or "").strip()


def build_download_url(media: dict) -> str:
    """下载 URL：优先 full_url，否则按官方拼 /download?encrypted_query_param=..."""
    full = str((media or {}).get("full_url") or "").strip()
    if full:
        return full
    param = str((media or {}).get("encrypt_query_param") or "").strip()
    if not param:
        return ""
    return "%s/download?encrypted_query_param=%s" % (CDN_BASE_URL, quote(param, safe=""))


def download_image(img: dict, timeout: int = 25) -> bytes:
    """下载并解密一张图片，返回明文字节。失败抛异常（调用方如实上报）。"""
    import requests

    media = img.get("media") or {}
    url = build_download_url(media)
    if not url:
        raise ValueError("图片 item 里既没有 full_url 也没有 encrypt_query_param")
    key_b64 = _aes_key_b64(img, media)
    resp = requests.get(url, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError("CDN 下载 HTTP %s" % resp.status_code)
    data = resp.content
    if len(data) > MAX_IMAGE_BYTES:
        raise RuntimeError("图片 %d 字节，超过上限" % len(data))
    if not key_b64:
        return data                      # 没有密钥 = 明文 CDN（官方 downloadPlainCdnBuffer）
    return aes_ecb_decrypt(data, parse_aes_key(key_b64))


# ---------------- 取回已落盘的文件 ----------------

def image_path(name: str):
    """按文件名找回已落盘的微信入站图片；不合法/不存在返回 None。

    给 app 的存证领用接口用（把微信原件复制进存证目录）。
    """
    if not _NAME_RE.fullmatch(str(name or "")) or ".." in str(name or ""):
        return None
    p = MEDIA_DIR / str(name)
    return p if p.is_file() else None


# ---------------- 落盘 ----------------

# 文件头魔数 → 扩展名。微信发来的图**绝大多数是 JPEG**（还带 EXIF），
# 扩展名骗人、字节骗不了 —— 存成 .png 会让下游 trade_evidence 的魔数校验
# 直接拒收（它是按扩展名核对文件头的），挂存证时 422。
_MAGIC_EXT = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"RIFF", ".webp"),
    (b"BM", ".bmp"),
)


def sniff_ext(data: bytes) -> str:
    """按文件头猜扩展名；认不出来就给 .png（宁可后缀猜错也别丢图）。"""
    if not data:
        return ".png"
    for magic, ext in _MAGIC_EXT:
        if data.startswith(magic):
            if ext == ".webp" and data[8:12] != b"WEBP":
                continue
            return ext
    return ".png"


def save_image(data: bytes, ext: str = "") -> str:
    """存到 data/wx_media/，返回文件名。存证/聊天目录都别混：这是微信入站原件。

    扩展名**以字节为准**（sniff_ext）；调用方传的 ext 只在认不出格式时兜底。
    """
    ext = ("." + ext.lstrip(".")) if ext else ""
    ext = sniff_ext(data) if data else (ext or ".png")
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        ext = ".png"
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    name = "%d-%s%s" % (int(time.time()), uuid.uuid4().hex[:8], ext)
    (MEDIA_DIR / name).write_bytes(data)
    return name
