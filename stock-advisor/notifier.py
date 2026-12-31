"""通知模块：微信推送（腾讯官方 iLink Bot）+ 邮件（SMTP），零成本。

微信通知走腾讯微信团队的官方 iLink Bot API（openclaw 的微信渠道插件
@tencent-weixin/openclaw-weixin 同款协议，腾讯官方维护）。个人微信没有
传统的 bot API，iLink Bot 是官方给 AI 助手/机器人开放的正规接入通道：

  1. 网页「通知」页点「扫码登录」→ 服务器调 ilink/bot/get_bot_qrcode
     生成二维码 → 用个人微信扫码（首次可能要输手机上显示的数字验证码）
  2. 确认后拿到 bot_token / ilink_bot_id / baseurl，存云库 sa_wx_ilink，
     并立刻调 ilink/bot/msg/notifystart 声明本客户端在线
  3. 之后调 send_wx() 推送到该微信（协议细节见 ilink_client.py）

收发模型（2026-10-22 复核修正）：服务端要求**活跃会话**，仅声明在线不够。
2026-09-30 曾实测「不声明在线 → sendmessage ret=-2 prepare failed」并据此刻
断言「不需要用户先发消息、context_token 非必要」；2026-10-22 复测推翻：
notifystart 返回 ret=0 之后 sendmessage 仍 ret=-2 prepare failed，且四种变体
（带/不带 context_token、channel_version=2.4.9、官方 openclaw-weixin
client_id 格式）无一例外；协议与官方插件 v2.4.9 逐字节对齐，官方源码也无
-2 的处理逻辑；同期入站长轮询健康但 msg_count 自绑定以来恒为 0（用户从未
给 bot 发过消息）。⇒ 除 notifystart 外，服务端还要求绑定后至少一次交互：
**用户在微信里给 bot 发一条任意消息**（入站轮询会自动缓存新鲜
context_token），出站即恢复。带旧 context_token 救不了 prepare failed。

邮件通知走 SMTP：填发送邮箱（+授权码）和接收邮箱即可，支持 QQ/163/Gmail 等。
QQ/163 需要在邮箱设置里开启 SMTP 并生成「授权码」（不是登录密码）。

## 路由 = 渠道开关 × 事件开关（两级与）

`notify(title, content, event=...)` 不再是「按启用渠道广播」，而是查
`notify_events.EVENTS` 这张登记表决定发哪些渠道：

    要发某事件 → 该事件的渠道开关为真 **且** 该渠道总开关为真

配置文件里对应：

    notify:
      wx:   {enabled: true}
      email:{enabled: true, ...}
      events:
        mp_article: {wx: true, email: false}    # 公众号新文章：只推微信

没在 yaml 里显式配过的事件，用 notify_events 登记的默认值兜底。**事件参数
省略时按「已启用的全部渠道」广播**（保留旧行为，供 /api/notify/send 和
`python notifier.py send` 这类人工/外部调用）。

各模块过去自己持有的 `mp.notify_new` / `x.notify_new` / `sector.alert_notify`
/ `volume.notify` 仍被读取，用于「这个事件要不要触发」的粗粒度判断，与本层
的正交开关可叠加（粗粒度关掉 = 连扫描都不做；这里关掉 = 只不发）。

iLink 凭据存云库 sa_wx_ilink 表（绑定关系持久化，不落配置文件）。

用法：
    python notifier.py                          # 打印配置
    python notifier.py test wx                  # 测微信
    python notifier.py test email               # 测邮件
    python notifier.py send "标题" "内容"        # 通用发送（供 Claude 定时任务调用）
"""

import base64
import json
import smtplib
import time
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path

import requests

import conf_util  # WRITE_LOCK：config.yaml 是读-改-写整文件，并发写会丢段
import ilink_client  # 腾讯 iLink Bot API 客户端（见该文件头部协议说明）
import news_fetcher  # 复用 load_config / _write_conf 的 config.yaml 读写
import notify_events

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.yaml"

# SMTP 常用服务商预设：不填 host/port 时按发件邮箱后缀推断
SMTP_PRESETS = {
    "qq.com":     ("smtp.qq.com", 465),
    "163.com":    ("smtp.163.com", 465),
    "126.com":    ("smtp.126.com", 465),
    "gmail.com":  ("smtp.gmail.com", 465),
    "outlook.com": ("smtp.office365.com", 587),
    "hotmail.com": ("smtp.office365.com", 587),
    "foxmail.com": ("smtp.qq.com", 465),
    "sina.com":   ("smtp.sina.com", 465),
    "sohu.com":   ("smtp.sohu.com", 465),
}

DEFAULT_NOTIFY_CONF = {
    "wx": {
        "enabled": False,
        # 历史积压超过多少分钟直接丢弃、不再补发（0 = 不丢弃，保持旧行为）。
        # 微信出站额度约 10 条/次用户消息：通道一断积压几十条，恢复后一次性
        # 补发会把额度吃光 ⇒ 当下最该收的新消息反而发不出去（2026-12-31 用户拍板）。
        "outbox_max_age_min": 15,
    },
    "email": {
        "smtp_host": "",       # 留空则按 from_addr 后缀推断
        "smtp_port": 0,        # 0 = 自动（465 SSL / 587 STARTTLS）
        "from_addr": "",       # 发件邮箱
        "auth_code": "",       # 授权码（QQ/163 等不是登录密码）
        "to_addr": "",         # 接收邮箱
        "enabled": False,
    },
}


def _default_events_conf() -> dict:
    """{事件: {渠道: bool}} 的默认值（来自 notify_events 登记表）。"""
    return {ev: notify_events.event_default(ev) for ev in notify_events.EVENTS}


DEFAULT_NOTIFY_CONF["events"] = _default_events_conf()


