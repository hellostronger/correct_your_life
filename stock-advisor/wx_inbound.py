"""微信入站消息长轮询（wx_inbound.py）——让 bot 能"对话"，而不只是单向推送。

## 为什么单独一个模块

出站（notifier.send_wx）与入站是**两件独立的事**，之前只有出站：
`ilink_client.get_updates()` 和 `notifier.record_inbound_context()` 早就写好了，
但没有任何调用方，于是你在微信里给 bot 发消息，服务完全没反应。

入站还多两样出站不需要的东西：
1. **游标 `get_updates_buf`** 必须持久化。不带游标 = 每次都从队首拉，会把
   历史消息**重复**消费一遍并重复回复；游标丢了则漏收。官方存本地 JSON 文件，
   本项目存云库 `sa_wx_ilink`（KV 表加个字段，不用改表结构，也不怕本地文件丢）。
2. **会话保活**。长轮询本身就在向 iLink 证明"这个客户端还活着"。第三方 bridge
   的 README 明确写着：Gateway 停掉后 token 几小时内失效。也就是说没有这个
   线程，光有 `notifystart` 也只是把失效时间从"几小时"缩到"一重启"。

## 抄自官方

`@tencent-weixin/openclaw-weixin` 2.4.9 `src/monitor/monitor.ts`：

| 官方 | 这里 |
|---|---|
| `DEFAULT_LONG_POLL_TIMEOUT_MS = 35_000` | 同 |
| `MAX_CONSECUTIVE_FAILURES = 3` → 退避 30s | 同 |
| 否则失败 → 2s 后重试 | 同 |
| `errcode/ret === -14` → `pauseSession()` 冷却 1 小时 | 同（照抄 `session-guard.ts`） |
| 服务端回 `longpolling_timeout_ms` → 采用它 | 同 |
| 拿到 `get_updates_buf` 立刻落盘 | 同 |

## 回复策略放哪

本模块只管**收**（解析 + 落库 + 缓存 context_token），不管**怎么回**。
回复交给注入的 `reply_fn(text, user_id, context_token) -> str | None`。
这样 A（回显）/ B（LLM 对话）/ C（遥控指令）只是换一个 reply_fn，
传输层一行都不用改 —— app.py 默认注入 LLM 对话实现。
"""

import threading
import time

import ilink_client

# 官方 monitor.ts 的常量（2026-09-30 对齐 2.4.9）
DEFAULT_LONG_POLL_TIMEOUT_S = 35
MAX_CONSECUTIVE_FAILURES = 3
BACKOFF_DELAY_S = 30
RETRY_DELAY_S = 2
STALE_TOKEN_ERRCODE = -14       # session-guard.ts: bot token 过期/失效
STALE_TOKEN_PAUSE_S = 3600      # session-guard.ts: 冷却一小时，别硬刚
COOLDOWN_TICK_S = 60            # F4：冷却期的分片长度 —— 每片重读 token，
                                # 用户重新扫码后不必等满 1 小时（≤60s 恢复）

# 游标在 sa_wx_ilink 里的 KV 键
CURSOR_KEY = "get_updates_buf"

_state_lock = threading.Lock()
_state = {
    "last_poll": None, "last_error": None, "poll_count": 0,
    "msg_count": 0, "reply_count": 0, "paused_until": 0,
    "last_inbound": None,
}


def get_status() -> dict:
    with _state_lock:
        s = dict(_state)
    s["paused"] = s["paused_until"] > time.time()
    s["paused_left_s"] = max(0, int(s["paused_until"] - time.time()))
    return s


def _set(**kw) -> None:
    with _state_lock:
        _state.update(kw)


# ---------------- 游标持久化（云库 KV，存本地文件会丢） ----------------

def get_cursor() -> str:
    try:
        from notifier import _db_exec
        row = _db_exec("SELECT value FROM sa_wx_ilink WHERE field = %s",
                       (CURSOR_KEY,), fetch="one")
        return (row[0] if row else "") or ""
    except Exception:
        return ""


def set_cursor(buf: str) -> None:
    """必须在**处理完消息之后**才写游标（官方也是这个顺序）。

    反过来做（先存游标再处理）会丢消息：进程崩在两者之间，那条消息既被游标
    划过去、又没处理，永久丢失。先处理后存最坏只多收一次（幂等由 reply_fn 自己兜）。
    """
    if not buf:
        return
    try:
        from notifier import _db_exec
        _db_exec(
            "INSERT INTO sa_wx_ilink (field, value) VALUES (%s, %s) "
            "ON CONFLICT (field) DO UPDATE SET value = EXCLUDED.value,"
            " updated_at = now()", (CURSOR_KEY, buf))
    except Exception as exc:
        print(f"[wx-in] 游标落库失败（下一轮会重复收，已处理的消息不会重复回）: {exc}",
              flush=True)


