"""网页对话异步化离线测试：不联网、不连库、不 import app、不真调 LLM。

跑法：python web_chat_async_test.py
改造内容（2026-11-21）：chat_send 只落 user 行立即返回 mode=async，后台线程跑
web_chat.generate_reply（agent → 单轮回退 → 落 assistant 行），前端轮询 history
直到最后一行是 assistant。修「同步等 4~9 分钟 + 刷新/切走后回复永远不上屏」。

三层验证：
  1. generate_reply 行为（stub wx_chat.agent_chat / llm_advisor / save_message）；
  2. app.py 静态接线（AST/源码级，数子串会撞 docstring——按 AGENTS.md 教训）；
  3. 前端轮询/守卫/自动续接 + 两 script 块 node --check。
"""
from __future__ import annotations

import re
import sys
import types
from pathlib import Path

BASE = Path(__file__).resolve().parent
N = 0


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError(f"#{N} {label}")


# ---------------- 1. generate_reply 行为 ----------------
import web_chat as WC  # noqa: E402  轻模块（stdlib+config_util），不拉起 app

saved: list[tuple] = []


def _fake_save(deps, sid, role, text, img_name="", src="agent"):
    saved.append((sid, role, text, img_name, src))


WC.save_message = _fake_save  # 拦截落库

# llm_advisor 用假模块顶替（generate_reply 内部延迟 import，sys.modules 即生效）
_fake_llm = types.ModuleType("llm_advisor")
_fake_llm.load_llm_conf = lambda: {"enabled": True, "api_key": "sk-x"}
_fake_llm.ask = lambda system, text, conf=None: "LLM 回退回答"
sys.modules["llm_advisor"] = _fake_llm

import wx_chat as WX  # noqa: E402  真模块很轻，只替换它的 agent_chat

_deps = {"get_conn": None}
_conf = {"max_reply_chars": 8000}

# a) agent 成功 → assistant 行，src=agent，原样落库
WX.agent_chat = lambda text, sid, deps=None: "agent 的完整回答"
saved.clear()
WC.generate_reply(_deps, _conf, "web:aaa", "问题A")
ck(len(saved) == 1 and saved[0][1] == "assistant" and saved[0][4] == "agent",
   "agent 成功：assistant 行 src=agent")
ck(saved[0][0] == "web:aaa" and saved[0][2] == "agent 的完整回答",
   "会话 sid 与回复原文逐字落库")

# b) agent 返回 None → 单轮 LLM 回退，src=llm
WX.agent_chat = lambda text, sid, deps=None: None
saved.clear()
WC.generate_reply(_deps, _conf, "web:bbb", "问题B")
ck(saved[0][4].startswith("llm") and saved[0][2] == "LLM 回退回答",
   "agent 空回复走 LLM 回退（src 带原因码）")

# c) agent 抛异常 → 回退仍然执行（不算总失败）
def _boom(text, sid, deps=None):
    raise RuntimeError("网关炸了")
WX.agent_chat = _boom
saved.clear()
WC.generate_reply(_deps, _conf, "web:ccc", "问题C")
ck(saved[0][4].startswith("llm") and saved[0][2] == "LLM 回退回答",
   "agent 异常仍回退 LLM（src 带原因码）")

# d) agent 空 + LLM 抛异常 → 总失败也落 error 行（轮询终止条件靠它）
_fake_llm.ask = lambda system, text, conf=None: (_ for _ in ()).throw(RuntimeError("网关也炸了"))
WX.agent_chat = lambda text, sid, deps=None: None
saved.clear()
WC.generate_reply(_deps, _conf, "web:ddd", "问题D")
ck(saved[0][4] == "error" and "没能生成回复" in saved[0][2],
   "总失败落 src=error 行（否则前端轮询转圈到超时）")
_fake_llm.ask = lambda system, text, conf=None: "LLM 回退回答"

# e) LLM 未配置 → 如实说没配好（src=llm，非 error）
_fake_llm.load_llm_conf = lambda: {"enabled": False, "api_key": ""}
saved.clear()
WC.generate_reply(_deps, _conf, "web:eee", "问题E")
ck(saved[0][4] == "llm:noconf" and "LLM 没配好" in saved[0][2],
   "LLM 未配置提示原样保留（src=llm:noconf，与「agent 失败」区分开）")
_fake_llm.load_llm_conf = lambda: {"enabled": True, "api_key": "sk-x"}

# f) max_reply_chars 截断
WX.agent_chat = lambda text, sid, deps=None: "字" * 900
saved.clear()
WC.generate_reply(_deps, {"max_reply_chars": 100}, "web:fff", "问题F")
ck(len(saved[0][2]) == 100, "回复按 max_reply_chars 截断")

# g) 落库本身炸了 → 线程绝不抛（吞掉并留日志）
def _save_boom(deps, sid, role, text, img_name="", src="agent"):
    raise RuntimeError("db down")
WC.save_message = _save_boom
WX.agent_chat = lambda text, sid, deps=None: "回答"
try:
    WC.generate_reply(_deps, _conf, "web:ggg", "问题G")
    ck(True, "落库失败被吞掉（后台线程不崩）")
except Exception as exc:
    ck(False, f"落库失败被吞掉（后台线程不崩）——实际抛了 {exc}")
WC.save_message = _fake_save

