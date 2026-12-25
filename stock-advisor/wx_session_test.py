"""微信对话/推送会话修复的离线测试（2026-12-06）。

覆盖三件事，不联网、不碰库、不 import app：
  A. wx_chat._looks_like_upstream_error —— 上游报错被当成回答的识别
     （含 12-06 实测的额度耗尽形态：英文报错 + usage 全 0 + 不以 "Error:" 开头）
  B. wx_chat.build_reply / _agent_call —— 报错原文不许进微信回复
  C. notifier 出站会话状态 + 限频自愈（prepare failed → notifystart → 重试一次）

跑法：cd stock-advisor && python wx_session_test.py
"""
import sys

import ilink_client
import notifier
import wx_chat

N = 0
FAILS = []


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


ARREARAGE = ("The AI provider rejected the request because the API key is out of quota "
             "or the account is in arrears. Please top up / check the billing status "
             "of your API key and try again.")

GATEWAY_ERR = 'Error: {"code":503}'
GATEWAY_ERR2 = 'Error: {"new_api_error":1}'

# ---------------- A. 上游报错识别 ----------------
print("A. _looks_like_upstream_error")
ck(wx_chat._looks_like_upstream_error(ARREARAGE, 0) is True,
   "12-06 实测形态：额度耗尽英文报错 + usage 0 → 判失败")
ck(wx_chat._looks_like_upstream_error(ARREARAGE, 5000) is True,
   "同一条报错即使 usage 非 0（特征词命中）也判失败")
ck(wx_chat._looks_like_upstream_error(GATEWAY_ERR, 0) is True,
   '旧形态 "Error:" 开头 + usage 0 仍判失败')
ck(wx_chat._looks_like_upstream_error(GATEWAY_ERR2, 900) is True,
   '"Error:" 开头不再要求 usage 为 0（旧判据漏过带计费的网关错误）')
ck(wx_chat._looks_like_upstream_error(
    "Sorry, I encountered an error calling the AI model.", 0) is True,
   "nanobot 默认错误文案判失败")
ck(wx_chat._looks_like_upstream_error(
    "[Assistant reply unavailable due to model error.]", 0) is True,
   "nanobot 持久化占位符判失败")
ck(wx_chat._looks_like_upstream_error("", 0) is True, "空内容判失败")
ck(wx_chat._looks_like_upstream_error("纳指涨 1.2%，你的持仓里 MiniMax 涨得最多。", 1234) is False,
   "正常中文回答 + usage 非 0 → 放行")
ck(wx_chat._looks_like_upstream_error("好的。", 0) is True,
   "usage 全 0 = 模型没跑起来 → 判失败（nanobot 只发布供应商返回的 usage）")
ck(wx_chat._looks_like_upstream_error(
    "rate limit 是什么意思？我给你解释一下。", 800) is True,
   "特征词命中即判失败（宁可退回单轮 LLM，也不把疑似报错发给用户）")

print("A2. _is_quota_error")
ck(wx_chat._is_quota_error(
    "Claude API 调用失败: basic: RateLimitError: Error code: 429 - "
    "{'type': 'rate_limit_error', 'message': '当前已达到 Token Plan 用量上限 (2067)'}") is True,
   "429 / Token Plan 用量上限 → 额度类")
ck(wx_chat._is_quota_error("ConnectionResetError: 连接被重置") is False,
   "网络类错误不算额度问题")


# ---------------- B. 回复链路 ----------------
print("B. _agent_call / build_reply")


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text or ""

    def json(self):
        return self._payload


def _with_fake_post(payload, status=200, text=""):
    import requests
    orig = requests.post

    def fake_post(url, json=None, timeout=None, proxies=None, **kw):
        return _Resp(status=status, payload=payload, text=text)

    requests.post = fake_post
    return orig


def _restore_post(orig):
    import requests
    requests.post = orig


def _agent_payload(content, total=0):
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": total, "completion_tokens": 0,
                      "total_tokens": total}}


_orig_agent_model = wx_chat._agent_model
wx_chat._agent_model = lambda conf: "MiniMax-M3.1-Flash"
_conf = {"agent_url": "http://127.0.0.1:8900", "agent_timeout": 5}

orig = _with_fake_post(_agent_payload(ARREARAGE, 0))
try:
    out = wx_chat._agent_call("你是谁", "wx:u1", _conf)
finally:
    _restore_post(orig)
ck(out is None, "agent 回额度耗尽报错 → 返回 None（走回退，不把报错当回答）")
ck("上游报错" in (wx_chat.get_status().get("last_error") or ""),
   "失败原因记进 chat.last_error")

