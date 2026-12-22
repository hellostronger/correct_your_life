"""模型调用层（model_client.py）—— 全项目「调模型」的唯一出口。

为什么要单独抽一个模块（2026-12-21）
------------------------------------
调模型这件事以前散在三个地方，各自决定「用哪个端点、哪个模型名、超时多久、
失败了怎么办」：

  - llm_advisor.py：提款建议、报告抽取；
  - wx_chat.py：微信闲聊回退的单轮 LLM；
  - nanobot（独立进程）：agent 那一侧，自己带一套 provider 配置。

换一个模型要改一堆地方，出了问题也只能靠翻日志猜「这次到底走的哪个模型」。

现在收口成一层：

    业务层   llm_advisor.ask_advice / wx_chat 的回退 / 模拟盘决策 …
                ↓ 只问「给我一段文本」
    本模块   端点解析 → 协议适配 → 档位选模型 → 失败分类 → 换端点 → 记状态
                ↓
    SDK/HTTP anthropic SDK（Anthropic 协议） / requests（OpenAI 兼容）

**两个端点是这套设计的关键**：

    主端点   MiniMax 订阅端点，Anthropic 协议（/v1/messages）
    备端点   自建 New API 网关（http://101.43.25.101:3000/v1），OpenAI 兼容协议

两边的协议、模型名、令牌**都不一样**（以前这些差异只写在注释里），
现在由本模块统一处理：**主端点失败 → 自动切备端点重试一次 → 都失败才抛错**。

对外只暴露三样东西：

    ask(system, user, task=...)   调一次模型，拿一段文本
    status()                      当前生效的端点/模型/档位/最后一次失败原因（脱敏）
    load_conf() / save_conf()     读写 config.yaml 的 llm 段

配置在 config.yaml 的 llm 段（网页「⚙️ 调度 → 🧩 完整配置」可改）：

    llm:
      enabled: true
      api_key: '…'                  # 主端点令牌
      base_url: 'https://api.minimax.cn/anthropic'
      protocol: 'anthropic'         # anthropic | openai
      model: 'MiniMax-M3.1-Flash'
      tiers: {fast: '', standard: '', deep: ''}
      fallback_base_url: 'http://101.43.25.101:3000/v1'
      fallback_model: '…'
      fallback_api_key: '…'
"""

import os
import threading
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.yaml"

# ---------------- 配置 ----------------

DEFAULT_LLM_CONF = {
    "enabled": False,
    "api_key": "",
    "base_url": "",        # 留空 = Anthropic 官方端点；代理/网关在此填
    # 协议：anthropic（默认，走 Anthropic SDK /v1/messages）| openai
    # （走 OpenAI 兼容 /v1/chat/completions——MiniMax 官方 api.minimax.cn 是这种，
    #  2026-12-02 直连 MiniMax 时必须显式指定，否则 Anthropic SDK 打过去 404）
    "protocol": "anthropic",
    "model": "",           # 留空 = 沿用 config.yaml；两处都没有则调用时报错
    "auto_advice": False,  # 盘后里程碑推送后自动补一条 AI 建议（每日至多一次）
    # 全局输出长度上限（2026-10-11 加）。以前是各调用点各自写死
    # —— paper_trading 1500 / debate 800~1500 / daily_reports 8000~28000，
    # 网页上一个都改不了。模拟盘报告被截断的根因就在这：实测 35 篇买入报告里
    # 32 篇结尾卡在半个字上（3187 字那篇停在「…今日成交量为5日均量的0.6倍，属」）。
    #
    # 为什么统一取 8000：**max_tokens 是上限不是消耗**，成本按实际输出 token 计。
    # 调大不会让短输出（交易员 JSON 只有 250 字）变长变贵，只让本来就该写完的长文
    # 写完。各调用点仍可显式传值覆盖（日报续写就翻倍重试），但不再各写各的常量。
    # 2026-12-02：模型换成 MiniMax-M3.1-Flash（百万上下文），输出上限探测到
    # >=256K 不报错。默认拉到 128K：日报/建议都用不完，且过大上限在部分网关
    # 会被拒（探测 262144 也通过，确有需要再往上调）。
    "max_tokens": 131072,
    # 客户端超时（2026-10-13 加）。原来**写死 120 秒**，而网关在高峰会退化到
    # 单次 46~360 秒 —— 实测当日 glm-5.3-flash 46.4s、nemotron-ultra 52.2s、
    # gpt-oss-20b 148.6s、kimi-k3 361s 直接超时，于是模拟盘决策成片报
    # `APITimeoutError`（**决策失败 = 这只票这轮没有决策**，不是降级成 hold）。
    # 超时是「等多久才放弃」，不是「限制模型输出」——放宽它不会让输出变长变贵，
    # 只让本来能算完的请求别半路被砍。按 AGENTS.md「效果优先」，宁等也不要失败。
    "timeout": 420,
    # 模型分级（2026-10-13）。空 = 沿用上面的 model。
    # 分级的前提是每档模型都**实测可用** —— 网关 99 个模型里多数已 404
    # （NIM 部署被删），详见 AGENTS.md「模型分级」。
    "tiers": {"fast": "", "standard": "", "deep": ""},
    # 兜底端点（第二端点）。三个键都留空 = 不启用兜底，行为与以前逐字节一致。
    # 典型是自建 New API 网关（http://101.43.25.101:3000/v1）：主端点（MiniMax
    # 订阅）一挂，微信对话和整轮报告还能由它顶上，而不是整片报错。
    "fallback_base_url": "",
    "fallback_model": "",
    "fallback_api_key": "",   # 留空 = 复用主端点的 api_key
}