def load_notify_conf() -> dict:
    """读 config.yaml 的 notify 段，补齐默认值。

    渠道段（wx/email）与 events 矩阵分开处理：矩阵是**两层**的
    `events.<事件>.<渠道>`，只做逐事件补齐（用户在 yaml 里写一半也不会崩）。
    """
    text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
    conf = json.loads(json.dumps(DEFAULT_NOTIFY_CONF))  # deep copy
    if not text:
        return conf
    notify = {}
    try:
        import yaml
        data = yaml.safe_load(text) or {}
        # ⚠️ except 必须兜住所有异常，不能只兜 ImportError：config.yaml 一旦
        # 因为别的原因解析失败（手改坏了缩进），这里抛 ParserError 会让
        # **每一个**读通知配置的守护线程和页面都 500 —— 通知模块本来是
        # 「坏了也不该影响主流程」的，坏成这样反而成了故障源。降级成默认值。
        if isinstance(data, dict):
            notify = data.get("notify") or {}
    except Exception:
        notify = {}
    if not isinstance(notify, dict):
        notify = {}
    for section in ("wx", "email"):
        if isinstance(notify.get(section), dict):
            conf[section].update(notify[section])
    events = notify.get("events")
    if isinstance(events, dict):
        for ev, chans in events.items():
            if not isinstance(chans, dict):
                continue
            # 未登记的事件也接受（用户可能手工加），按 notify_events 的默认补齐
            target = conf["events"].setdefault(ev, notify_events.event_default(ev))
            for ch in notify_events.CHANNELS:
                if ch in chans:
                    target[ch] = bool(chans[ch])
    return conf


def _save_notify_conf_locked(conf: dict) -> None:
    """实际写盘（调用方需已持有 conf_util.WRITE_LOCK）。"""
    text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
    # ⚠️ 写之前必须确认**旧文件是能解析的**。整段替换是破坏性操作：一旦
    # config.yaml 因为别的原因坏了（手改少了缩进、某个脚本写坏），这里读到空
    # dict → 拿默认值整段盖回去 → 用户的 SMTP 授权码被默认值（空）覆盖且无法恢复。
    # 宁可拒绝写并报错，让用户去修 yaml。
    if text.strip():
        try:
            import yaml
            if not isinstance(yaml.safe_load(text), dict):
                raise ValueError("顶层不是映射")
        except Exception as exc:
            raise RuntimeError(
                f"config.yaml 解析失败（{exc}），已拒绝写入以免覆盖 notify 段里的"
                f"真实配置。请先修好 config.yaml 再试。") from exc
    CONFIG_FILE.write_text(_render_notify_checked(conf, text), encoding="utf-8")


def _render_notify_checked(conf: dict, text: str) -> str:
    """把新块替换进原文件文本，返回**已验证可被 YAML 解析**的整份内容。

    为什么要有这一步：`notify:` 段里同时塞着邮箱授权码、SMTP 参数和一张
    事件矩阵，是这个项目里最容易写出「缩进错位 / 同名键出现两次」的地方，
    而 config.yaml 一旦坏掉，**全项目所有配置一起失效**（守护线程读不到
    就静默停摆，页面报「未知键」）。写盘前先在内存里解析一遍，不合法就抛，
    磁盘上那份仍然是好��。
    """
    block = _render_notify_block(conf)
    lines = text.splitlines() if text else []
    start = None
    for i, line in enumerate(lines):
        if line.rstrip() == "notify:":
            start = i
            break
    if start is not None:
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j] and not lines[j][0].isspace() and not lines[j].startswith("#"):
                end = j
                break
        while start > 0 and lines[start - 1].startswith("#"):
            start -= 1
        lines[start:end] = block.splitlines()
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(block.splitlines())
    out = "\n".join(lines) + "\n"
    try:
        import yaml
        data = yaml.safe_load(out)
        if not isinstance(data, dict) or "notify" not in data:
            raise ValueError("渲染结果缺少 notify 段")
        got = (data["notify"] or {}).get("events")
        want = conf.get("events") or {}
        if not isinstance(got, dict):
            raise ValueError(f"events 不是映射（{type(got).__name__}）")
        # 比对**键集合**而不只是「是不是 dict」：缩进错位时 YAML 仍可能解析
        # 成功，只是把某个事件挪到了顶层去（实测 mp_article 就这样跑到了
        # 顶层，events 变成空 —— 只查 isinstance 完全发现不了）。
        if set(got) != set(want):
            raise ValueError(f"事件键集合对不上：多 {sorted(set(got) - set(want))}，"
                             f"少 {sorted(set(want) - set(got))}")
        for ev, chans in want.items():
            for ch in notify_events.CHANNELS:
                if bool(chans.get(ch)) != bool(got[ev].get(ch)):
                    raise ValueError(f"{ev}.{ch} 路由回读不一致")
    except Exception as exc:
        raise RuntimeError(f"notify 段渲染结果不合法（{exc}），已放弃写入") from exc
    return out


def save_notify_conf(conf: dict) -> None:
    """把 notify 段写回 config.yaml（保留文件里其余内容，含注释）。

    整段替换 = 读-改-写整文件，必须在 conf_util.WRITE_LOCK 内做，否则与 news
    段、调度段、事件矩阵的写操作互相丢段。锁由本函数自己取，调用方不要重复
    持有（threading.Lock 不可重入）。
    """
    with conf_util.WRITE_LOCK:
        _save_notify_conf_locked(conf)


def save_notify_events(events: dict) -> None:
    """只改事件矩阵，渠道段（wx/email/SMTP）原样保留。

    **刻意不用 conf_util.set_nested_key 逐键写**：那个函数是行级手术，往
    `notify` 段里新建 `events.<事件>.<渠道>` 这样的**三层**路径时，第一次调用
    插入 `events:` 空壳，第二次调用在其内部再插一层 —— 实测把 config.yaml
    写成了「同名键出现两次 + 缩进错位」，YAML 随即解析失败，**整个配置文件
    读不出来**（38 个事件要调 38 次，每次都失败）。

    整段重渲染是一次原子操作、只读写一遍文件，顺带把 38 次文件 I/O 降到 1 次
    （之前「只留微信」那个批量按钮 60 秒都没返回）。
    """
    def _do() -> None:
        conf = load_notify_conf()
        conf["events"] = events
        _save_notify_conf_locked(conf)
    with conf_util.WRITE_LOCK:
        _do()