orig = _with_fake_post(_agent_payload("我是你的股票助理。", 4321))
try:
    out = wx_chat._agent_call("你是谁", "wx:u1", _conf)
finally:
    _restore_post(orig)
ck(out == "我是你的股票助理。", "正常回答 + usage 非 0 → 原样返回")

orig = _with_fake_post({}, status=500, text="boom")
try:
    out = wx_chat._agent_call("你是谁", "wx:u1", _conf)
finally:
    _restore_post(orig)
ck(out is None, "agent HTTP 500 → None")

# B2. agent 失败原因短码（2026-12-13）：web 侧要能说清「超时」而不是「不可用」
print("B2. agent 失败原因短码")


class ReadTimeout(Exception):
    """名字要对：wx_chat 按 type(exc).__name__ 判「超时」"""


def _with_fake_post_raise(exc):
    import requests
    orig = requests.post

    def fake_post(url, json=None, timeout=None, proxies=None, **kw):
        raise exc

    requests.post = fake_post
    return orig


wx_chat._agent_model = lambda conf: "MiniMax-M3.1-Flash"

orig = _with_fake_post_raise(ReadTimeout("read timed out"))
try:
    out = wx_chat._agent_call("你是谁", "wx:u2", _conf)
finally:
    _restore_post(orig)
ck(out is None, "超时 → 返回 None（走回退）")
ck(wx_chat.agent_fail_code() == "timeout",
   "ReadTimeout → 短码 timeout（超时 ≠ 服务挂了，页面要分开说）")

orig = _with_fake_post_raise(ConnectionError("refused"))
try:
    out = wx_chat._agent_call("你是谁", "wx:u3", _conf)
finally:
    _restore_post(orig)
ck(wx_chat.agent_fail_code() == "down", "ConnectionError → 短码 down（连不上）")

orig = _with_fake_post({}, status=500, text="boom")
try:
    out = wx_chat._agent_call("你是谁", "wx:u4", _conf)
finally:
    _restore_post(orig)
ck(wx_chat.agent_fail_code() == "http", "HTTP 500 → 短码 http")

orig = _with_fake_post(_agent_payload("", 0))
try:
    out = wx_chat._agent_call("你是谁", "wx:u5", _conf)
finally:
    _restore_post(orig)
ck(wx_chat.agent_fail_code() == "empty", "空内容 → 短码 empty")

ck(wx_chat.get_status().get("last_error_code") in wx_chat._FAIL_CODES,
   "状态页也带上了短码（last_error_code）")

# B3. 会话轮换 / 上下文压缩（2026-12-13，MiniMax Code compaction 等效）
print("B3. 会话轮换 / 上下文压缩")
wx_chat._SESSION_TURNS.clear()
wx_chat._SESSION_CARRY.clear()
sid, payload = wx_chat._session_rotate("今天的问题", "web:test")
ck(sid == "web:test" and payload == "今天的问题", "未到阈值：不轮换、原样发")
for i in range(6):
    wx_chat._session_remember("web:test", "问%d" % i, "答%d" % i)
sid, payload = wx_chat._session_rotate("新问题", "web:test")
ck(sid == "web:test~1", "用满 6 轮后轮换到新 session")
ck("已压缩" in payload and "新问题" in payload, "轮换时带压缩摘要且不丢本轮问题")
ck("问4" in payload and "答5" in payload, "摘要里带最近两轮")
ck("问0" not in payload, "更早的轮次不再带（那些数据让模型自己用工具重查）")
ck(wx_chat._SESSION_TURNS["web:test"] == 6, "轮数被记账")

# B3-b. usage anchor：真实 prompt token 超阈值也要轮换（不等轮数用满）
wx_chat._SESSION_TURNS.clear()
wx_chat._SESSION_CARRY.clear()
wx_chat._session_remember("web:tok", "问A", "答A")
_orig_usage = wx_chat._state.get("last_usage")
wx_chat._state["last_usage"] = {"prompt_tokens": 120000, "total_tokens": 121000}
try:
    sid, payload = wx_chat._session_rotate("新问题", "web:tok",
                                          {"session_compact_tokens": 60000})
    ck(sid == "web:tok~1", "prompt token 超阈值：立刻轮换（不等轮数用满）")
    ck("120000 token" in payload, "摘要里写明是 token 超阈值触发的")
    sid2, payload2 = wx_chat._session_rotate("新问题", "web:tok",
                                             {"session_compact_tokens": 60000})
    ck(sid2 == "web:tok~1", "同一代内继续用轮换后的 session（不会每次都换新）")
    wx_chat._state["last_usage"] = {"prompt_tokens": 1000, "total_tokens": 2000}
    sid3, _ = wx_chat._session_rotate("新问题", "web:tok",
                                      {"session_compact_tokens": 60000})
    ck(sid3 == "web:tok", "token 回落：不再强制轮换")