# 模型分级（2026-10-13）。为什么需要：网关 99 个模型里大部分已 404，
# 且**延迟波动极大**（同一模型 1.2s~95s），所以「一个模型打天下」既慢又不稳。
# 参照 Claude Opus/Sonnet/Haiku 的分级思路，把任务按难度分档、各档绑各档模型。
#
# ⚠️ 分级的前提是**每档的模型都实测可用**：网关的 `/v1/models` 里有 ≠ 能用
# （NIM 部署被删是常态，本次 12 个候选只有 2 个活着）。所以 tier 里留空 =
# 沿用 `model`；某个档位留空时**不会**自动找替代，避免「静默降级到弱模型」。
TIERS = ("fast", "standard", "deep")

TASK_HINT = {
    # 任务 -> 建议档位（调用方传 task= 时按此解析）
    "sentiment": "fast", "filter": "fast", "classify": "fast",
    "summarize": "fast", "format": "fast", "title": "fast",
    "trader": "standard", "advice": "standard", "relevance": "standard",
    "analyst": "deep", "report": "deep", "daily": "deep", "judge": "deep",
    "reflect": "deep", "debate": "deep", "curriculum": "deep",
}


def load_conf() -> dict:
    """读 config.yaml 的 llm 段，补齐默认值（每轮现读，改配置即生效）。"""
    conf = dict(DEFAULT_LLM_CONF)
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
        if text:
            import yaml
            data = yaml.safe_load(text) or {}
            section = data.get("llm") or {}
            conf.update({k: v for k, v in section.items() if v is not None})
    except Exception:
        pass
    if not conf["api_key"]:
        conf["api_key"] = os.environ.get("ANTHROPIC_API_KEY", "")
    return conf