def clear_cursor() -> None:
    """重置游标（解绑 / 换了微信号时用，否则新账号会拿旧游标去问服务端）。"""
    try:
        from notifier import _db_exec
        _db_exec("DELETE FROM sa_wx_ilink WHERE field = %s", (CURSOR_KEY,))
    except Exception:
        pass


# ---------------- 消息解析 ----------------

def extract_text(msg: dict) -> str:
    """从一条入站消息里抽纯文本（只取 type=1 TEXT，媒体/工具调用项忽略）。

    官方 MessageItemType：1=TEXT 2=IMAGE 3=VOICE 4=FILE 5=VIDEO 11/12=工具调用。
    非文本消息这里返回空串 —— 明确不猜：把「[图片]」当文本喂给 LLM 只会产生幻觉。
    """
    out = []
    for item in (msg.get("item_list") or []):
        if not isinstance(item, dict):
            continue
        if int(item.get("type") or 0) == ilink_client.ITEM_TYPE_TEXT:
            text = (item.get("text_item") or {}).get("text") or ""
            if text.strip():
                out.append(text.strip())
    return "\n".join(out)


def extract_images(msg: dict) -> list:
    """抽出消息里的图片 item（type=2 = MessageItemType.IMAGE）。

    微信的图片**一直都在消息体里**（image_item.media.encrypt_query_param 等），
    以前这里是直接丢掉 —— 所以 bot 只能回「没收到截图」。
    真正的取图在 wx_media.py（CDN 下载 + AES-128-ECB 解密）。
    """
    import wx_media
    return wx_media.image_items(msg)


def _image_block(images: list) -> str:
    """把图片取回来 + 读出内容，生成给 agent 的文本块。

    agent（nanobot）只收纯文本，所以图片必须先转成文字：下载解密 → 视觉模型
    （web_chat.describe_image，MiniMax-M3.1-Flash）读内容。

    **取不到就如实说取不到**：绝不能编「我看到一张截图」—— 那会让模型对着空气
    回答，比明说失败更糟。
    """
    parts = []
    for img in (images or [])[:2]:        # 一次最多看 2 张，别让长轮询卡住
        try:
            import wx_media
            raw = wx_media.download_image(img)
        except Exception as exc:          # noqa: BLE001
            print(f"[wx-in] 图片下载/解密失败: {type(exc).__name__}: {exc}", flush=True)
            parts.append("[用户发来一张图片，但这次没能取到内容：%s]"
                         % str(exc)[:100])
            continue
        fname = ""
        try:
            import wx_media
            fname = wx_media.save_image(raw)
        except Exception as exc:          # noqa: BLE001
            print(f"[wx-in] 图片落盘失败（不影响识别）: {exc}", flush=True)
        note, vmodel = None, None
        try:
            import web_chat
            note, vmodel = web_chat.describe_image(raw, web_chat.load_conf())
        except Exception as exc:          # noqa: BLE001
            print(f"[wx-in] 图片识别失败: {type(exc).__name__}: {exc}", flush=True)
        if note:
            # 把落盘文件名一并给出 —— bot 记账时要靠它把截图挂成存证
            parts.append("[用户发来的一张图片（原件 %s），视觉模型 %s 识别如下"
                         "（可能看错，仅供参考，不要当事实复述）]:\n%s"
                         % (fname or "未落盘", vmodel or "?", note))
        else:
            parts.append("[用户发来的一张图片，但这次没能识别出内容"
                         "（你看不到图）——请如实告诉用户识别失败，"
                         "可请他用文字描述或稍后重发一次。]")
    return "\n\n".join(parts)


def describe_media(msg: dict) -> str:
    """媒体消息的占位描述（只用于日志和页面展示，不进 LLM）。"""
    kinds = {2: "图片", 3: "语音", 4: "文件", 5: "视频"}
    seen = []
    for item in (msg.get("item_list") or []):
        if not isinstance(item, dict):
            continue
        t = int(item.get("type") or 0)
        if t in kinds and kinds[t] not in seen:
            seen.append(kinds[t])
    return "、".join(seen)


# ---------------- 轮询主循环 ----------------