# i) agent 失败带原因码 → src 落真实原因（2026-12-13）
WX.agent_chat = lambda text, sid, deps=None: None
WX._set_fail("timeout", "agent ReadTimeout: HTTPConnectionPool(...): Read timed out.")
saved.clear()
WC.generate_reply(_deps, _conf, "web:hhh", "问题H")
ck(saved[0][4] == "llm:timeout",
   "src 落真实原因 llm:timeout（页面据此说「超时」，不再说「不可用」）")
ck(len(saved[0][4]) <= 16, "src 不超 VARCHAR(16)")

# j) 前端按原因显示；旧那句误导文案已删
src_idx = (BASE / "static" / "index.html").read_text(encoding="utf-8-sig")
ck("chatFallbackNote" in src_idx, "前端有按 src 取文案的函数")
ck("agent 超时未答完" in src_idx, "前端有「超时」专用文案")
ck("（agent 不可用，单轮 LLM 回答）" not in src_idx,
   "旧的那句「agent 不可用」误导文案已删掉")

# h) generate_reply 的源码把 session 原样传给 agent_chat（web: 前缀由调用方拼）
src_wc = (BASE / "web_chat.py").read_text(encoding="utf-8-sig")
ck("wx_chat.agent_chat(agent_text, sid, deps=deps)" in src_wc,
   "session id 原样透传 agent_chat（deps 也传下去，用于回注已采纳的教训）")

# ---------------- 2. app.py 静态接线（AST/源码级） ----------------
src_app = (BASE / "app.py").read_text(encoding="utf-8-sig")
tree = ast_app = __import__("ast").parse(src_app)

fns = {n.name: n for n in tree.body if isinstance(n, __import__("ast").FunctionDef)}
ck("_chat_gen_worker" in fns, "后台生成 worker 存在")
ck("_chat_gen_lock" in src_app and "_chat_gen_pending" in src_app,
   "同会话并发守卫（lock + pending set）")
wsrc = __import__("ast").get_source_segment(src_app, fns["_chat_gen_worker"])
ck("finally" in wsrc and "discard" in wsrc, "worker 的 finally 保证释放 pending")

send_fn = fns.get("chat_send")
ck(send_fn is not None, "chat_send 端点存在")
ssrc = __import__("ast").get_source_segment(src_app, send_fn)
ck('"mode": "async"' in ssrc and '"pending": True' in ssrc, "立即返回 mode=async")
ck("上一条回复还在生成中" in ssrc and "409" in ssrc, "同会话并发返回 409")
u_off = ssrc.find('web_chat.save_message(deps, body.sid, "user"')
t_off = ssrc.find("threading.Thread")
ck(0 < u_off < t_off, "user 行先落库再起线程（轮询才有行可等；进程死也不丢消息）")
ck("daemon=True" in ssrc and 'name="web-chat-gen"' in ssrc, "后台线程 daemon + 命名")
ck("web_chat.generate_reply(" in wsrc, "worker 调 web_chat.generate_reply")
ck("wx_chat.agent_chat" not in ssrc, "chat_send 不再同步调 agent（已移入 web_chat）")
ck('save_message(deps, body.sid, "assistant"' not in ssrc,
   "chat_send 不再落 assistant 行（由后台线程落）")

# ---------------- 3. 前端静态接线 + node --check ----------------
src_html = (BASE / "static" / "index.html").read_text(encoding="utf-8")
ck("async function chatPollReply" in src_html, "前端轮询函数存在")
ck("token !== _chatPollToken || sid !== chatSid" in src_html,
   "轮询双守卫：token + 会话切换")
ck("'&limit=6'" in src_html or "&limit=6" in src_html, "轮询只拉最近 6 行")
ck("15 * 60 * 1000" in src_html, "轮询 15 分钟上限（agent_timeout 420s + 余量）")
ck("await chatPollReply(reqSid)" in src_html, "chatSend 等待轮询完成才解锁发送按钮")
ck("const reqSid = chatSid;" in src_html, "发出时快照会话 id（防等待中切走）")
ck("chatMsgHTML(optimistic, 'chat-pending-user')" in src_html, "乐观行带固定 id")
ck("$('chat-pending-user')" in src_html, "回填按 id 定位（修旧版 find 首个 user 行的错位替换）")
ck("last.role === 'user' && fresh" in src_html, "重开会话自动续轮询（最后一行是 user）")
ck("12 * 60 * 1000" in src_html, "自动续轮询只认 12 分钟内的 user 行尾")
ck("parts.push(chatMsgHTML" not in src_html, "旧同步双行渲染已拆除")
ck("if (chatSending) { toastErr('上一条回复还在生成中…'); return; }" in src_html,
   "等待期间再发送给提示而非静默忽略")

# node --check 两 script 块（AGENTS.md 惯例）
import tempfile
blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", src_html, re.S)
ck(len(blocks) >= 1, f"找到内联 script 块（{len(blocks)} 个）")
import subprocess
for i, block in enumerate(blocks):
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write(block)
        path = f.name
    r = subprocess.run(["node", "--check", path], capture_output=True, text=True)
    ck(r.returncode == 0, f"script 块 {i + 1} node --check 通过"
       + ("" if r.returncode == 0 else "：" + r.stderr[:300]))

print(f"web_chat_async_test: {N}/{N} 全过")