def render_block(conf: dict) -> str:
    """llm 段的**整块替换**模板（网页保存配置时用这个重写整段）。"""
    def q(v) -> str:
        s = str(v if v is not None else "")
        return "'" + s.replace("'", "''") + "'"   # YAML 单引号标量转义
    return "\n".join([
        "# LLM 提款建议（Anthropic Claude API；api_key 留空则读环境变量 ANTHROPIC_API_KEY）",
        "# enabled=允许网页手动生成；auto_advice=盘后里程碑提醒后自动补一条建议（每日每计划至多一次）",
        "llm:",
        f"  enabled: {str(bool(conf.get('enabled'))).lower()}",
        f"  api_key: {q(conf.get('api_key', ''))}",
        f"  base_url: {q(conf.get('base_url', ''))}",
        # protocol 也要跟着整块替换走（否则网页保存一次配置就把协议打回 anthropic，
        # MiniMax 直连会突然 404 —— 症状是「刚配好能用，改一次设置就坏」）
        f"  protocol: {q(conf.get('protocol') or 'anthropic')}",
        # 不用 `or DEFAULT_LLM_CONF['model']` 兜底：DEFAULT 已是空串，
        # 兜底只会把「配置缺失」伪装成「模型名是某个具体值」，报错时看不出真因。
        # 空就写空，下次调用会在 client 构造前明确报错。
        f"  model: {q(conf.get('model', ''))}",
        f"  auto_advice: {str(bool(conf.get('auto_advice'))).lower()}",
        # 下面这行**必须**跟着 render_block 一起加：这个函数是 llm 段的
        # **整块替换**模板，少写一行就会把用户在网页上填的 max_tokens 抹掉，
        # 而 GET 回来的还是默认值 —— 症状是「我改了没生效，重启后又变回去」。
        f"  max_tokens: {int(conf.get('max_tokens') or 131072)}",
        f"  timeout: {int(conf.get('timeout') or 420)}",
        # tiers 同理：整块替换会把档位配置整段抹掉（2026-11-05 修）。
        "  tiers:",
        *[f"    {t}: {q((conf.get('tiers') or {}).get(t) or '')}" for t in TIERS],
        # 兜底端点三键同样必须跟着整块替换走 —— 少写一行，网页保存一次配置
        # 就把兜底地址/模型/令牌抹掉，症状是「兜底看着配了却没生效」。
        f"  fallback_base_url: {q(conf.get('fallback_base_url', ''))}",
        f"  fallback_model: {q(conf.get('fallback_model', ''))}",
        f"  fallback_api_key: {q(conf.get('fallback_api_key', ''))}",
    ])


def save_conf(conf: dict) -> None:
    """把 llm 段写回 config.yaml（仿 notify 段的整块替换，其余内容原样保留）。"""
    text = CONFIG_FILE.read_text(encoding="utf-8") if CONFIG_FILE.exists() else ""
    block = render_block(conf)
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.rstrip() == "llm:"), None)
    if start is not None:
        end = len(lines)
        for j in range(start + 1, len(lines)):
            if lines[j] and not lines[j][0].isspace() and not lines[j].startswith("#"):
                end = j
                break
        while start > 0 and (lines[start - 1].startswith("#") or not lines[start - 1].strip()):
            start -= 1
        lines[start:end] = [""] + block.splitlines()
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(block.splitlines())
    CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def openai_base(base_url: str) -> str:
    """把 base_url 归一成 **OpenAI 兼容根**（不带 /v1）。

    为什么需要（2026-12-13 实测）：MiniMax 订阅端点的 base 是
    `https://api.minimax.cn/anthropic`（Anthropic 协议，文本走 /v1/messages），
    但**图片识别**（/v1/chat/completions）与**公众号 embedding**（/v1/embeddings）
    走的是 OpenAI 兼容路径，根在 `https://api.minimax.cn`。
    直接拿 base_url 拼会打成 .../anthropic/v1/chat/completions -> 404。

    旧网关（101:3000）时代 base_url 就是根，所以没人踩到这条 —— 迁移到订阅端点才暴露。
    """
    b = str(base_url or "").strip().rstrip("/")
    if b.endswith("/anthropic"):
        b = b[: -len("/anthropic")].rstrip("/")
    if b.endswith("/v1"):
        b = b[: -len("/v1")].rstrip("/")
    return b


def mask_key(key: str) -> dict:
    """给 GET 接口用：不回显完整 key，只报是否已配置 + 尾 4 位。"""
    return {"has_key": bool(key), "key_tail": key[-4:] if key else ""}


def model_for(task: str, conf: dict) -> str:
    """按任务档位取模型名；档位未配置则回落到 `conf["model"]`。"""
    tiers = {k: (v or "").strip() for k, v in (conf.get("tiers") or {}).items()
             if isinstance(v, str)}
    tier = (tiers.get(task) or "").strip()
    if tier:
        return tier
    hinted = TASK_HINT.get(task)
    if hinted:
        tier = (tiers.get(hinted) or "").strip()
        if tier:
            return tier
    return (conf.get("model") or "").strip()


