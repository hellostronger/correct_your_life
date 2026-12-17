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

wx_chat._agent_model = _orig_agent_model

# build_reply：agent 不可用 + 单轮 LLM 也失败 → 干净文案，不带内部报错
_deps = {"get_conn": None, "app": None}
_orig_history = wx_chat._history
_orig_match = wx_chat.match_command
_orig_agent_call = wx_chat._agent_call
wx_chat._history = lambda deps, uid, turns: "（这是第一次对话）"
wx_chat.match_command = lambda text: None
wx_chat._agent_call = lambda text, sid, conf: None

import llm_advisor

_orig_load = llm_advisor.load_llm_conf
_orig_ask = llm_advisor.ask
llm_advisor.load_llm_conf = lambda: {"enabled": True, "api_key": "k",
                                     "base_url": "https://x", "model": "m"}


def _raise(exc):
    def _ask(*a, **kw):
        raise exc
    return _ask


llm_advisor.ask = _raise(RuntimeError(
    "Claude API 调用失败: basic: RateLimitError: Error code: 429 - "
    "{'type': 'rate_limit_error', 'message': '当前已达到 Token Plan 用量上限 (2067)'}"))
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == wx_chat.QUOTA_REPLY, "额度耗尽 → 给用户看的是干净中文提示")
ck("429" not in reply and "RateLimit" not in reply and "Token Plan" not in reply,
   "回复里不含任何内部报错原文")

llm_advisor.ask = _raise(RuntimeError("ConnectionResetError: 连接被重置"))
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == wx_chat.FALLBACK_REPLY, "其它失败 → 通用兜底文案")
ck("ConnectionReset" not in reply, "同样不泄露内部报错")

llm_advisor.ask = lambda *a, **kw: "正常回答"
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == "正常回答", "单轮 LLM 正常时照常返回")

wx_chat._agent_call = lambda text, sid, conf: "agent 回答"
reply = wx_chat.build_reply(_deps, "u1", "你是谁")
ck(reply == "agent 回答", "agent 可用时优先用 agent")

llm_advisor.load_llm_conf = _orig_load
llm_advisor.ask = _orig_ask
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

notifier.ilink_creds_ex = lambda: ({"bot_token": "t", "baseurl": "https://b",
                                    "ilink_user_id": "u1"}, "")
notifier._db_exec = _fake_db_exec
notifier._context_token_for = lambda uid: "ctx-1"
heal_calls = []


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
ilink_client.send_message = _orig_send
_reset_session()

print()
if FAILS:
    print(f"{len(FAILS)}/{N} FAILED:")
    for f in FAILS:
        print("  -", f)
    sys.exit(1)
print(f"{N}/{N} ALL PASS")