def _yaml_scalar(value) -> str:
    """渲染一个 YAML 标量。空串必须写成 ''（裸空会让该行变成 null）。

    **交给 yaml.safe_dump 决定要不要加引号，不自己判断。** 手写规则一定会漏：
    最初漏了「以 `- ` 开头」这一类，于是 `from_addr: - dash` 被解析成序列，
    整个 config.yaml 从那一行开始报废（本人邮箱字段实测踩到）。
    safe_dump 的转义规则就是解析器的逆运算，没有漏的可能。
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    # 换行的值无法表示成「一行一个标量」的段内字段，硬塞会把后面整段顶到
    # 错误位置。直接拒绝（邮箱地址/主机名/授权码里出现换行本就是 bug）。
    if "\n" in s or "\r" in s:
        raise RuntimeError(f"notify 段不接受含换行的值：{s[:40]!r}")
    import yaml
    out = yaml.safe_dump(s, default_flow_style=True, allow_unicode=True, width=10 ** 6)
    # safe_dump 对**纯文本**标量（如「中文:冒号」）会在末尾补文档结束标记
    # `...`，直接用会把它写成新的一行，后面所有键的缩进就都错了。
    # 带引号的那种不带，所以只切这一种后缀。
    line = out.split("\n...\n", 1)[0].strip()
    return line or "''"


def _render_notify_block(conf: dict) -> str:
    wx, email = conf["wx"], conf["email"]
    events = conf.get("events") or {}
    # 已登记事件按登记表顺序在前，用户自建事件追加在后，保证 yaml 可读
    ordered = [ev for ev in notify_events.EVENTS if ev in events]
    ordered += [ev for ev in sorted(events) if ev not in notify_events.EVENTS]
    lines = [
        "# 通知配置（微信走腾讯官方 iLink Bot，凭据存云库；邮件走 SMTP）",
        "# 网页「🔔 通知」标签页可改：上面是渠道，下面 events 是「事件→渠道」矩阵。",
        "# 实际发送条件 = 渠道总开关 AND 该事件的该渠道开关（两级与）。",
        "# auth_code 是邮箱授权码，注意保管。",
        "notify:",
        "  wx:",
        f"    enabled: {str(bool(wx.get('enabled'))).lower()}",
        "  email:",
        f"    smtp_host: {_yaml_scalar(email.get('smtp_host', ''))}",
        f"    smtp_port: {int(email.get('smtp_port') or 0)}",
        f"    from_addr: {_yaml_scalar(email.get('from_addr', ''))}",
        f"    auth_code: {_yaml_scalar(email.get('auth_code', ''))}",
        f"    to_addr: {_yaml_scalar(email.get('to_addr', ''))}",
        f"    enabled: {str(bool(email.get('enabled'))).lower()}",
    ]
    if ordered:
        lines.append("  # 事件 → 渠道开关矩阵（网页可勾选；缺省项用 notify_events.py 的默认值）")
        lines.append("  events:")
        for ev in ordered:
            chans = events[ev] or {}
            meta = notify_events.EVENTS.get(ev)
            lines.append(f"    {ev}:")
            for ch in notify_events.CHANNELS:
                lines.append(f"      {ch}: {str(bool(chans.get(ch))).lower()}")
    return "\n".join(lines)


# ---------------- 微信（腾讯官方 iLink Bot API） ----------------

# 云库里的凭据 KV 表：bot_token / ilink_bot_id / baseurl / ilink_user_id
ILINK_FIELDS = ("bot_token", "ilink_bot_id", "baseurl", "ilink_user_id")


def _db_exec(sql: str, params: tuple = (), fetch: str | None = None):
    """云库短连接执行（库偶发不稳，调用方自行 try/except 兜底）。"""
    from app import get_conn
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        if fetch == "one":
            return cur.fetchone()
        if fetch == "all":
            return cur.fetchall()
        conn.commit()
    return None


def ilink_creds_ex() -> tuple[dict, str]:
    """从云库读已登录的 iLink 凭据；返回 ``(creds, err)``（F2，2026-10-16）。

    为什么拆出错误码：原来只返回 dict，把三种情况折叠成同一个 ``{}`` ——
    「库断连」被 send_wx 报成「尚未登录微信」，用户照着重扫了几次码，而真实
    原因是数据库连不上。三种组合：
      ("", {..bot_token..})           → 正常
      ("库里没有凭据（未绑定或已解绑）", {}) → 真·未登录
      ("读库失败: ...", {})            → 库不可用（与未绑定必须可区分）
    """
    try:
        rows = _db_exec(
            "SELECT field, value FROM sa_wx_ilink WHERE field = ANY(%s)",
            (list(ILINK_FIELDS),), fetch="all") or []
    except Exception as exc:
        return {}, f"读库失败: {type(exc).__name__}: {exc}"
    creds = {k: v for k, v in rows if v}
    if not (creds.get("bot_token") or "").strip():
        return creds, "库里没有凭据（未绑定或已解绑）"
    return creds, ""


def ilink_creds() -> dict:
    """兼容包装：只要有凭据的 creds（读库失败/未绑定都是 ``{}``）。

    新代码需要区分「库挂了」和「没绑定」时用 ``ilink_creds_ex()``。
    """
    return ilink_creds_ex()[0]


def ilink_creds_save(creds: dict) -> None:
    """确认登录成功后把凭据写进云库（UPSERT，字段级）。"""
    for field in ILINK_FIELDS:
        value = (creds.get(field) or "").strip()
        if not value:
            continue
        _db_exec(
            "INSERT INTO sa_wx_ilink (field, value) VALUES (%s, %s) "
            "ON CONFLICT (field) DO UPDATE SET value = EXCLUDED.value, "
            "updated_at = now()", (field, value))


def ensure_session(creds: dict | None = None) -> dict:
    """向 iLink 声明本客户端在线（notifystart），让出站推送具备会话基础。

    **每次绑定成功后、以及服务启动时都该调一次。** 没有这一步，iLink 侧不认为
    存在活跃客户端，出站 sendmessage 会一直 `ret=-2 prepare failed`，
    而真实原因（没声明在线）在任何一处报错里都看不到。

    抄自官方 @tencent-weixin/openclaw-weixin 2.4.9 的
    `src/channel.ts::startAccount` —— 它在启动 monitor 长轮询之前无条件调
    `notifyStart`，失败也只 warn 不阻塞。实测本机 ret=0。

    返回 {ok, ret, errmsg}。**不抛异常**：它是尽力而为的增强，失败不该
    阻断「已经登录成功」这个事实。
    """
    creds = creds or ilink_creds()
    token = (creds.get("bot_token") or "").strip()
    if not token:
        return {"ok": False, "error": "没有 bot_token，未登录"}
    base = (creds.get("baseurl") or "").strip() or ilink_client.BASE_URL
    try:
        resp = ilink_client.notify_start(token, base)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        print(f"[wx] notifystart 失败: {err}", flush=True)
        return {"ok": False, "error": err}
    ret = resp.get("ret")
    ok = ret in (None, 0)
    if not ok:
        print(f"[wx] notifystart ret={ret} errmsg={resp.get('errmsg')}", flush=True)
    return {"ok": ok, "ret": ret, "errmsg": resp.get("errmsg") or ""}


def ilink_creds_clear() -> int:
    """解绑：清空云库凭据与用户缓存。"""
    creds = ilink_creds()
    token = (creds.get("bot_token") or "").strip()
    if token:
        # 先告知服务端下线再清凭据：否则服务端仍认为这个 bot 在线，
        # 下一个绑定同一个微信号的实例要等它自己超时。
        try:
            ilink_client.notify_stop(token,
                                     (creds.get("baseurl") or "").strip()
                                     or ilink_client.BASE_URL)
        except Exception as exc:
            print(f"[wx] notifystop 失败（忽略）: {exc}", flush=True)
    n1 = _db_exec("DELETE FROM sa_wx_ilink")
    n2 = _db_exec("DELETE FROM sa_wx_users")
    return int(n1 or 0) + int(n2 or 0)


def create_login_qrcode() -> dict:
    """发起 iLink 扫码登录：生成二维码。

    返回 {qrcode, qrcode_png_b64, valid_seconds}：
    - qrcode 是后续 get_qrcode_status 轮询用的句柄（勿泄露给前端）
    - qrcode_png_b64 是二维码图片的 base64 PNG，前端 <img src="data:image/png;base64,...">
    """
    import qrcode
    resp = ilink_client.get_bot_qrcode()
    if resp.get("ret") not in (None, 0):
        raise RuntimeError(f"获取二维码失败: {resp.get('err_msg') or resp}")
    link = resp["qrcode_img_content"]          # 要编码成二维码的 URL
    img = qrcode.make(link)
    png = img.pil_image if hasattr(img, "pil_image") else img
    import io
    buf = io.BytesIO()
    png.save(buf, format="PNG")
    return {
        "qrcode": resp["qrcode"],
        "qrcode_png_b64": base64.b64encode(buf.getvalue()).decode(),
        "valid_seconds": 300,   # 官方登录会话 5 分钟 TTL，过期需重新生成
    }


def poll_login_status(qrcode: str, verify_code: str = "") -> dict:
    """长轮询一次扫码状态（服务端挂起约 35s；前端别频繁调，一次调用等它返回）。

    返回 {status, ...}：wait=还没扫 / scaned=已扫码验证中 /
    need_verifycode=要求输手机上的数字（前端收集后带 verify_code 再调） /
    expired=二维码过期需重新生成 / confirmed=成功（此时凭据已落库） /
    scaned_but_redirect=已扫码且要切 IDC（内部自动跟随，前端当 wait 处理）。
    """
    base_url = ilink_client.BASE_URL
    status = None
    # scaned_but_redirect：扫码确认的 IDC 重定向，后续轮询/请求换基址（官方同款处理）
    # 最多跟 3 次防循环
    for _ in range(3):
        status = ilink_client.get_qrcode_status(
            qrcode, verify_code=verify_code, base_url=base_url)
        if status.get("status") == "scaned_but_redirect" and status.get("redirect_host"):
            base_url = f"https://{status['redirect_host']}"
            verify_code = ""
            continue
        break
    st = status.get("status")
    if st == "confirmed":
        if not status.get("ilink_bot_id") or not status.get("bot_token"):
            return {"status": "error", "error": "服务器未返回完整凭据（bot_token/ilink_bot_id 缺失）"}
        saved = {
            "bot_token": status["bot_token"],
            "ilink_bot_id": status["ilink_bot_id"],
            "baseurl": status.get("baseurl") or base_url,
            "ilink_user_id": status.get("ilink_user_id") or "",
        }
        ilink_creds_save(saved)
        # 绑定成功即声明在线 —— 否则用户不主动发消息的话出站会一直
        # ret=-2 prepare failed。抄官方 channel.ts::startAccount 的 notifyStart。
        s = ensure_session(saved)
        return {"status": "confirmed", "bot_id": status["ilink_bot_id"],
                "session": s}
    out = {"status": st or "wait"}
    if st == "scaned_but_redirect":
        out["status"] = "wait"  # 前端无需感知 IDC 切换
    return out


def _context_token_for(user_id: str) -> str:
    """读某用户最近一次入站消息的 context_token（iLink 出站要回传它）。"""
    if not user_id:
        return ""
    try:
        row = _db_exec(
            "SELECT context_token FROM sa_wx_users WHERE ilink_user_id = %s",
            (user_id,), fetch="one")
        return (row[0] if row else "") or ""
    except Exception:
        return ""


def record_inbound_context(user_id: str, context_token: str) -> None:
    """收到该用户的入站消息时缓存 context_token（供之后主动推送用）。"""
    if not user_id or not context_token:
        return
    try:
        _db_exec(
            "INSERT INTO sa_wx_users (ilink_user_id, context_token) VALUES (%s, %s) "
            "ON CONFLICT (ilink_user_id) DO UPDATE SET context_token = EXCLUDED.context_token",
            (user_id, context_token))
    except Exception:
        pass


# ---------------- 出站会话状态（2026-12-06） ----------------
# `sendmessage ret=-2 prepare failed` = 服务端认为这个 bot 没有活跃会话。
# 实测（12-04 ~ 12-05 两天日志）：只有用户在微信里给 bot 发过消息之后才有一段
# 时间窗口能推送，窗口过了又全失败；单独调 notifystart 声明在线**救不回来**
# （12-05 14:36 notifystart ret=0 → 14:38 测试推送仍 prepare failed）。
#
# 所以这里不做无限重试（那只会把同一条失败刷满日志），只做两件事：
#   1. 失败时自动补一次 notifystart 再重试一次 —— 覆盖「进程重启后没声明在线」
#      这类真能自愈的情况，代价是一次廉价请求；
#   2. 把「会话断了、从什么时候开始、怎么恢复」记进状态并限频打提示，
#      页面/接口（/api/notify/wx/inbound 的 session 段）能直接看到。
_WX_HEAL_MIN_INTERVAL_S = 600       # 自动补 notifystart 的最小间隔
_WX_HINT_MIN_INTERVAL_S = 1800      # 「需要你发条消息」提示的最小间隔
_wx_session = {
    "last_ok_at": 0.0,
    "prepare_failed_since": 0.0,
    "last_prepare_failed_at": 0.0,
    "prepare_failed_count": 0,
    "last_heal_at": 0.0,
    "heal_attempts": 0,
    "last_hint_at": 0.0,
}


def _fmt_ts(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""


def wx_session_status() -> dict:
    """出站会话健康度。`session_expired=True` = 推送正在被服务端拒绝。"""
    s = dict(_wx_session)
    now = time.time()
    since = s["prepare_failed_since"]
    return {
        "session_expired": bool(since),
        "expired_for_s": int(now - since) if since else 0,
        "prepare_failed_since": _fmt_ts(since),
        "last_prepare_failed_at": _fmt_ts(s["last_prepare_failed_at"]),
        "prepare_failed_count": s["prepare_failed_count"],
        "last_ok_at": _fmt_ts(s["last_ok_at"]),
        "heal_attempts": s["heal_attempts"],
        "last_heal_at": _fmt_ts(s["last_heal_at"]),
        "recover": ("在微信里给 bot 发一条任意消息即可恢复推送（服务端要求绑定后有交互）。"
                    if since else ""),
    }


def _wx_note_ok() -> None:
    _wx_session.update(last_ok_at=time.time(), prepare_failed_since=0.0)


def _wx_note_prepare_failed() -> None:
    now = time.time()
    if not _wx_session["prepare_failed_since"]:
        _wx_session["prepare_failed_since"] = now
    _wx_session["last_prepare_failed_at"] = now
    _wx_session["prepare_failed_count"] += 1


def _wx_try_heal(creds: dict) -> bool:
    """prepare failed 后补一次 notifystart（限频）。返回是否**发起了**自愈。

    返回 False = 距上次自愈太近，这次不重试（避免每条推送都打一次 notifystart）。
    """
    now = time.time()
    if now - _wx_session["last_heal_at"] < _WX_HEAL_MIN_INTERVAL_S:
        return False
    _wx_session["last_heal_at"] = now
    _wx_session["heal_attempts"] += 1
    try:
        s = ensure_session(creds)
    except Exception as exc:                      # noqa: BLE001
        print(f"[wx] 会话自愈 notifystart 异常: {type(exc).__name__}: {exc}", flush=True)
        return True
    print(f"[wx] 会话自愈 notifystart ret={s.get('ret')} ok={s.get('ok')}", flush=True)
    return True


def _wx_log(title: str, out: dict) -> None:
    """send_wx 的**单一日志出口**：一次调用恰好一条，成功/失败格式统一（F3）。

    以前 send_wx 无论成败都不打日志（失败路径各打各的 print、又不全）——
    「微信里没收到消息」时日志里查不到任何痕迹，只能靠前端把响应拷回来。
    """
    if out.get("ok"):
        uids = ",".join(str(r.get("uid")) for r in (out.get("results") or [])
                        if r.get("ok") and r.get("uid"))
        print(f"[wx] 推送成功「{(title or '')[:40]}」收件人={uids or '-'}", flush=True)
    else:
        print(f"[wx] 推送失败「{(title or '')[:40]}」: "
              f"{out.get('error') or '未知错误'}", flush=True)
        if "prepare failed" in (out.get("error") or ""):
            now = time.time()
            if now - _wx_session["last_hint_at"] >= _WX_HINT_MIN_INTERVAL_S:
                _wx_session["last_hint_at"] = now
                print("[wx] 出站会话已断（prepare failed）：自动 notifystart 救不回来，"
                      "需要你在微信里给 bot 发一条任意消息才能恢复推送。", flush=True)


# ---------------- 出站前的「准备」动作（2026-12-26，对齐官方插件） ----------------
# 官方（@tencent-weixin/openclaw-weixin）发消息前是两步准备：
#   getconfig（取 typing_ticket / 让服务端重发 context_token）→ sendtyping（会话准备信号）
#   → 才 sendmessage。我们以前只有 notifystart + sendmessage，服务端认为「这个 bot
#   没有可用的会话上下文」→ ret=-2 prepare failed。
# ⚠️ sendtyping 端点是 ilink/bot/sendtyping（不是 ilink/bot/msg/sendtyping）。
_TYPING_TICKET_TTL_S = 1800        # typing_ticket 缓存 30 分钟（官方缓存 24 小时）
_typing_tickets: dict[str, tuple[str, float]] = {}


def _typing_ticket_for(creds: dict, uid: str, ctx: str) -> str:
    """取 typing_ticket（带缓存）。getconfig 失败返回空串（不阻断发送）。"""
    now = time.time()
    hit = _typing_tickets.get(uid)
    if hit and hit[0] and now - hit[1] < _TYPING_TICKET_TTL_S:
        return hit[0]
    try:
        resp = ilink_client.get_config(creds.get("bot_token") or "",
                                       creds.get("baseurl") or ilink_client.BASE_URL,
                                       uid, ctx)
    except Exception as exc:                      # noqa: BLE001
        print(f"[wx] getconfig 失败: {type(exc).__name__}: {exc}", flush=True)
        return ""
    ticket = str(resp.get("typing_ticket") or "")
    if ticket:
        _typing_tickets[uid] = (ticket, now)
    new_ctx = str(resp.get("context_token") or "")
    if new_ctx and new_ctx != ctx:
        # 服务端重新下发了 context_token → 存回去（比旧的有效）
        try:
            _db_exec("UPDATE sa_wx_users SET context_token = %s "
                     "WHERE ilink_user_id = %s", (new_ctx, uid))
        except Exception:
            pass
    return ticket


def _wx_prepare(creds: dict, uid: str, ctx: str) -> None:
    """官方出站流程：getconfig → sendtyping。失败不阻断发送（只是少一步准备）。"""
    ticket = _typing_ticket_for(creds, uid, ctx)
    if not ticket:
        return
    try:
        ilink_client.send_typing(creds.get("bot_token") or "",
                                 creds.get("baseurl") or ilink_client.BASE_URL,
                                 uid, ticket, 1)
    except Exception as exc:                      # noqa: BLE001
        print(f"[wx] sendtyping 失败: {type(exc).__name__}: {exc}", flush=True)


def _send_wx_once(creds: dict, uid: str, text: str, ctx: str) -> tuple[bool, str]:
    """单发一次：prepare → sendmessage。返回 (ok, err)。

    与 _send_wx_impl 分开：延迟队列补发要用它，且**不能再触发入队**（否则死循环）。
    """
    _wx_prepare(creds, uid, ctx)
    try:
        ilink_client.send_message(
            creds.get("bot_token") or "",
            creds.get("baseurl") or ilink_client.BASE_URL,
            uid, text, context_token=ctx)
        return True, ""
    except Exception as exc:                      # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _outbox_enqueue(uid: str, title: str, content: str, event: str = "") -> dict:
    """发不出去的消息**排进延迟队列**（官方同款：等用户下次说话时补发）。

    以前这里是直接丢 —— 日志里能看见「📰 公众号新文章」推送失败就没了，
    用户体感就是「机器人老断、老丢消息」。
    """
    try:
        import wx_outbox
        # 走 _db_exec（而不是直接 from app import get_conn）：
        # 单测可以打桩，不必 import app（闸门纪律：单测不许 import app）
        res = wx_outbox.enqueue(_db_exec, uid=uid, title=title,
                                content=content, event=event)
        if res.get("ok"):
            print("[wx] 已排入延迟队列（等会话恢复后补发）: #%s 「%s」"
                  % (res.get("id"), str(title or "")[:40]), flush=True)
        return res
    except Exception as exc:                      # noqa: BLE001
        print(f"[wx] 入队失败: {type(exc).__name__}: {exc}", flush=True)
        return {"ok": False, "error": str(exc)}


# ---------------- 延迟队列补发（2026-12-28 生产实测后改口径） ----------------
# 实测：iLink 的出站额度只在「用户刚发来消息」之后存在，约 10 条 / 几十秒。
# 旧实现的两个坏习惯：
#   1. 入站一收到消息就先把队列里 10 条补发出去 ⇒ 额度被吃光
#      ⇒ 机器人对那条消息的回复反而发不出去（当天 10 次回复失败）；
#   2. 通道断开时，5 分钟巡检每轮把 20 条全试一遍 ⇒ 当天 1726 次失败调用，
#      把通道长期锁在惩罚期里（用户再发消息也救不回来）。
# 现在：补发排在回复之后（见 wx_inbound.poll_once），**每轮最多 2 条**
# （把额度大头留给回复和真正紧急的推送，积压慢慢走），且**失败即停** ——
# 第一条发不出去就整轮收手，不再把剩下的全试一遍。
# 🔴 2026-12-30 用户拍板：「limit 改成 10000，轰炸就轰炸，必须发出来消息呀」。
# 背景：12-30 09:49（最后一次入站）之后 iLink 出站会话失效，45 条消息全卡在
# 延迟队列里 —— **其中包含 14:47 / 14:51 两条「🛑 止损 00136 中国儒意 卖 10 万股」**
# ⇒ 用户整天没收到任何建议、没执行止损。
# ⚠️ 「失败即停」的保护**保留**：第一条发不出去就整轮收手，绝不重演 12-28 的
# 「1726 次失败调用把通道锁进惩罚期」。
FLUSH_MAX_PER_ROUND = 10000
# 🔴 2026-12-31：积压洪水改由「历史积压直接丢弃」兜底（见 flush_wx_outbox 的
# max_age_min，默认 15 分钟）—— 出站额度稀缺，历史噪音不再补发；
# 这个上限只用来防「一次把额度灌爆」，不再承担「慢慢磨积压」的职责。


def _outbox_max_age_min() -> int:
    """历史积压丢弃阈值（分钟）：环境变量 > config.yaml > 默认。

    优先级：环境变量 WX_OUTBOX_MAX_AGE_MIN（应急闸门，改环境变量即可止血）
    > config.yaml 的 notify.wx.outbox_max_age_min（页面可改）> 默认 15 分钟。
    不 import app —— 闸门纪律：单测不许 import app。
    """
    import wx_outbox
    cfg_val = None
    try:
        cfg_val = (load_notify_conf().get("wx") or {}).get("outbox_max_age_min")
    except Exception:
        cfg_val = None
    return wx_outbox.stale_max_age_min(config_value=cfg_val)


def flush_wx_outbox(limit: int = 20, exec_sql=None,
                    max_send: int | None = None,
                    max_age_min: int | None = None) -> dict:
    """补发延迟队列里的消息。

    官方是在「收到用户入站消息」时补发（那时的 context_token 刚刷新，最容易成功）；
    我们另外每 5 分钟也扫一次（万一用户没说话、但服务端那边恢复了）。

    `exec_sql` 默认走 notifier._db_exec（形如 (sql, params, fetch)），
    **不直接拿 conn** —— 这样单测可以打桩，不必 import app（闸门纪律）。

    `max_send` 默认 FLUSH_MAX_PER_ROUND（每轮 2 条）—— 留额度给回复。

    🔴 2026-12-31 用户拍板：**历史积压消息直接丢弃，不再补发。**
    微信出站额度约 10 条/次用户消息；通道一断就积压几十条，通道一恢复
    一次性全补发 ⇒ 额度被历史噪音吃光 ⇒ 当下最该收的新消息反而发不出去
    （12-31 实测：10:29 收到的全是 09:48 / 09:58 / 09:59 的三条历史补发）。
    口径：入队超过 `max_age_min` 分钟（默认 15，来自 notify.wx.outbox_max_age_min，
    0 = 不丢弃）的待发消息直接置为 dropped，不再占用出站额度。
    """
    try:
        import wx_outbox
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    db = exec_sql or _db_exec
    creds, _cerr = ilink_creds_ex()
    if not creds.get("bot_token"):
        return {"ok": False, "error": "尚未登录微信"}
    cap = FLUSH_MAX_PER_ROUND if max_send is None else max(1, int(max_send))
    # 历史积压阈值（分钟）。0 = 不丢弃（回到旧行为）。
    age_limit = (_outbox_max_age_min() if max_age_min is None
                 else max(0, int(max_age_min or 0)))
    sent = failed = expired = skipped = dropped = 0
    try:
        expired = wx_outbox.expire_due(db)
        # 🔴 2026-12-31 用户拍板：**先丢历史积压，再谈补发**。
        # 微信出站额度约 10 条/次用户消息；历史噪音补发出去就把额度吃光 ⇒
        # 当下最该收的新消息反而发不出去（12-31 实测：10:29 收到的全是
        # 09:48 / 09:58 / 09:59 的三条历史补发）。
        dropped = wx_outbox.drop_stale(db, max_age_min=age_limit)
        rows = wx_outbox.pending(db, limit=limit)
        for idx, row in enumerate(rows):
            if wx_outbox.is_expired(row):
                continue
            if wx_outbox.is_stale(row, max_age_min=age_limit):
                # 双保险：drop_stale 没捞到的陈旧消息，这里也不发
                if wx_outbox.mark_dropped(
                        db, row.get("id"),
                        "历史积压（超过 %d 分钟）丢弃" % age_limit):
                    dropped += 1
                continue
            if sent + failed >= cap:
                skipped += 1
                continue
            uid = row.get("uid") or ""
            text = str(row.get("title") or "")
            if row.get("content"):
                text = text + "\n\n" + str(row.get("content"))
            # **补发必须标原定时间**：晚到的「🔔 价格到了」不带时间戳，
            # 用户会以为刚刚才触发 —— 那时价格早就不是那个价了（可能已错过买点）。
            prefix = wx_outbox.delivery_prefix(row)
            if prefix:
                text = prefix + text
            ok, err = _send_wx_once(creds, uid, text, _context_token_for(uid))
            try:
                if ok:
                    wx_outbox.mark_sent(db, row.get("id"))
                else:
                    wx_outbox.mark_failed(db, row.get("id"), err)
            except Exception:
                pass
            if ok:
                sent += 1
            else:
                failed += 1
                # 失败即停：第一条发不出去 = 通道还没恢复，这轮剩下的别再试了
                # （继续试只会把失败调用刷上去，把通道锁得更久）
                skipped += sum(1 for r in rows[idx + 1:]
                               if not wx_outbox.is_expired(r))
                break
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    if sent or failed or expired or skipped or dropped:
        print("[wx] 延迟队列补发: 成功 %d / 仍失败 %d / 过期 %d / 丢弃积压 %d / 本轮未试 %d"
              % (sent, failed, expired, dropped, skipped), flush=True)
    return {"ok": True, "sent": sent, "failed": failed, "expired": expired,
            "dropped": dropped, "skipped": skipped}


def _send_wx_impl(title: str, content: str, conf: dict | None = None,
                  event: str = "") -> dict:
    """send_wx 的实现体：只算结果，**不打任何日志**（日志统一在 send_wx 出口）。"""
    creds, cerr = ilink_creds_ex()
    if not creds.get("bot_token"):
        if cerr.startswith("读库失败"):
            return {"ok": False, "channel": "wx",
                    "error": f"读取微信凭据失败（数据库不可用）：{cerr}"}
        return {"ok": False, "channel": "wx",
                "error": "尚未登录微信，请先在「通知」页扫码登录"}
    users_err = ""
    try:
        rows = _db_exec(
            "SELECT ilink_user_id FROM sa_wx_users ORDER BY bound_at",
            fetch="all") or []
    except Exception as exc:
        rows = []
        users_err = f"{type(exc).__name__}: {exc}"
    recips = [r[0] for r in rows if r[0]]
    fallback = False
    if not recips and creds.get("ilink_user_id"):
        recips = [creds["ilink_user_id"]]
        fallback = True
    if not recips:
        if users_err:
            return {"ok": False, "channel": "wx",
                    "error": f"读取微信收件人失败（数据库不可用）：{users_err}"}
        return {"ok": False, "channel": "wx",
                "error": "没有可推送的收件人：扫码登录返回里没有 ilink_user_id，"
                         "请重新扫码绑定"}
    text = f"{title}\n\n{content}" if content else title
    results, ok_any = [], False
    for uid in recips:
        err = ""
        ctx = _context_token_for(uid)
        for attempt in (1, 2):
            ok, err = _send_wx_once(creds, uid, text, ctx)
            if ok:
                err = ""
                break
            # 第一次失败且是「没活跃会话」→ 补一次 notifystart 再试一次。
            # 限频：两次自愈间隔 < _WX_HEAL_MIN_INTERVAL_S 时不重试。
            if attempt == 1 and "prepare failed" in err and _wx_try_heal(creds):
                continue
            break
        if not err:
            results.append({"uid": uid, "ok": True})
            ok_any = True
            _wx_note_ok()
        else:
            if "prepare failed" in err:
                _wx_note_prepare_failed()
                # **别丢**：排进延迟队列，等用户下次说话（服务端恢复出站资格）后补发
                q = _outbox_enqueue(uid, title, content, event)
                if q.get("ok"):
                    results.append({"uid": uid, "ok": False, "error": err,
                                    "queued": True, "outbox_id": q.get("id")})
                    continue
            results.append({"uid": uid, "ok": False, "error": err})
    out = {"ok": ok_any, "channel": "wx", "results": results}
    if not ok_any:
        first = next((r["error"] for r in results if r.get("error")), "未知错误")
        out["error"] = first
        # 把"为什么"说清楚。ret=-2 prepare failed 在 iLink 侧的含义是
        # 「这个 bot 客户端没有活跃会话」—— 绝大多数情况是没调 notifystart
        # （服务重启后没人重新声明在线），而不是消息内容有问题。
        if "prepare failed" in first:
            out["hint"] = ("iLink 返回 prepare failed：服务端收回了这个 bot 的出站资格"
                           "（用户太久没在微信里说话）。消息**没有丢**，已排入延迟队列 —— "
                           "你在微信里给 bot 发一条任意消息，系统会自动补发。")
        elif fallback:
            out["hint"] = ("收件人是绑定者兜底（没收到过入站消息）。"
                           "在微信里给 bot 发一条后会记下 context_token，更稳。")
    return out


def send_wx(title: str, content: str, conf: dict | None = None,
           event: str = "") -> dict:
    """推送到已绑定的微信（iLink Bot）。content 纯文本（微信不支持 Markdown 渲染）。

    收件人优先级：
      1. `sa_wx_users` 里给 bot 发过消息的用户（有 context_token，出站最稳）
      2. 绑定者本人的 `ilink_user_id`（**兜底即可**：2026-09-30 实测，
         没有 context_token 也能送达，前提是 notifystart 已声明过在线）

    全失败时**必须带顶层 `error`**：原来只把错误塞在 results[] 里，
    而 `/api/notify/test` 只读顶层 error，于是对外只显示「发送失败」，
    把 `sendmessage ret=-2 errmsg=prepare failed` 整个吞掉 ——
    2026-09-30 排查这个问题时在这上面白绕了很久。

    日志：实现体 `_send_wx_impl` 不打日志，这里经 `_wx_log` **恰好打一条**
    （成功/失败统一格式，F3）。
    """
    out = _send_wx_impl(title, content, conf, event)
    _wx_log(title, out)
    return out


# ---------------- 邮件（SMTP） ----------------

def _smtp_params(email_conf: dict) -> tuple[str, int]:
    """推断 SMTP host/port：显式配置优先，否则按发件邮箱后缀查预设表。"""
    host = (email_conf.get("smtp_host") or "").strip()
    port = int(email_conf.get("smtp_port") or 0)
    from_addr = (email_conf.get("from_addr") or "").strip()
    if not host:
        domain = from_addr.rsplit("@", 1)[-1].lower() if "@" in from_addr else ""
        host, port = SMTP_PRESETS.get(domain, ("", 0))
    if not host:
        raise RuntimeError(f"无法推断 {from_addr} 的 SMTP 服务器，请填写 smtp_host")
    if not port:
        port = 465
    return host, port


def send_email(subject: str, body: str, conf: dict | None = None,
               html: bool = False) -> dict:
    """发邮件到配置的接收邮箱。auth_code 是授权码，不是邮箱登录密码。"""
    conf = conf or load_notify_conf()
    email = conf.get("email") or {}
    from_addr = (email.get("from_addr") or "").strip()
    to_addr = (email.get("to_addr") or "").strip()
    auth_code = (email.get("auth_code") or "").strip()
    if not (from_addr and to_addr and auth_code):
        missing = [k for k, v in (("from_addr", from_addr), ("to_addr", to_addr),
                                  ("auth_code", auth_code)) if not v]
        return {"ok": False, "channel": "email", "error": f"邮件配置缺字段: {', '.join(missing)}"}
    try:
        host, port = _smtp_params(email)
    except RuntimeError as exc:
        return {"ok": False, "channel": "email", "error": str(exc)}

    subtype = "html" if html else "plain"
    msg = MIMEMultipart()
    msg.attach(MIMEText(body, subtype, "utf-8"))
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr(("Stock Advisor", from_addr))
    msg["To"] = to_addr

    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=20)
        else:  # 587 等走 STARTTLS
            server = smtplib.SMTP(host, port, timeout=20)
            server.starttls()
        with server:
            server.login(from_addr, auth_code)
            server.sendmail(from_addr, [to_addr], msg.as_string())
        return {"ok": True, "channel": "email", "to": to_addr}
    except smtplib.SMTPAuthenticationError:
        return {"ok": False, "channel": "email",
                "error": "SMTP 认证失败：请确认用的是授权码而非登录密码（QQ/163 在邮箱设置里开启 SMTP 生成）"}
    except Exception as exc:
        return {"ok": False, "channel": "email", "error": f"{type(exc).__name__}: {exc}"}


# ---------------- 通用发送 ----------------

def resolve_channels(event: str | None = None, conf: dict | None = None,
                     channels: list[str] | None = None) -> list[str]:
    """算出这次通知该走哪些渠道。

    规则（从松到紧，后一条覆盖前一条）：
      1. 渠道总开关开着哪些 → 候选集
      2. 传了 event → 与该事件在 events 矩阵里打开的渠道取交集
      3. 传了 channels → 再与它取交集（`/api/notify/send` 的手动指定）

    event=None 时不查矩阵（按候选集广播），保留旧的通用入口行为。
    交集为空**不**回退到全渠道 —— 交集为空正是「用户明确关掉了这个渠道」，
    回退会让页面上刚点的关闭开关完全失效。
    """
    conf = conf or load_notify_conf()
    enabled = [ch for ch in notify_events.CHANNELS
               if (conf.get(ch) or {}).get("enabled")]
    if event:
        ev = (conf.get("events") or {}).get(event) or notify_events.event_default(event)
        allowed = [ch for ch in notify_events.CHANNELS if ev.get(ch)]
        enabled = [ch for ch in enabled if ch in allowed]
    if channels:
        enabled = [ch for ch in enabled if ch in channels]
    return enabled


def event_enabled(event: str, conf: dict | None = None) -> bool:
    """该事件至少有一个可用渠道（用来让调用方跳过昂贵的组装/扫描）。"""
    return bool(resolve_channels(event, conf))


# 2026-12-05：replica 只读实例抑制一切外发（推送是双跑最明显的副作用——
# 两个实例同时跑，盘前简报/盘后复盘/止盈信号会各推一份）。app 启动时按
# config.yaml instance.role=replica 置 True。
SUPPRESS = False


def notify(title: str, content: str = "", conf: dict | None = None,
           channels: list[str] | None = None, event: str | None = None) -> dict:
    """发一条通知。

    event 传了就按 events 矩阵决定渠道（见 resolve_channels）；不传则按已启用的
    全部渠道广播（`POST /api/notify/send` 与 `python notifier.py send` 用这条）。

    各渠道独立成败，互不影响；没有可用渠道时 sent=False，reason 说明是
    「渠道总开关没开」还是「该事件的渠道都被关了」—— 排查时这两种要分得清。
    """
    if SUPPRESS:
        # replica 实例：只读不外发（reason 写清楚，别让用户以为是渠道没开）
        return {"sent": False, "reason": "replica 只读实例不发送通知",
                "title": title}
    conf = conf or load_notify_conf()
    enabled = resolve_channels(event, conf, channels)
    if not enabled:
        if event:
            matrix = (conf.get("events") or {}).get(event) or notify_events.event_default(event)
            turned_off = [ch for ch in notify_events.CHANNELS
                          if not (conf.get(ch) or {}).get("enabled")]
            reason = (f"事件「{event}」在 notify.events 里打开的渠道"
                      f"（{', '.join(ch for ch in notify_events.CHANNELS if matrix.get(ch)) or '无'}）"
                      f"与已启用渠道（{', '.join(turned_off) or '无'}）没有交集")
        else:
            reason = "未启用任何通知渠道（config.yaml notify 段）"
        return {"sent": False, "event": event, "reason": reason, "results": []}
    results = []
    for ch in enabled:
        fn = send_wx if ch == "wx" else send_email
        try:
            if ch == "wx":
                # 带 event 下去：出站失败入延迟队列时，队列里能看出是哪类消息
                results.append(fn(title, content or title, conf, event=event))
            else:
                results.append(fn(title, content or title, conf))
        except Exception as exc:
            results.append({"ok": False, "channel": ch,
                            "error": f"{type(exc).__name__}: {exc}"})
    return {"sent": any(r.get("ok") for r in results), "event": event,
            "channels": enabled, "results": results}


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if args[:1] == ["test"] and args[1:2]:
        channel = args[1]
        res = send_wx("Stock Advisor 测试", "微信通知配置成功 ✓\n收到此消息说明绑定生效。") \
            if channel == "wx" else \
            send_email("Stock Advisor 测试", "邮件通知配置成功 ✓\n收到此邮件说明 SMTP 配置正确。")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args[:1] == ["send"]:
        print(json.dumps(notify(args[1], args[2] if len(args) > 2 else ""),
                         ensure_ascii=False, indent=2))
    else:
        print(json.dumps(load_notify_conf(), ensure_ascii=False, indent=2))