finally:
    if _orig_usage is None:
        wx_chat._state.pop("last_usage", None)
    else:
        wx_chat._state["last_usage"] = _orig_usage

# B3-c. 失败也计轮（请求超时不代表 nanobot 没存下这轮）
wx_chat._SESSION_TURNS.clear()
wx_chat._session_remember("web:fail", "问X", None)
ck(wx_chat._SESSION_TURNS["web:fail"] == 1, "失败也计轮")
ck(not wx_chat._SESSION_CARRY.get("web:fail"), "失败不进摘要（没有可带的答案）")

# B3-d. conf 覆盖轮数阈值
wx_chat._SESSION_TURNS.clear()
wx_chat._SESSION_CARRY.clear()
for i in range(3):
    wx_chat._session_remember("web:cfg", "问%d" % i, "答%d" % i)
sid, _ = wx_chat._session_rotate("q", "web:cfg", {"session_turns_max": 3})
ck(sid == "web:cfg~1", "conf 可覆盖轮数阈值（3 轮就轮换）")

wx_chat._agent_model = _orig_agent_model

# build_reply：agent 不可用 + 单轮 LLM 也失败 → 干净文案，不带内部报错
_deps = {"get_conn": None, "app": None}
_orig_history = wx_chat._history
_orig_match = wx_chat.match_command
_orig_agent_call = wx_chat._agent_call
wx_chat._history = lambda deps, uid, turns: "（这是第一次对话）"
wx_chat.match_command = lambda text: None
wx_chat._agent_call = lambda text, sid, conf, deps=None: None

# 2026-12-21：调模型收口到 model_client（llm_advisor 变成转发层），wx_chat 的
# 单轮 LLM 回退现在走 model_client —— stub 也跟着挪到真正的接缝上。
import model_client

_orig_load = model_client.load_conf
_orig_ask = model_client.ask
model_client.load_conf = lambda: {"enabled": True, "api_key": "k",
                                   "base_url": "https://x", "model": "m"}


def _raise(exc):
    def _ask(*a, **kw):
        raise exc
    return _ask


model_client.ask = _raise(RuntimeError(
    "Claude API 调用失败: basic: RateLimitError: Error code: 429 - "
    "{'type': 'rate_limit_error', 'message': '当前已达到 Token Plan 用量上限 (2067)'}"))
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == wx_chat.QUOTA_REPLY, "额度耗尽 → 给用户看的是干净中文提示")
ck("429" not in reply and "RateLimit" not in reply and "Token Plan" not in reply,
   "回复里不含任何内部报错原文")

model_client.ask = _raise(RuntimeError("ConnectionResetError: 连接被重置"))
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == wx_chat.FALLBACK_REPLY, "其它失败 → 通用兜底文案")
ck("ConnectionReset" not in reply, "同样不泄露内部报错")

model_client.ask = lambda *a, **kw: "正常回答"
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == "正常回答", "单轮 LLM 正常时照常返回")

wx_chat._agent_call = lambda text, sid, conf, deps=None: "agent 回答"
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == "agent 回答", "agent 可用时优先用 agent")

model_client.load_conf = _orig_load
model_client.ask = _orig_ask
wx_chat._history = _orig_history
wx_chat.match_command = _orig_match
wx_chat._agent_call = _orig_agent_call


# ---------------- C. notifier 出站会话 ----------------
print("C. notifier 出站会话状态与自愈")


def _reset_session():
    for k in list(notifier._wx_session):
        notifier._wx_session[k] = 0.0


def _fake_db_exec(sql, params=None, fetch=None):
    if "ilink_user_id" in sql and fetch == "all":
        return [("u1",)]
    if "context_token" in sql:
        return ("ctx-1",)
    return None


_orig_creds = notifier.ilink_creds_ex
_orig_db = notifier._db_exec
_orig_ctx = notifier._context_token_for
_orig_ensure = notifier.ensure_session
_orig_send = ilink_client.send_message
_orig_get_config = ilink_client.get_config
_orig_send_typing = ilink_client.send_typing
_orig_enqueue = notifier._outbox_enqueue

notifier.ilink_creds_ex = lambda: ({"bot_token": "t", "baseurl": "https://b",
                                    "ilink_user_id": "u1"}, "")
notifier._db_exec = _fake_db_exec
notifier._context_token_for = lambda uid: "ctx-1"
heal_calls = []