def describe_tiers(conf: dict | None = None) -> str:
    """人可读的档位表（端点/日志用，避免「配置了但看不出走哪档」）。"""
    c = conf or load_conf()
    tiers = c.get("tiers") or {}
    lines = ["默认模型: %s" % (c.get("model") or "(未配置)")]
    for k in TIERS:
        lines.append("  %-9s -> %s" % (k, tiers.get(k) or "(沿用默认)"))
    return "\n".join(lines)


# ---------------- 端点 ----------------

class ModelError(RuntimeError):
    """带分类的调用失败。

    `code` 决定上层怎么措辞（额度不足 vs 超时 vs 服务挂了，用户看到的文案不同），
    也决定要不要换端点。继承 RuntimeError 是为了不破坏既有调用点的 except 写法。
    """

    def __init__(self, message: str, code: str = "error", endpoint: str = ""):
        super().__init__(message)
        self.code = code
        self.endpoint = endpoint


class Endpoint:
    """一个可调用的模型端点（主端点或备端点）。

    把「协议 / 地址 / 令牌 / 模型名 / 超时」打包成一个对象，是因为这五件事
    必须**成对**存在：换了协议忘了换地址 = 404；换了端点忘了换模型名 = 404；
    换了端点还带主端点的令牌 = 401。以前这些是散在调用点的。
    """

    def __init__(self, name: str, base_url: str, protocol: str, api_key: str,
                 model: str, timeout: float = 420.0, max_tokens: int = 131072):
        self.name = name
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.protocol = (protocol or "anthropic").strip().lower()
        self.api_key = str(api_key or "").strip()
        self.model = str(model or "").strip()
        self.timeout = timeout
        self.max_tokens = max_tokens

    @property
    def label(self) -> str:
        return "%s(%s @ %s)" % (self.name, self.model or "-", self.base_url or "官方端点")

    def public(self) -> dict:
        """脱敏后的描述（给 /api/model/status 用，不回显令牌本体）。"""
        d = {"name": self.name, "base_url": self.base_url, "protocol": self.protocol,
             "model": self.model, "timeout": self.timeout}
        d.update(mask_key(self.api_key))
        return d


def _timeout_of(conf: dict) -> float:
    try:
        return float(conf.get("timeout") or 0) or 420.0
    except (TypeError, ValueError):
        return 420.0


def _max_tokens_of(conf: dict) -> int:
    try:
        return int(conf.get("max_tokens") or 0) or 131072
    except (TypeError, ValueError):
        return 131072


def primary_endpoint(conf: dict, model: str = "", max_tokens: int = 0) -> Endpoint:
    """主端点 = config.yaml llm 段本身。"""
    return Endpoint("primary", conf.get("base_url") or "", conf.get("protocol") or "anthropic",
                    conf.get("api_key") or "", model or (conf.get("model") or ""),
                    _timeout_of(conf), max_tokens or _max_tokens_of(conf))


# 兜底端点的 max_tokens 上限：网关比 Anthropic 官方端点严，主端点的 131072
# 直接打过去有被拒的风险（超上限报错），压到 32K 够写报告。
_FALLBACK_MAX_TOKENS = 32768


def fallback_endpoint(conf: dict, max_tokens: int = 0) -> Endpoint | None:
    """备端点 = 自建 New API 网关（http://101.43.25.101:3000/v1 那种）。

    没配 fallback_base_url / fallback_model 就返回 None = 不启用兜底。

    三条约束（都是踩过的坑）：
    1. **协议要换**：网关走 OpenAI 兼容 /v1/chat/completions；拿主端点的
       Anthropic 协议打过去必然 404。
    2. **tiers 要清空**：档位里写的是**主端点**的模型名，在网关里大概率不存在；
       不清空的话 task= 档位会把模型换成主端点的名字 → 404。
    3. **令牌独立**：网关的令牌与主端点不是一个，用 fallback_api_key；
       留空才复用主端点的 api_key（同一套网关时才成立）。
    """
    base = str(conf.get("fallback_base_url") or "").strip()
    model = str(conf.get("fallback_model") or "").strip()
    if not base or not model:
        return None
    key = str(conf.get("fallback_api_key") or "").strip() or str(conf.get("api_key") or "").strip()
    if not key:
        return None
    mt = max_tokens or _max_tokens_of(conf)
    return Endpoint("fallback", base, "openai", key, model, _timeout_of(conf),
                    min(mt, _FALLBACK_MAX_TOKENS))