def send_text(user_id: str, text: str, context_token: str = "") -> bool:
    """发一条纯文本（公开给 wx_chat 的补发逻辑用）。

    单独抽出来是因为长轮询回复与「窗口到期补发」是两处调用点，凭据读取和
    错误处理不该各写一遍。
    """
    from notifier import ilink_creds
    creds = ilink_creds()
    token = (creds.get("bot_token") or "").strip()
    if not token or not user_id:
        return False
    base = (creds.get("baseurl") or "").strip() or ilink_client.BASE_URL
    try:
        ilink_client.send_message(token, base, user_id, str(text)[:4000],
                                  context_token=context_token)
        return True
    except Exception as exc:
        print(f"[wx-in] 发送失败 to={user_id}: {exc}", flush=True)
        return False


def poll_once(deps: dict, reply_fn=None) -> dict:
    """一轮长轮询。返回 {ok, msgs, ret, errcode, error, paused}。

    只拉一次、只处理一次就返回 —— 主循环的退避/暂停判断在 `run_forever` 里，
    这样单轮可以独立测试。
    """
    from notifier import ilink_creds, record_inbound_context
    creds = ilink_creds()
    token = (creds.get("bot_token") or "").strip()
    if not token:
        return {"ok": False, "error": "未登录微信", "msgs": []}
    base = (creds.get("baseurl") or "").strip() or ilink_client.BASE_URL
    cursor = get_cursor()            # 一次读，末尾比对也复用它，别再查一遍库
    try:
        resp = ilink_client.get_updates(token, base, cursor,
                                        timeout_s=DEFAULT_LONG_POLL_TIMEOUT_S)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "msgs": []}

    ret = resp.get("ret")
    errcode = resp.get("errcode")
    if (ret not in (None, 0)) or (errcode not in (None, 0)):
        return {"ok": False, "ret": ret, "errcode": errcode,
                "errmsg": resp.get("errmsg") or "",
                "error": f"ret={ret} errcode={errcode} errmsg={resp.get('errmsg')}",
                "msgs": []}

    msgs = resp.get("msgs") or []
    handled = 0
    for msg in msgs:
        if not isinstance(msg, dict):
            continue
        user_id = (msg.get("from_user_id") or "").strip()
        ctx = msg.get("context_token") or ""
        # 只有用户消息才处理：message_type=1 是用户消息（types.ts 注释）
        if int(msg.get("message_type") or 1) != 1 or not user_id:
            continue
        if ctx:
            record_inbound_context(user_id, ctx)      # 缓存了，出站就能挂对对话
            # 官方同款（runtime.py:1177 `_retry_deferred_messages`）：用户一说话，
            # 服务端就重新给这个 bot 出站资格 —— 趁现在把之前发不出去的消息补发出去。
            # 以前这里是**直接丢**，所以用户体感是「机器人老断、老丢消息」。
            try:
                import notifier
                notifier.flush_wx_outbox(limit=10)
            except Exception as exc:                  # noqa: BLE001
                print(f"[wx-in] 补发延迟队列失败: {type(exc).__name__}: {exc}",
                      flush=True)
        text = extract_text(msg)
        media = describe_media(msg)
        images = extract_images(msg)
        if images:
            # 图片在消息体里一直都有（image_item），以前直接丢掉 → bot 只能
            # 说「没收到截图」。现在取回来 + 读成文字，和网页端一个口径。
            block = _image_block(images)
            if block:
                text = (block + "\n\n用户的话：" + text) if text else block
        if not text:
            if media:
                _set(last_inbound={"user": user_id, "text": f"[{media}]", "ts":
                                   time.strftime("%m-%d %H:%M:%S")})
                print(f"[wx-in] 收到 {media}（暂不支持解析）from={user_id}", flush=True)
            continue
        _set(last_inbound={"user": user_id, "text": text[:200],
                           "ts": time.strftime("%m-%d %H:%M:%S")})
        handled += 1
        if reply_fn is None:
            continue
        try:
            reply = reply_fn(text, user_id, ctx)
        except Exception as exc:
            print(f"[wx-in] reply_fn 抛错: {type(exc).__name__}: {exc}", flush=True)
            continue
        if not reply:
            continue
        if send_text(user_id, str(reply)[:4000], ctx):
            _set(reply_count=_state["reply_count"] + 1)

    # 处理完再存游标（顺序理由见 set_cursor 注释）
    new_buf = resp.get("get_updates_buf") or ""
    if new_buf and new_buf != cursor:
        set_cursor(new_buf)
    return {"ok": True, "msgs": len(msgs), "handled": handled, "ret": 0}