# 2026-12-26：出站前多了官方 prepare 序列（getconfig → sendtyping）。
# 这里必须打桩，否则单测会真去连 https://b（挂 30s+ 才超时）。
prepare_calls = {"getconfig": 0, "sendtyping": 0}


def _fake_get_config(token, base, uid, context_token="", timeout=15):
    prepare_calls["getconfig"] += 1
    return {"ret": 0, "typing_ticket": "tt-1"}


def _fake_send_typing(token, base, uid, typing_ticket, status=1, timeout=15):
    prepare_calls["sendtyping"] += 1
    return {"ret": 0}


ilink_client.get_config = _fake_get_config
ilink_client.send_typing = _fake_send_typing

# 延迟队列：prepare failed 时消息**不能丢**，要进队列
queued = []


def _fake_enqueue(uid, title, content, event=""):
    queued.append({"uid": uid, "title": title, "content": content, "event": event})
    return {"ok": True, "id": 99, "already": False, "error": ""}


notifier._outbox_enqueue = _fake_enqueue


def _fake_ensure(creds=None):
    heal_calls.append(1)
    return {"ok": True, "ret": 0}


notifier.ensure_session = _fake_ensure

# C1：第一次 prepare failed → 自动 notifystart → 重试成功
_reset_session()
heal_calls.clear()
state = {"n": 0}


def _send_fail_then_ok(token, base, uid, text, context_token="", client_id=""):
    state["n"] += 1
    if state["n"] == 1:
        raise ilink_client.IlinkError("sendmessage ret=-2 errmsg=prepare failed")
    return {"ret": 0}


ilink_client.send_message = _send_fail_then_ok
out = notifier._send_wx_impl("标题", "内容")
ck(out.get("ok") is True, "prepare failed → 自动补 notifystart 后重试成功")
ck(state["n"] == 2 and len(heal_calls) == 1, "恰好重试一次、恰好自愈一次")
ck(notifier.wx_session_status()["session_expired"] is False, "成功后不算会话过期")
ck(notifier.wx_session_status()["last_ok_at"] != "", "记录最近一次成功时间")

# C2：一直失败 → 记状态 + hint，且限频内不再重复自愈
_reset_session()
heal_calls.clear()
state = {"n": 0}


def _send_always_fail(token, base, uid, text, context_token="", client_id=""):
    state["n"] += 1
    raise ilink_client.IlinkError("sendmessage ret=-2 errmsg=prepare failed")


ilink_client.send_message = _send_always_fail
out = notifier._send_wx_impl("标题", "内容")
st = notifier.wx_session_status()
ck(out.get("ok") is False and "prepare failed" in (out.get("error") or ""),
   "始终失败 → ok=False 且保留原始错误")
ck(st["session_expired"] is True and st["expired_for_s"] >= 0,
   "状态里标出会话已过期")
ck("微信里给 bot 发一条" in (out.get("hint") or ""),
   "hint 明确写出恢复办法（在微信里发一条消息）")
ck(len(heal_calls) == 1, "本轮自愈一次")
ck(prepare_calls["getconfig"] >= 1 and prepare_calls["sendtyping"] >= 1,
   "发送前走过官方 prepare 序列（getconfig → sendtyping）")
ck(len(queued) == 1 and queued[0]["title"] == "标题",
   "prepare failed → 消息进延迟队列（**不丢**）")
ck(out.get("results") and out["results"][0].get("queued") is True,
   "返回体标出 queued（前端/日志能看出是排队不是丢失）")
out2 = notifier._send_wx_impl("标题2", "内容2")
ck(len(heal_calls) == 1, "限频窗口内第二条推送不再重复 notifystart")
ck(notifier.wx_session_status()["prepare_failed_count"] == 2, "失败次数累计")

# C3：其它错误不触发自愈
_reset_session()
heal_calls.clear()


def _send_other_err(token, base, uid, text, context_token="", client_id=""):
    raise RuntimeError("网络不通")


ilink_client.send_message = _send_other_err
out = notifier._send_wx_impl("标题", "内容")
ck(out.get("ok") is False and len(heal_calls) == 0,
   "非 prepare failed 的错误不触发会话自愈")
ck(notifier.wx_session_status()["session_expired"] is False,
   "非会话类错误不标记会话过期")

# C4：成功会清掉过期标记
_reset_session()
ilink_client.send_message = _send_always_fail
notifier._send_wx_impl("t", "c")
ilink_client.send_message = lambda *a, **kw: {"ret": 0}
notifier._send_wx_impl("t", "c")
ck(notifier.wx_session_status()["session_expired"] is False,
   "恢复成功后清掉过期标记")