# ---------------- 错误分类 ----------------

# 额度/欠费类关键词（与 wx_chat._is_quota_error 同一套词表）。
_QUOTA_PAT = ("out of quota", "in arrears", "insufficient_quota", "insufficient credits",
              "exceeded your current quota", "credit balance too low", "payment required",
              "token plan", "用量上限", "额度", "rate_limit_error", "ratelimiterror", "429")


def classify_error(exc: Exception, status_code: int = 0) -> str:
    """把异常归成几个码：timeout / down / auth / quota / model / empty / error。

    为什么要分类：微信侧要区分「额度用完了」（用户该充钱）和「我这儿想不出来」
    （重试有用）；网页侧要能一眼看出是**谁的锅**（主端点还是兜底端点）。
    """
    name = type(exc).__name__
    if name in ("ReadTimeout", "ConnectTimeout", "Timeout", "TimeoutError",
                "ReadTimeoutError", "APITimeoutError"):
        return "timeout"
    if isinstance(exc, TimeoutError):     # 内置 TimeoutError（socket 超时）
        return "timeout"
    if name in ("ConnectionError", "NewConnectionError", "ProxyError", "SSLError"):
        return "down"
    if status_code in (401, 403):
        return "auth"
    text = str(exc).lower()
    if status_code == 429 or any(p in text for p in _QUOTA_PAT):
        return "quota"
    if status_code == 404 or ("model" in text and "not found" in text):
        return "model"
    if "empty content" in text or "空内容" in text:
        return "empty"
    return "error"


# ---------------- 两种协议的调用 ----------------

def _call_anthropic(ep: Endpoint, system: str, user: str, max_tokens: int,
                     thinking: bool) -> str:
    """Anthropic 协议（/v1/messages）。

    降级策略：带 thinking/betas/fallbacks 的完整特性**仅 Anthropic 官方端点**
    支持，代理网关（配了 base_url）会挂到超时 —— 所以有 base_url 时直接走
    最简调用，不做无谓的尝试。
    """
    client_kwargs = {"api_key": ep.api_key, "timeout": ep.timeout, "max_retries": 2}
    if ep.base_url:
        client_kwargs["base_url"] = ep.base_url
    try:
        from anthropic import Anthropic
    except ImportError as exc:
        raise ModelError("anthropic SDK 未安装：pip install 'anthropic>=1.5'",
                         code="config", endpoint=ep.label) from exc
    client = Anthropic(**client_kwargs)
    messages = [{"role": "user", "content": user}]
    msg = None
    errors = []
    attempts = []
    if thinking and not ep.base_url:
        attempts.append(("full", dict(thinking={"type": "adaptive"},
                                      betas=["server-side-fallback-2026-07-01"],
                                      fallbacks="default")))
    attempts.append(("basic", None))
    for label, kwargs in attempts:
        try:
            if label == "full":
                # betas/fallbacks 仅 beta.messages 命名空间支持（SDK 1.5 实测）
                msg = client.beta.messages.create(model=ep.model, max_tokens=max_tokens,
                                                  system=system, messages=messages, **kwargs)
            else:
                msg = client.messages.create(model=ep.model, max_tokens=max_tokens,
                                             system=system, messages=messages)
            break
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
    if msg is None:
        last = errors[-1] if errors else "unknown"
        code = classify_error(Exception(last))
        raise ModelError("Claude API 调用失败: %s" % " | ".join(errors),
                         code=code, endpoint=ep.label)
    if msg.stop_reason == "refusal":
        raise ModelError("请求被安全策略拒绝（stop_reason=refusal）",
                         code="refusal", endpoint=ep.label)
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    if not text:
        raise ModelError(
            "Claude 返回空内容（stop_reason=%s）。%s"
            % (msg.stop_reason,
               ("⚠ 这是**推理模型把 max_tokens 花在思考上**了，不是内容被截断 —— "
                "实测 gpt-oss-20b / glm-5.3-flash / nemotron-3.5-lightning 在 "
                "max_tokens=200 的短任务上全部返回空内容；MiniMax-M3.1-Flash 同理"
                "（2026-12-13 实测：max_tokens=2000 的风控仲裁任务思考花光 → 空内容）。"
                "调大 max_tokens 即可。"
                if msg.stop_reason == "max_tokens" else "")),
            code="empty", endpoint=ep.label)
    return text


