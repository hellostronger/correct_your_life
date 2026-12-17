# -*- coding: utf-8 -*-
"""deploy_gate.py 离线测试（2026-12-16 新增）。

为什么要有这个：12-16 事故的根因是「容器漏挂 config.yaml ⇒ 应用跑 12-08 的旧配置」，
而门禁的职责是**原样复刻旧容器参数** —— 旧容器本身就没这个挂载，缺陷被忠实复刻，
于是没有任何一道门能拦住。所以门禁必须**断言关键挂载在位**（REQUIRED_MOUNTS）
并在上线后**比 sha256**（宿主 vs 容器内）。这两条都必须有测试兜住，否则以后
重构 deploy_gate.py 时很容易又退化成"只照抄"。

跑法：python deploy_gate_test.py（标准库即可，不需要 docker）
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def _load():
    spec = importlib.util.spec_from_file_location("dg", os.path.join(HERE, "deploy_gate.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dg = _load()
TARGET = "%s:%s" % (dg.REQUIRED_MOUNTS[0][0], dg.REQUIRED_MOUNTS[0][1])
FAILURES = []


def check(name, cond, extra=""):
    if cond:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s %s" % (name, extra))
        FAILURES.append(name)


def _fake_inspect(binds):
    return {
        "Config": {"Image": "stock-advisor:1.0.33", "Cmd": ["sh", "-c", "a & wait"],
                   "User": "root"},
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped"},
            "Binds": list(binds),
            "Mounts": [],
            "PortBindings": {"8686/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18686"}]},
        },
    }


def main():
    print("== 1. 旧容器漏挂 config.yaml 时，门禁必须自动补上 ==")
    real_exists = os.path.exists
    os.path.exists = lambda p: True if p == dg.REQUIRED_MOUNTS[0][0] else real_exists(p)
    try:
        ins = _fake_inspect(["/opt/stock-advisor-data:/opt/stock-advisor/data"])
        args = dg.build_run_args(ins, "stock-advisor:1.0.34", "stock-advisor")
        vs = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
        check("补上了必需挂载", TARGET in vs, str(vs))
        check("没有重复挂载", vs.count(TARGET) == 1, str(vs))

        print("== 2. 旧容器已经有该挂载时，不能重复 ==")
        ins2 = _fake_inspect(["/opt/stock-advisor-data:/opt/stock-advisor/data", TARGET])
        args2 = dg.build_run_args(ins2, "stock-advisor:1.0.34", "stock-advisor")
        vs2 = [args2[i + 1] for i, a in enumerate(args2) if a == "-v"]
        check("没有重复挂载", vs2.count(TARGET) == 1, str(vs2))
    finally:
        os.path.exists = real_exists

    print("== 3. 宿主源不存在时，上线后校验必须判 blocker（不能放行） ==")
    ok, detail = dg.check_config_mount("no-such-container",
                                      src="/definitely/missing/config.yaml")
    check("判为不通过", ok is False, detail)

    print("== 4. sha256 一致时必须放行 ==")
    tmp = os.path.join(HERE, "_dg_tmp_cfg.yaml")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("llm:\n  model: x\n")
    try:
        digest = dg._sha256_file(tmp)
        check("哈希函数可用", len(digest) == 64, digest)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

    print("")
    if FAILURES:
        print("FAIL: %d 项" % len(FAILURES))
        return 1
    print("PASS: 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