notifier.ilink_creds_ex = _orig_creds
notifier._db_exec = _orig_db
notifier._context_token_for = _orig_ctx
notifier.ensure_session = _orig_ensure
notifier._outbox_enqueue = _orig_enqueue
ilink_client.send_message = _orig_send
ilink_client.get_config = _orig_get_config
ilink_client.send_typing = _orig_send_typing
try:
    notifier._typing_tickets.clear()
except Exception:
    pass
_reset_session()


# ---------------- D. nanobot 占位串与重试（2026-12-09） ----------------
print("D. 占位串识别与重试")

PLACEHOLDER = ("I completed the tool steps but couldn't produce a final answer. "
               "Please try again or narrow the task.")

ck(wx_chat._looks_like_upstream_error(PLACEHOLDER, 4321) is True,
   "nanobot 占位串 + usage 非 0 → 也判失败（旧判据漏过，用户收到英文串）")
ck(wx_chat._is_placeholder_reply(PLACEHOLDER) is True, "占位串可识别")
ck(wx_chat._is_placeholder_reply("纳指涨 1.2%。") is False, "正常回答不算占位串")
ck(wx_chat._is_placeholder_reply(ARREARAGE) is False,
   "额度报错不算占位串（不浪费一次重试）")

# D2：占位串 → 换 session 重试一次后拿到正常回答
# （B 段结尾把 _agent_model 还原成了真实探测，这里要重新 stub，否则打不到 agent）
wx_chat._agent_model = lambda conf: "MiniMax-M3.1-Flash"
_posts = []


def _seq_post(url, json=None, timeout=None, proxies=None, **kw):
    import requests
    _posts.append(json)
    payload = _agent_payload(PLACEHOLDER, 4321) if len(_posts) == 1 else _agent_payload(
        "今天主线是半导体，自选里站上均线的那几只可以看看。", 4321)
    return _Resp(status=200, payload=payload)


import requests as _rq
_orig_post2 = _rq.post
_rq.post = _seq_post
try:
    out = wx_chat._agent_call("最近有什么行业值得投资的吗", "wx:u1", _conf)
finally:
    _rq.post = _orig_post2
ck(out == "今天主线是半导体，自选里站上均线的那几只可以看看。",
   f"占位串 → 重试一次后拿到正常回答，实际 {out!r}")
ck(len(_posts) == 2, f"确实重试了一次（共 {len(_posts)} 次请求）")
ck(_posts[0]["session_id"] != _posts[1]["session_id"],
   "重试换新 session（不让模型看见自己上一轮说过同样的话）")

# D3：额度报错不重试（上游真出不来，重试只是白等）
_posts2 = []


def _quota_post(url, json=None, timeout=None, proxies=None, **kw):
    _posts2.append(json)
    return _Resp(status=200, payload=_agent_payload(ARREARAGE, 0))


_orig_post3 = _rq.post
_rq.post = _quota_post
try:
    out = wx_chat._agent_call("你是谁", "wx:u1", _conf)
finally:
    _rq.post = _orig_post3
ck(out is None and len(_posts2) == 1,
   f"额度报错不重试（只 {len(_posts2)} 次请求）")

# ---------------- E. AGENT_STYLE 的选股能力 ----------------
print("E. AGENT_STYLE 选股能力")

style = wx_chat.AGENT_STYLE
ck("mcp_stock_stock_trade_review" not in style,
   "旧的错误工具名（mcp_stock_stock_trade_review）已从风格块移除")
ck("mcp_trading_trade_review" in style,
   "买卖评审指向真实工具名 mcp_trading_trade_review")
for _t in ("sector_rank", "stock_screen", "stock_candidates", "trade_review",
           "inst_signals", "market_context"):
    ck(_t in style, f"风格块列出 {_t}")
ck("**当前查不了**" not in style, "不再宣称板块/机构信号/交易评审查不了")
ck("查不了" in style, "仍保留'查不到就如实说'的兜底口径")
ck("不许说" in style, "选股问题明确禁止回答'查不了'")
ck("不许自己编目标价" in style, "选股问题禁止编目标价/涨跌幅预测")
ck("选股/行业类提问" in style, "风格块含选股类提问硬规则段")
ck("整条 ≤200 字" in style, "选股回答有整条字数上限")
ck("一次只答他问的那件事" in style, "选股回答要求只答被问的那件事")
ck("超过 250 字" in style, "回复长度硬上限收紧到 250 字")

print()
if FAILS:
    print(f"{len(FAILS)}/{N} FAILED:")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print(f"{N}/{N} ALL PASS")