def _call_openai(ep: Endpoint, system: str, user: str, max_tokens: int) -> str:
    """OpenAI 兼容协议（/v1/chat/completions）。

    2026-12-02：MiniMax 官方 https://api.minimax.cn/v1 是 OpenAI 兼容端点，
    Anthropic SDK 打过去不通，所以走这条分支。响应形状：
    {"choices":[{"message":{"content":"..."},"finish_reason":"stop"}]}
    """
    base = ep.base_url
    if not base:
        raise ModelError("OpenAI 兼容协议必须配置 base_url（如 https://api.minimax.cn/v1）",
                         code="config", endpoint=ep.label)
    url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    headers = {"Authorization": f"Bearer {ep.api_key}",
               "Content-Type": "application/json"}
    body = {"model": ep.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": max_tokens}
    try:
        import requests
        resp = requests.post(url, headers=headers, json=body, timeout=ep.timeout,
                             proxies={"http": None, "https": None})
    except Exception as exc:
        raise ModelError("OpenAI 兼容接口请求失败: %s: %s" % (type(exc).__name__, exc),
                         code=classify_error(exc), endpoint=ep.label) from exc
    if resp.status_code >= 400:
        raise ModelError("OpenAI 兼容接口 %s: %s" % (resp.status_code, resp.text[:400]),
                         code=classify_error(Exception(resp.text[:400]), resp.status_code),
                         endpoint=ep.label)
    try:
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        text = str((choice.get("message") or {}).get("content") or "").strip()
        finish = choice.get("finish_reason")
    except Exception as exc:
        raise ModelError("OpenAI 兼容接口返回解析失败: %s" % exc,
                         code="badjson", endpoint=ep.label) from exc
    if not text:
        raise ModelError(
            "OpenAI 兼容接口返回空内容（finish_reason=%s）。%s"
            % (finish,
               "⚠ 推理模型可能把 max_tokens 花在思考上，调大 max_tokens 即可。"
               if finish == "length" else ""),
            code="empty", endpoint=ep.label)
    return text


def _dispatch(ep: Endpoint, system: str, user: str, max_tokens: int,
              thinking: bool) -> str:
    if ep.protocol == "openai":
        return _call_openai(ep, system, user, max_tokens)
    return _call_anthropic(ep, system, user, max_tokens, thinking)


# ---------------- 调用入口 ----------------

_STATE = {"calls": 0, "fallback_used": 0, "last_failure": None, "last_success": None}


def _record_success(ep: Endpoint) -> None:
    _STATE["calls"] += 1
    _STATE["last_success"] = {"endpoint": ep.label, "model": ep.model,
                              "at": datetime.now().strftime("%m-%d %H:%M:%S")}


def _record_failure(ep: Endpoint, exc: Exception) -> None:
    code = getattr(exc, "code", "error")
    _STATE["calls"] += 1
    _STATE["last_failure"] = {"endpoint": ep.label, "model": ep.model, "code": code,
                              "error": str(exc)[:200],
                              "at": datetime.now().strftime("%m-%d %H:%M:%S")}


def ask(system: str, user: str, conf: dict | None = None,
        max_tokens: int = 0, thinking: bool = True, task: str = "") -> str:
    """调模型拿一段文本。**全项目调模型的唯一入口**。

    `task` = 任务档位（`fast`/`standard`/`deep`，见 `model_for`）：给了就按档位换模型，
    **不给则行为与以前完全一致**（用 `conf["model"]`），所以老调用点零改动。

    `max_tokens=0` = 读 config.yaml `llm.max_tokens`（全局唯一，默认 8000）。
    传正数 = 本次调用显式覆盖（日报续写翻倍重试就是这么用的）。

    **主端点失败 → 自动切兜底端点**：主端点抛异常（超时 / 额度 / 404 / 空内容）时，
    若配了 `fallback_base_url` + `fallback_model`，就用兜底端点**重试一次**；
    两端都失败才抛错，错误里同时带两边的原因。没配兜底 = 行为与以前一致。
    """
    conf = conf or load_conf()
    if task:
        picked = model_for(task, conf)
        if picked and picked != (conf.get("model") or ""):
            conf = dict(conf)
            conf["model"] = picked
    if not max_tokens:
        max_tokens = _max_tokens_of(conf)
    if not conf.get("api_key"):
        raise ModelError("未配置 Anthropic API key（config.yaml llm.api_key "
                         "或环境变量 ANTHROPIC_API_KEY）", code="config")
    if not (conf.get("model") or "").strip():
        # 空模型名会在 SDK 里变成一个必然 404/400 的请求，而错误信息只说
        # 「模型不存在」，完全指不到「配置里模型名是空的」这个真因。这里提前拦。
        raise ModelError(
            "未配置模型名（config.yaml llm.model）。"
            + ("当前 base_url 指向自建网关，模型名必须是网关支持的名字，"
               "不是 Anthropic 官方模型名。" if conf.get("base_url")
               else "留空会走到 Anthropic 官方端点，请填官方模型名。"),
            code="config")
    ep = primary_endpoint(conf, max_tokens=max_tokens)
    try:
        text = _dispatch(ep, system, user, max_tokens, thinking)
    except ModelError as exc:
        _record_failure(ep, exc)
        fb = fallback_endpoint(conf, max_tokens=max_tokens)
        if fb is None:
            raise
        print("[model] 主端点失败，切兜底端点 %s：%s" % (fb.label, exc), flush=True)
        try:
            text = _dispatch(fb, system, user, max_tokens, thinking)
        except ModelError as exc2:
            _record_failure(fb, exc2)
            raise ModelError("主端点与兜底端点都失败：%s | 兜底：%s" % (exc, exc2),
                             code="both", endpoint=fb.label)
        _STATE["fallback_used"] += 1
        _record_success(fb)
        return text
    _record_success(ep)
    return text


def status(conf: dict | None = None) -> dict:
    """当前生效的端点/模型/档位 + 最后一次成功/失败（脱敏）。

    给网页「⚙️ 调度」页或 `GET /api/model/status` 用：不用翻日志就知道
    「现在走的是哪个模型」「上次为什么失败」「兜底有没有接管过」。
    """
    c = conf or load_conf()
    primary = primary_endpoint(c)
    fb = fallback_endpoint(c)
    return {
        "primary": primary.public(),
        "fallback": (fb.public() if fb else None),
        "fallback_enabled": bool(fb),
        "tiers": {t: ((c.get("tiers") or {}).get(t) or "") for t in TIERS},
        "protocol": primary.protocol,
        "calls": _STATE["calls"],
        "fallback_used": _STATE["fallback_used"],
        "last_success": _STATE["last_success"],
        "last_failure": _STATE["last_failure"],
        "updated_at": datetime.now().strftime("%m-%d %H:%M:%S"),
    }


# ---------------- 上游模型列表（2026-11-05） ----------------
# 网页上「模型」字段以前只能手填上游的模型 id，写错一个字就是 404。
# 这里改成从上游拉一次 /v1/models 让前端做成下拉。
#
# 注意：/v1/models 列出的 ≠ 可用（网关里大量 NIM 部署被删 / 已 EOL，
# GET 列表本身不碰任何付费通道）。列表只做「减少手填错误」，
# 不做「这个模型一定能调通」的保证 —— 可用性以实跑为准。

_MODELS_CACHE: dict = {"key": None, "ts": 0.0, "value": None}
_MODELS_CACHE_TTL = 120  # 秒：列表不常变，缓存两分钟免得每次点都打上游


def _models_url_and_headers(base_url: str, api_key: str) -> tuple[str, dict]:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        # Anthropic 官方：/v1/models 需要 x-api-key + anthropic-version
        return "https://api.anthropic.com/v1/models", {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
    url = base + ("/models" if base.endswith("/v1") else "/v1/models")
    # OpenAI 风格网关一般只要 Bearer；x-api-key 也带上，兼容只认官方头的代理
    return url, {"Authorization": f"Bearer {api_key}", "x-api-key": api_key}


def list_models(conf: dict | None = None, refresh: bool = False) -> dict:
    """拉上游 /v1/models，返回 {ok, models:[{id, owned_by?, endpoint_types?}], ...}。"""
    c = conf or load_conf()
    key = (c.get("api_key") or "").strip()
    if not key:
        return {"ok": False, "error": "未配置 API key（config.yaml llm.api_key "
                "或环境变量 ANTHROPIC_API_KEY）", "models": [], "count": 0}
    base_url = (c.get("base_url") or "").strip()
    cache_key = (base_url, key[-8:])
    now = time.time()
    if (not refresh and _MODELS_CACHE["value"] is not None
            and _MODELS_CACHE["key"] == cache_key
            and (now - _MODELS_CACHE["ts"]) < _MODELS_CACHE_TTL):
        return {**_MODELS_CACHE["value"], "cached": True}
    url, headers = _models_url_and_headers(base_url, key)
    try:
        import requests
        r = requests.get(url, headers=headers, timeout=20,
                         proxies={"http": None, "https": None})
    except Exception as exc:
        return {"ok": False, "error": "拉取失败: %s: %s" % (type(exc).__name__, exc),
                "models": [], "count": 0, "url": url}
    if r.status_code != 200:
        return {"ok": False, "error": "上游返回 %s: %s" % (r.status_code, r.text[:200]),
                "models": [], "count": 0, "url": url}
    try:
        j = r.json()
    except Exception as exc:
        return {"ok": False, "error": "上游返回的不是 JSON（网关可能改了 /v1/models 的形态）",
                "models": [], "count": 0, "url": url}
    raw = j.get("data")
    if raw is None:
        raw = j.get("models")  # 个别网关用 {models: [...]}
    if not isinstance(raw, list):
        return {"ok": False, "error": "上游 JSON 里找不到模型数组（data/models 都不存在）",
                "models": [], "count": 0, "url": url}
    models = []
    for m in raw:
        if isinstance(m, str):
            mid = m.strip()
            entry = {"id": mid}
        elif isinstance(m, dict):
            mid = str(m.get("id") or m.get("name") or "").strip()
            if not mid:
                continue
            entry = {"id": mid}
            own = m.get("owned_by")
            if own:
                entry["owned_by"] = str(own)
            et = m.get("supported_endpoint_types")
            if isinstance(et, list):
                entry["endpoint_types"] = [str(x) for x in et]
        else:
            continue
        models.append(entry)
    models.sort(key=lambda m: m["id"])
    value = {"ok": True, "models": models, "count": len(models),
             "cached": False, "url": url,
             "fetched_at": datetime.now().isoformat(timespec="seconds")}
    _MODELS_CACHE.update({"key": cache_key, "ts": now, "value": value})
    return value


# ---------------- 上游「它自己配的那个模型名」 ----------------

_AGENT_MODEL_CACHE: dict = {"ts": 0.0, "model": ""}
_AGENT_MODEL_CACHE_LOCK = threading.Lock()


def resolve_model_name(base_url: str, cached: str = "", ttl: int = 300) -> str:
    """问上游 /v1/models 要「**它自己配置里那个**模型名」（带缓存）。

    为什么需要：OpenAI 兼容端点（nanobot、New API 网关）常常**只认自己配的
    那一个模型名**，传别的直接 400/404（nanobot 就是这样）。所以要先问一次，
    问到就缓存（默认 300 秒）。

    以前这段逻辑在 wx_chat 里自己写了一份；调模型的地方统一一处，就搬到这里。
    """
    name = str(cached or "").strip()
    if name:
        return name
    with _AGENT_MODEL_CACHE_LOCK:
        if (_AGENT_MODEL_CACHE["model"]
                and time.time() - _AGENT_MODEL_CACHE["ts"] < ttl):
            return _AGENT_MODEL_CACHE["model"]
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    try:
        import requests
        r = requests.get(base + "/v1/models", timeout=10,
                         proxies={"http": None, "https": None})
        items = (r.json().get("data") or []) if r.status_code == 200 else []
        model = str((items[0] or {}).get("id") or "").strip() if items else ""
    except Exception:
        return ""
    if model:
        with _AGENT_MODEL_CACHE_LOCK:
            _AGENT_MODEL_CACHE.update({"ts": time.time(), "model": model})
    return model
