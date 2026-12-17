"""微信入站图片取图链路离线测试（wx_media_test.py）。

**不联网**：CDN 下载用假的 requests.get 打桩；**不连库**：不 import app。
AES 往返用真 cryptography 加密 → 真解密，避免「用假的对假的」自欺欺人。

跑法：python wx_media_test.py
"""

import base64
import io
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import wx_media  # noqa: E402

PASS = 0
FAIL = 0


def ck(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ok  %s" % msg)
    else:
        FAIL += 1
        print("  FAIL %s" % msg)


def aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    """用 cryptography 真加密（Node 那边 createCipheriv 的等价物）。"""
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    padder = padding.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


# ---------------- ① 密钥解析（官方 parseAesKey） ----------------
print("① 密钥解析")
key16 = bytes(range(16))
ck(wx_media.parse_aes_key(base64.b64encode(key16).decode()) == key16,
   "base64(16 字节原始 key) → 原样")
hex32 = "0123456789abcdef0123456789abcdef"
ck(wx_media.parse_aes_key(base64.b64encode(hex32.encode()).decode())
   == bytes.fromhex(hex32),
   "base64(32 位十六进制字符) → hex 解一次")
nopad = base64.b64encode(key16).decode().rstrip("=")
ck(wx_media.parse_aes_key(nopad) == key16, "缺 padding 也能解（Node Buffer.from 容忍）")
for bad, why in [("", "空"), ("!!!!", "非法 base64"),
                  (base64.b64encode(b"short").decode(), "长度不对")]:
    try:
        wx_media.parse_aes_key(bad)
        ck(False, "%s 的 aes_key 应该报错" % why)
    except ValueError:
        ck(True, "%s 的 aes_key 报错（不猜）" % why)

# ---------------- ② AES-128-ECB + PKCS7 往返 ----------------
print("② 解密")
raw_png = b"\x89PNG\r\n\x1a\n" + b"hello-wechat-image" * 7
enc = aes_ecb_encrypt(raw_png, key16)
ck(len(enc) % 16 == 0 and len(enc) > len(raw_png), "密文按 16 字节对齐且带填充")
ck(wx_media.aes_ecb_decrypt(enc, key16) == raw_png, "真加密 → 真解密 往返一致")
try:
    wx_media.aes_ecb_decrypt(enc, bytes(16))
    ck(False, "错的 key 应该解失败")
except Exception:
    ck(True, "错的 key 解出乱码 → 报错（不返回垃圾）")
try:
    wx_media.aes_ecb_decrypt(enc, b"short")
    ck(False, "非 16 字节 key 应该报错")
except ValueError:
    ck(True, "非 16 字节 key 直接报错")

# ---------------- ③ 下载 URL（官方 cdn-url.js） ----------------
print("③ 下载 URL")
ck(wx_media.build_download_url({"full_url": "https://x/y.png"}) == "https://x/y.png",
   "full_url 优先")
u = wx_media.build_download_url({"encrypt_query_param": "a b&c=d"})
ck(u.startswith("https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param="),
   "没有 full_url 就按官方拼 /download?encrypted_query_param=")
ck("a%20b%26c%3Dd" in u, "参数做了 URL 编码")
ck(wx_media.build_download_url({}) == "", "两个都没有 → 空串")

# ---------------- ④ item 抽取 ----------------
print("④ item 抽取")
msg = {"item_list": [
    {"type": 1, "text_item": {"text": "看看这张"}},
    {"type": 2, "image_item": {"aeskey": key16.hex(), "media": {
        "encrypt_query_param": "p1", "aes_key": base64.b64encode(key16).decode()}}},
    {"type": 3, "voice_item": {}},
    {"type": 2, "image_item": {"media": {"full_url": "https://x/2.png"}}},
    "垃圾数据",
]}
imgs = wx_media.image_items(msg)
ck(len(imgs) == 2, "只挑 type=2 的图片 item（2 张）")
ck(imgs[0].get("aeskey") == key16.hex(), "image_item 内容原样取出")
ck(wx_media.image_items({}) == [] and wx_media.image_items({"item_list": None}) == [],
   "空消息不炸")

# ---------------- ⑤ 下载（假 CDN 打桩） ----------------
print("⑤ 下载")
FAKE = {"status": 200, "content": b""}
_real_get = None
try:
    import requests
    _real_get = requests.get

    def fake_get(url, timeout=None, **kw):
        class R:
            status_code = FAKE["status"]
            content = FAKE["content"]
        return R()
    requests.get = fake_get

    img = {"aeskey": key16.hex(), "media": {"encrypt_query_param": "p1"}}
    FAKE["content"] = aes_ecb_encrypt(raw_png, key16)
    ck(wx_media.download_image(img) == raw_png, "CDN 加密图 → 解出明文")

    FAKE["content"] = b"plain-bytes"
    img2 = {"media": {"encrypt_query_param": "p2"}}
    ck(wx_media.download_image(img2) == b"plain-bytes", "没有密钥 → 明文原样返回（官方同款）")

    FAKE["status"] = 500
    try:
        wx_media.download_image(img2)
        ck(False, "HTTP 500 应该报错")
    except RuntimeError:
        ck(True, "HTTP 500 报错，不静默返回坏数据")
    FAKE["status"] = 200

    try:
        wx_media.download_image({"media": {}})
        ck(False, "没有 url 应该报错")
    except ValueError:
        ck(True, "没有 url 报错")
finally:
    if _real_get is not None:
        requests.get = _real_get

# ---------------- ⑥ 落盘 ----------------
print("⑥ 落盘")
tmp = pathlib.Path(tempfile.mkdtemp(prefix="wxmedia_"))
_orig_dir = wx_media.MEDIA_DIR
wx_media.MEDIA_DIR = tmp
try:
    name = wx_media.save_image(raw_png, ".png")
    ck((tmp / name).is_file() and (tmp / name).read_bytes() == raw_png,
       "图片落到 MEDIA_DIR 且内容一致")
    ck(name.endswith(".png") and ".." not in name, "文件名安全")
    ck(wx_media.save_image(raw_png, "jpg").endswith(".png"),
       "字节优先于调用方给的扩展名（PNG 字节就是 .png）")
    ck(wx_media.save_image(raw_png, "exe").endswith(".png"),
       "非法扩展名兜底成 .png")
    # 微信发来的图绝大多数是 JPEG —— 扩展名必须跟字节一致，
    # 否则 trade_evidence 的魔数校验（按扩展名核对文件头）会拒收。
    jpeg = b"\xff\xd8\xff\xe1" + b"Exif" + b"\x00" * 20
    ck(wx_media.save_image(jpeg).endswith(".jpg"),
       "JPEG 字节存成 .jpg（不按调用方瞎给的 .png）")
    ck(wx_media.save_image(b"\x89PNG\r\n\x1a\n" + b"x" * 8).endswith(".png"),
       "PNG 字节存成 .png")
    ck(wx_media.save_image(b"GIF89a" + b"x" * 8).endswith(".gif"),
       "GIF 字节存成 .gif")
    ck(wx_media.save_image(b"RIFF" + b"\x00\x00\x00\x00WEBP" + b"x" * 8).endswith(".webp"),
       "WEBP 字节存成 .webp")
    ck(wx_media.save_image(b"BM" + b"x" * 8).endswith(".bmp"),
       "BMP 字节存成 .bmp")
    ck(wx_media.save_image(b"not-an-image").endswith(".png"),
       "认不出的字节兜底 .png（宁可后缀猜错也别丢图）")
    ck(wx_media.sniff_ext(jpeg) == ".jpg" and wx_media.sniff_ext(b"") == ".png",
       "sniff_ext 直接可用")
finally:
    wx_media.MEDIA_DIR = _orig_dir

# ---------------- ⑦ wx_inbound 接线 ----------------
print("⑦ wx_inbound 接线")
src = (ROOT / "wx_inbound.py").read_text(encoding="utf-8-sig")
ck("import wx_media" in src, "wx_inbound 引了 wx_media")
ck("def extract_images(" in src, "有 extract_images")
ck("_image_block(images)" in src, "poll_once 里用了图片块")
ck("wx_media.download_image(img)" in src, "走 wx_media.download_image 取图")
ck("web_chat.describe_image(" in src, "用视觉模型读图（复用网页端那套）")
ck("别编" in src or "绝不编" in src or "没能取到内容" in src,
   "取不到图时如实说（不编「我看到截图」）")

import wx_inbound  # noqa: E402
ck(len(wx_inbound.extract_images(msg)) == 2, "extract_images 行为正确")
ck(wx_inbound.extract_images({}) == [], "extract_images 空消息安全")

# _image_block：打桩下载与识别
_img_calls = {"dl": 0, "desc": 0}


def fake_dl(img, timeout=25):
    _img_calls["dl"] += 1
    return raw_png


def fake_save(data, ext=".png"):
    return "fake.png"


def fake_describe(data, conf=None, **kw):
    _img_calls["desc"] += 1
    return "这是一张红色方块截图", "MiniMax-M3.1-Flash"


_orig_dl, _orig_save = wx_media.download_image, wx_media.save_image
import web_chat  # noqa: E402
_orig_desc = web_chat.describe_image
try:
    wx_media.download_image = fake_dl
    wx_media.save_image = fake_save
    web_chat.describe_image = fake_describe
    block = wx_inbound._image_block([{"media": {}}])
    ck("视觉模型" in block and "MiniMax-M3.1-Flash" in block,
       "图片块里带视觉模型与识别内容")
    ck("可能看错" in block, "标注了「可能看错」（不当事实）")
    ck(_img_calls["dl"] == 1 and _img_calls["desc"] == 1, "确实下载 + 确实识别了")

    def boom(*a, **k):
        raise RuntimeError("CDN 挂了")
    wx_media.download_image = boom
    block2 = wx_inbound._image_block([{"media": {}}])
    ck("没能取到" in block2, "下载失败 → 如实说取不到")
    ck(wx_inbound._image_block([]) == "", "没有图片 → 空块")
finally:
    wx_media.download_image, wx_media.save_image = _orig_dl, _orig_save
    web_chat.describe_image = _orig_desc

# ---------------- ⑧ 依赖与话术 ----------------
print("⑧ 依赖与话术")
reqs = (ROOT / "requirements.txt").read_text(encoding="utf-8-sig")
ck("cryptography" in reqs, "requirements.txt 声明了 cryptography")
style = (ROOT / "wx_chat.py").read_text(encoding="utf-8-sig")
ck("仍只标记不解析" not in style, "bot 话术不再说「微信发图不解析」")
ck("读出内容" in style, "话术说清「微信发来的图会被读出内容」")
ck("不解析" not in style, "话术里没有「不解析」这种过期说法")

print()
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
