"""risk_arbitrator.py 离线测试：全 stub，不联网、不调真 LLM、不碰真库。

覆盖：JSON 解析容错、**失败即维持**（没配/超时/解析不了/理由为空）、
放行权限、缓存、单次上限、上下文拼装。

跑法：cd stock-advisor && python risk_arbitrator_test.py
"""
import sys
from pathlib import Path

import risk_arbitrator as RA

N = 0
FAILS = []
ROOT = Path(__file__).resolve().parent

LLM_OK = {"enabled": True, "api_key": "test-key", "model": "test-model"}
FENCE = chr(96) * 3


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


def _ctx(hid="h1", code="600737", rule="R2", why="R2 浮亏禁加仓：浮亏 50.0%"):
    return RA.build_hit_context(
        {"rule": rule, "why": why, "action": "t_buy", "block": True,
         "effect": "hold"},
        {"code": code, "name": "测试股", "action": "t_buy", "shares_suggest": 100,
         "why": "高抛后回落", "shares": 1000, "cost": 20.0, "price": 10.0,
         "pnl_pct": -50.0, "weight_pct": 12.5},
        hid)


def test_parse():
    v = RA.parse_verdicts('{"verdicts":[{"id":"h1","decision":"override",'
                          '"reason":"这是主题 ETF 分散配置","risk":"注意"}]}')
    ck(v.get("h1", {}).get("decision") == "override", "正常 JSON 解析出 override")
    ck(v.get("h1", {}).get("reason") == "这是主题 ETF 分散配置", "理由原样保留")

    v2 = RA.parse_verdicts(FENCE + 'json\n{"verdicts":[{"id":"h1",'
                           '"decision":"uphold","reason":"腰斩途中"}]}\n' + FENCE)
    ck(v2.get("h1", {}).get("decision") == "uphold", "带 json 围栏也能解析")

    v3 = RA.parse_verdicts('好的，我来裁决：{"verdicts":[{"id":"h1",'
                            '"decision":"UNKNOWN","reason":"x"}]}')
    ck(v3.get("h1", {}).get("decision") == "uphold", "认不得的 decision 一律按 uphold")

    ck(RA.parse_verdicts("完全不是 JSON") == {}, "解析不了返回空 dict（上层据此维持）")
    ck(RA.parse_verdicts("") == {}, "空输出返回空 dict")


def test_fail_closed():
    RA.clear_cache()
    calls = []

    def boom(system, user, **kw):
        calls.append(1)
        raise RuntimeError("timeout")

    res = RA.arbitrate([_ctx()], {"enabled": True}, ask_fn=boom, llm_conf=LLM_OK)
    ck(res["called"] is False, "LLM 抛异常 -> 没走通（called=False）")
    ck(res["verdicts"]["h1"]["decision"] == "uphold", "LLM 抛异常 -> 维持拦截")
    ck("timeout" in res["why"], "失败原因写进 why（可查）")
    ck(len(calls) == 1, "确实尝试调用过一次")

    RA.clear_cache()
    res2 = RA.arbitrate([_ctx()], {"enabled": True},
                        ask_fn=lambda s, u, **k: "这不是 JSON",
                        llm_conf=LLM_OK)
    ck(res2["verdicts"]["h1"]["decision"] == "uphold", "输出解析不了 -> 维持拦截")
    ck(res2["called"] is True, "解析失败也算调用过（why 里说明）")

    RA.clear_cache()
    res3 = RA.arbitrate([_ctx()], {"enabled": True},
                        ask_fn=lambda s, u, **k: '{"verdicts":[{"id":"h1",'
                                                  '"decision":"override","reason":""}]}',
                        llm_conf=LLM_OK)
    ck(res3["verdicts"]["h1"]["decision"] == "uphold", "放行理由为空 -> 维持拦截")

    RA.clear_cache()
    res4 = RA.arbitrate([_ctx()], {"enabled": True},
                        ask_fn=lambda s, u, **k: '{"verdicts":[{"id":"h1",'
                                                  '"decision":"override","reason":"好"}]}',
                        llm_conf=LLM_OK)
    ck(res4["verdicts"]["h1"]["decision"] == "uphold", "放行理由太短 -> 维持拦截")

    RA.clear_cache()
    res5 = RA.arbitrate([_ctx()], {"enabled": True}, ask_fn=lambda s, u, **k: "{}",
                        llm_conf={"enabled": False, "api_key": ""})
    ck(res5["verdicts"].get("h1", {}).get("decision", "uphold") == "uphold",
       "LLM 没启用 -> 维持拦截")
    ck("LLM" in res5["why"], "没配 LLM 的原因写进 why")

    RA.clear_cache()
    res6 = RA.arbitrate([_ctx()], {"enabled": False},
                        ask_fn=lambda s, u, **k: "x", llm_conf=LLM_OK)
    ck(res6["called"] is False and not res6["verdicts"], "仲裁总开关关掉 -> 不问也不判")


