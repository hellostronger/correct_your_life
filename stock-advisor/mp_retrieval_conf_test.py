"""mp_retrieval 配置与向量通道的离线测试：不联网、不连 Milvus、不调真模型。

覆盖：
1. **load_conf 真的读到 config.yaml 的 mp_retrieval 段** —— 回归测试。
   原来写的是 `(BASE_DIR / "config.yaml")`，而 BASE_DIR 是 **str**，
   这一行必抛 TypeError，又被 `except: pass` 静默吞掉：
   **整个 mp_retrieval 配置段从来没生效过**（一直跑的是内置 DEFAULTS）。
   为什么没人发现：DEFAULTS 与 config.example.yaml 的值几乎一样。
2. **向量通道独立于聊天通道**：embedding/rerank 用 101 网关的 bge-m3，
   聊天模型走主端点（供应商可换：MiniMax / Step / 网关）—— 两套端点互不牵连。
   模型名口径只对**入 git 的 config.ci.yaml** 做断言；本地 config.yaml 会变，
   只断结构。
3. **「HTTP 200 但没数据」必须报错**：MiniMax 的 /v1/embeddings 用
   200 + {"vectors": null} 表达错误；不检查就会静默返回零向量。

跑法：cd stock-advisor && python mp_retrieval_conf_test.py
"""
import sys
import tempfile
from pathlib import Path

import mp_retrieval as mr

N = 0
FAILS = []
ROOT = Path(__file__).resolve().parent


def ck(cond, label):
    global N
    N += 1
    if cond:
        print(f"  ok {N}: {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {N}: {label}")


def main():
    # ---------- 1. load_conf 真的读配置（回归） ----------
    tmp = tempfile.mkdtemp(prefix="mpret_conf_")
    Path(tmp, "config.yaml").write_text(
        "mp_retrieval:\n"
        "  embed_base_url: 'http://gw.example:3000'\n"
        "  embed_api_key: 'sk-test'\n"
        "  topk: 9\n",
        encoding="utf-8")
    old_base = mr.BASE_DIR
    mr.BASE_DIR = tmp
    try:
        c = mr.load_conf()
    finally:
        mr.BASE_DIR = old_base
    ck(c.get("embed_base_url") == "http://gw.example:3000",
       "config.yaml 的 mp_retrieval 段真的生效（曾被 str/Path TypeError + 静默 except 吞掉）")
    ck(c.get("embed_api_key") == "sk-test", "embed_api_key 也从配置读到")
    ck(c.get("topk") == 9, "同段其它键也生效（topk）")
    ck(c.get("embed_model") == "bge-m3", "没配的键回落到 DEFAULTS")

    # ---------- 2. 向量通道独立于聊天通道 ----------
    ck("embed_base_url" in mr.DEFAULTS and "embed_api_key" in mr.DEFAULTS,
       "DEFAULTS 里有 embed_base_url / embed_api_key")
    src = (ROOT / "mp_retrieval.py").read_text(encoding="utf-8")
    ck('c.get("embed_base_url") or lc.get("base_url")' in src,
       "embedding 端点优先用 embed_base_url，留空才沿用 llm.base_url")
    ck('c.get("embed_api_key") or lc.get("api_key")' in src,
       "embedding 凭据优先用 embed_api_key，留空才沿用 llm.api_key")
    ck('os.path.join(BASE_DIR, "config.yaml")' in src,
       "读配置用 os.path.join（BASE_DIR 是 str，不能用 / 拼路径）")
    ck('BASE_DIR / "config.yaml").read_text' not in src,
       "不再有 BASE_DIR / \"config.yaml\" 的 str 拼接（那行必抛 TypeError）")
    ck("except Exception:\n        pass" not in src,
       "没有静默 except: pass（读配置失败要报错，不能装作用了默认值）")
    ck("读 config.yaml 失败（用内置默认值）" in src,
       "读配置失败会打印原因")

    # ---------- 3. 「200 但没数据」必须报错 ----------
    ck("embedding 返回空" in src and "raise RuntimeError" in src,
       "端点返回 200 但没有向量时抛错（否则静默返回零向量）")
    ck('print("[mpret] embedding 失败 %s @ %s: %s"' in src,
       "失败日志带上 endpoint + model（排查要能一眼看出打到了哪个端点）")

    # ---------- 4. 聊天模型口径（配置层） ----------
    # ⚠ 本地 config.yaml **不入 git**，而且会随「换供应商」变（2026-12-23 主端点
    # 换成 Step step-3.7-flash，tiers 清空）。所以这里只断言**结构**：
    # 主模型配了没、三档键齐不齐、档位是不是自相矛盾（半填）。
    # **具体模型名钉在入 git 的 config.ci.yaml 上** —— 否则换一次模型这个测试就
    # 自己变红，闸门的信号就没了（与「写死日期的测试会 rotting」同一类病）。
    import yaml
    y = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8")) or {}
    llm = y.get("llm") or {}
    ck(str(llm.get("model") or "").strip() != "", "llm.model 已配置（非空）")
    tiers = {k: (v or "").strip() for k, v in (llm.get("tiers") or {}).items()}
    ck(set(tiers) == {"fast", "standard", "deep"},
       "llm.tiers 三档键齐全（fast/standard/deep，不多不少）")
    filled = [k for k, v in tiers.items() if v]
    ck(len(filled) in (0, 3),
       "llm.tiers 要么三档全空（所有任务走 model），要么三档全填（半填=配置含糊）")
    mp = y.get("mp_retrieval") or {}
    ck(str(mp.get("embed_base_url") or "").startswith("http"),
       "embedding 端点单独配置（101 网关），不再跟着聊天端点走")

    # CI 用的 config.ci.yaml 是入 git 的、内容确定的 —— 模型名口径钉在这里。
    ci_path = ROOT / "config.ci.yaml"
    if ci_path.exists():
        ci = yaml.safe_load(ci_path.read_text(encoding="utf-8")) or {}
        ci_llm = ci.get("llm") or {}
        ck(ci_llm.get("model") == "MiniMax-M3.1-Flash",
           "config.ci.yaml: llm.model = MiniMax-M3.1-Flash")
        ci_tiers = {k: (v or "") for k, v in (ci_llm.get("tiers") or {}).items()}
        ck(all(v == "MiniMax-M3.1-Flash" for v in ci_tiers.values()) and len(ci_tiers) == 3,
           "config.ci.yaml: llm.tiers 三档全部 = MiniMax-M3.1-Flash")

    print()
    print(f"共 {N} 项，失败 {len(FAILS)}")
    if FAILS:
        for f in FAILS:
            print("  FAIL:", f)
        print("全部失败")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