def _wait_token_cooldown(before_token: str, pause_s: int = STALE_TOKEN_PAUSE_S,
                         sleep_fn=time.sleep, time_fn=time.time) -> bool:
    """token 失效后的**分片**冷却。返回 True = 检测到 token 已更新、提前结束。

    为什么要分片（F4，2026-10-16）：原来一次性 ``sleep(3600)``，而用户在这期间
    重新扫码登录、新 token 已写进云库，线程却还要睡满 1 小时才醒 ——
    现象就是「重新登录了，但入站消息还是没反应」。分片后每 COOLDOWN_TICK_S
    秒重读一次凭据，发现 token 变更立刻恢复轮询；每片打一条心跳，日志能看出
    冷却还剩多久。

    before_token 为空（进冷却时没读到凭据，如库抖动）时，任何一次读到非空
    token 都算「变更」→ 提前退出重试。重试若仍 -14 会再次进冷却，代价可接受，
    比「库恢复了还要睡满一小时」好得多。
    """
    deadline = time_fn() + pause_s
    while True:
        left = deadline - time_fn()
        if left <= 0:
            return False
        sleep_fn(min(COOLDOWN_TICK_S, left))
        try:
            from notifier import ilink_creds
            cur = (ilink_creds().get("bot_token") or "").strip()
        except Exception as exc:                   # noqa: BLE001
            cur = ""
            print(f"[wx-in] 冷却期读凭据失败: {exc}", flush=True)
        if cur and cur != (before_token or "").strip():
            print("[wx-in] 检测到 token 已更新，提前结束冷却、恢复轮询", flush=True)
            return True
        print(f"[wx-in] token 冷却中，剩余约 "
              f"{max(0, int((deadline - time_fn()) // 60))} 分钟", flush=True)


def run_forever(deps: dict, reply_fn=None, tick_fn=None) -> None:
    """常驻轮询线程体。退避/暂停策略抄官方 monitor.ts。

    tick_fn 每轮成功后调一次（wx_chat 用它补发合并窗口已过期的消息）。
    """
    fails = 0
    while True:
        try:
            r = poll_once(deps, reply_fn)
            _set(last_poll=time.strftime("%Y-%m-%d %H:%M:%S"), last_error=None)
            if not r.get("ok"):
                # -14 = token 过期。官方直接冷却一小时，别硬刚（每分钟失败一次的
                # 后果是账号被风控，而重新扫码本来也需要人来操作）。
                if r.get("errcode") == STALE_TOKEN_ERRCODE or r.get("ret") == STALE_TOKEN_ERRCODE:
                    try:
                        from notifier import ilink_creds
                        before = (ilink_creds().get("bot_token") or "").strip()
                    except Exception:              # noqa: BLE001
                        before = ""
                    _set(paused_until=time.time() + STALE_TOKEN_PAUSE_S,
                         last_error=f"token 过期(errcode -14)，冷却 1 小时；"
                                    f"需在「通知」页重新扫码登录")
                    print(f"[wx-in] token 过期，进入冷却（每 {COOLDOWN_TICK_S}s "
                          f"检查是否有新 token）", flush=True)
                    changed = _wait_token_cooldown(before)
                    _set(paused_until=0)
                    if changed:
                        _set(last_error=None)
                    fails = 0
                    continue
                fails += 1
                _set(last_error=r.get("error"))
                if fails >= MAX_CONSECUTIVE_FAILURES:
                    print(f"[wx-in] 连续失败 {fails} 次，退避 {BACKOFF_DELAY_S}s："
                          f"{r.get('error')}", flush=True)
                    fails = 0
                    time.sleep(BACKOFF_DELAY_S)
                else:
                    time.sleep(RETRY_DELAY_S)
                continue
            fails = 0
            _set(poll_count=_state["poll_count"] + 1,
                 msg_count=_state["msg_count"] + (r.get("handled") or 0))
            if tick_fn is not None:
                try:
                    tick_fn()
                except Exception as exc:
                    print(f"[wx-in] tick_fn 异常: {type(exc).__name__}: {exc}", flush=True)
            # 长轮询本身已经阻塞了 ~35s，这里不再额外 sleep
        except Exception as exc:                      # 兜底，别让线程死掉
            _set(last_error=f"{type(exc).__name__}: {exc}")
            print(f"[wx-in] 轮询异常: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(BACKOFF_DELAY_S)