def test_override():
    RA.clear_cache()
    calls = []

    def ok(system, user, **kw):
        calls.append(user)
        return ('{"verdicts":[{"id":"h1","decision":"override",'
                '"reason":"这是主题 ETF 的分散配置，浮亏来自板块系统性回撤",'
                '"risk":"若板块继续走弱则认错"}]}')

    res = RA.arbitrate([_ctx()], {"enabled": True, "allow_override": True},
                       ask_fn=ok, llm_conf=LLM_OK)
    ck(res["verdicts"]["h1"]["decision"] == "override", "理由充分 -> 放行")
    ck("风险提示" in res["verdicts"]["h1"]["reason"], "放行理由里带上 agent 的风险提示")
    ck(len(calls) == 1, "只调了一次 LLM")

    RA.clear_cache()
    res2 = RA.arbitrate([_ctx()], {"enabled": True, "allow_override": False},
                        ask_fn=ok, llm_conf=LLM_OK)
    ck(res2["verdicts"]["h1"]["decision"] == "uphold",
       "allow_override=false -> 放行被降级为维持")

    ck("R2" in calls[0] and "浮亏" in calls[0], "prompt 里带了规则与命中原因")
    ck("-50.0" in calls[0], "prompt 里带了具体数字（浮亏）")


def test_cache_and_cap():
    RA.clear_cache()
    n = []

    def ok(system, user, **kw):
        n.append(1)
        return '{"verdicts":[{"id":"h1","decision":"override","reason":"理由足够长的放行说明"}]}'

    RA.arbitrate([_ctx()], {"enabled": True}, ask_fn=ok, llm_conf=LLM_OK)
    ck(len(n) == 1, "第一次调用了一次 LLM")
    res2 = RA.arbitrate([_ctx()], {"enabled": True}, ask_fn=ok, llm_conf=LLM_OK)
    ck(len(n) == 1, "同票同规则同理由 -> 命中缓存，不再调 LLM")
    ck(res2["verdicts"]["h1"]["decision"] == "override", "缓存里的裁决原样复用")
    ck(res2["cached"] == ["h1"], "缓存命中记进 cached")

    RA.clear_cache()
    n2 = []

    def ok2(system, user, **kw):
        n2.append(1)
        return '{"verdicts":[]}'

    ctxs = [_ctx(hid="h%d" % i, code="6007%02d" % i) for i in range(5)]
    res3 = RA.arbitrate(ctxs, {"enabled": True, "max_hits_per_call": 3},
                        ask_fn=ok2, llm_conf=LLM_OK)
    ck(len(res3["skipped"]) == 2, "超出单次上限的命中被跳过")
    ck(res3["verdicts"]["h3"]["decision"] == "uphold", "超上限的按原判定维持")
    ck(res3["verdicts"]["h0"]["decision"] == "uphold", "没被裁决到的按原判定维持")


def test_context():
    c = _ctx()
    ck(c["rule"] == "R2" and c["code"] == "600737", "上下文带上规则与代码")
    ck(c["pnl_pct"] == -50.0 and c["held"] == 1000, "上下文带上持仓与浮亏")
    ck("浮亏禁加仓" in c["hit_reason"], "上下文带上命中原因原文")
    ck("禁止加仓" in c["rule_text"], "上下文带上规则条文（agent 得知道规则想防什么）")
    user = RA.build_user_prompt([c])
    ck("h1" in user and "600737" in user, "user prompt 里出现 id 与代码")


def main():
    for fn in (test_parse, test_fail_closed, test_override,
               test_cache_and_cap, test_context):
        fn()
    print()
    print(f"共 {N} 项，失败 {len(FAILS)}")
    if FAILS:
        for f in FAILS:
            print("  FAIL:", f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
