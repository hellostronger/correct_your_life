# -*- coding: utf-8 -*-
"""hk_sector.py 离线测试：全 stub，不联网、不碰真库、不 import app。

覆盖：配置合并、板块类型判定、**成分不足不给分**（不是 50 分中性）、
港股通指数必须排除、量能缺失时的权重归一、板块归属采集（假连接）。
跑法：cd stock-advisor && python hk_sector_test.py
"""
import datetime as dt
import sys
from pathlib import Path

import hk_sector as HS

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


def _days(n, start=dt.date(2026, 1, 1)):
    return [(start + dt.timedelta(days=i)).isoformat() for i in range(n)]


def _klines(spec, n=60, amount=1000.0):
    """spec: {code: (start_px, step_per_day)} -> {code: {date: {close, amount}}}"""
    days = _days(n)
    out = {}
    for code, (px, step) in spec.items():
        out[code] = {}
        for i, d in enumerate(days):
            out[code][d] = {"close": round(px + step * i, 4), "amount": amount}
    return out


# ---------------- 配置 ----------------

def test_conf():
    c = HS.conf_of(None)
    ck(c["min_members"] == 3, "默认最少成分股数 = 3")
    ck(c["weights"]["ret"] == 40 and c["weights"]["amount"] == 30
       and c["weights"]["trend"] == 10, "港股权重：涨幅40+量能30+动量10")
    ck(c["weights"]["limit_up"] == 20, "涨停家数权重保留 20（但**永不参与计算**）")
    c2 = HS.conf_of({"weights": {"ret": 50}, "min_members": 2})
    ck(c2["weights"]["ret"] == 50, "权重覆盖生效")
    ck(c2["weights"]["amount"] == 30, "权重深合并：只给一项不塌其余")
    ck(HS.conf_of(None)["weights"]["ret"] == 40, "conf_of 不污染默认值")


# ---------------- 板块类型 ----------------

def test_kind_of():
    ck(HS.kind_of("HK31", "港股通(沪)") == "index", "港股通(沪) -> index（是成分指数不是板块）")
    ck(HS.kind_of("HK32", "港股通(深)") == "index", "港股通(深) -> index")
    ck(HS.kind_of("HK21", "公用事业") == "industry", "HK21 -> industry")
    ck(HS.kind_of("HK1104", "人工智能") == "concept", "HK1104 -> concept")
    ck(HS.kind_of("HK1560", "公用事业") == "concept", "HK1560 -> concept（东财把细分也放这一段）")


# ---------------- 板块分 ----------------

def test_compute_basic():
    kl = _klines({"A": (10.0, 0.5), "B": (10.0, 0.2), "C": (10.0, 0.05)})
    mem = {"HK21": {"name": "公用事业", "kind": "industry", "codes": ["A", "B", "C"],
                    "pct": 0.53}}
    out = HS.compute_board_scores(kl, mem)
    sc = out["scores"].get("HK21")
    ck(sc is not None, "成分足够的板块出分")
    ck(sc["n_members"] == 3, "成分数记下来了")
    ck(sc["ret_long_pct"] > 0, "等权合成的板块中周期涨幅为正")
    ck(sc["weight_used"] == 80.0, "可用权重 = 涨幅40+量能30+动量10 = 80（涨停家数不计）")
    ck(any("涨停家数" in m for m in sc["missing"]), "missing 里写明缺「涨停家数」")
    ck("涨停家数" in sc["note"], "note 里写明港股口径")
    ck(0 <= sc["score"] <= 100, "分数落在 0~100")


def test_thin_board_excluded():
    kl = _klines({"A": (10.0, 0.2), "B": (10.0, 0.1)})
    mem = {"HK21": {"name": "公用事业", "kind": "industry", "codes": ["A", "B"]}}
    out = HS.compute_board_scores(kl, mem)
    ck("HK21" not in out["scores"], "成分不足 min_members 的板块**不给分**（不是给个低分）")
    ck(out["health"]["n_skipped"]["thin"] == 1, "被跳过的板块数记在 health 里")


def test_index_board_excluded():
    kl = _klines({"A": (10.0, 0.2), "B": (10.0, 0.1), "C": (10.0, 0.0)})
    mem = {"HK31": {"name": "港股通(沪)", "kind": "index", "codes": ["A", "B", "C"]}}
    out = HS.compute_board_scores(kl, mem)
    ck("HK31" not in out["scores"], "港股通(沪/深) 不参与打分")
    ck(out["health"]["n_skipped"]["index"] == 1, "index 板块被跳过的数量记下来了")


def test_amount_missing_renormalize():
    kl = _klines({"A": (10.0, 0.5), "B": (10.0, 0.2), "C": (10.0, 0.05)}, amount=None)
    for code in kl:
        for d in kl[code]:
            kl[code][d]["amount"] = None
    mem = {"HK21": {"name": "公用事业", "kind": "industry", "codes": ["A", "B", "C"]}}
    out = HS.compute_board_scores(kl, mem)
    sc = out["scores"]["HK21"]
    ck(sc["parts"]["amount"] is None, "没有成交额 -> 量能项为 None（不是 0 也不是 50）")
    ck(sc["weight_used"] == 50.0, "量能缺失后按可用权重 50 归一（涨幅40+动量10）")
    ck(any("量能" in m for m in sc["missing"]), "missing 里写明缺「量能」")
    ck(sc["score"] is not None, "量能缺失照样能出分（按可用权重归一）")


def test_pct_rank():
    ck(HS._pct_rank([1, 2, 3], 3) == 83.33, "横截面分位：最大值 ≈ 83.33")
    ck(HS._pct_rank([1, 2, 3], 1) == 16.67, "横截面分位：最小值 ≈ 16.67")
    ck(HS._pct_rank([], 1) == 0.0, "空样本分位 = 0")
    ck(HS._pct_rank([5, 5], 5) == 50.0, "全部并列 -> 50（不是极端值）")


def test_two_boards_rank():
    up = _klines({"A": (10.0, 0.2), "B": (10.0, 0.1), "C": (10.0, 0.05)})
    dn = _klines({"D": (10.0, -0.2), "E": (10.0, -0.1), "F": (10.0, -0.05)})
    kl = dict(up)
    kl.update(dn)
    mem = {"HK21": {"name": "公用事业", "kind": "industry", "codes": ["A", "B", "C"]},
           "HK4": {"name": "有色", "kind": "industry", "codes": ["D", "E", "F"]}}
    out = HS.compute_board_scores(kl, mem)
    s1 = out["scores"]["HK21"]["score"]
    s2 = out["scores"]["HK4"]["score"]
    ck(s1 > s2, "涨的板块分高于跌的板块")


# ---------------- 采集（假连接） ----------------

class _FakeCur:
    def __init__(self, conn):
        self.conn = conn
        self.last_sql = ""
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.last_sql = " ".join(str(sql).split())
        if "max(updated_at)" in self.last_sql:
            self.rows = []
        elif "sa_hk_kline" in self.last_sql:
            self.rows = [("01816",), ("09988",)]
        else:
            self.rows = []
        self.conn.executed.append((self.last_sql, args))
        self.conn.executemany_used.append(False)
        return self

    def executemany(self, sql, args_seq):
        self.last_sql = " ".join(str(sql).split())
        self.conn.executed.append((self.last_sql, list(args_seq)))
        self.conn.executemany_used.append(True)
        return self

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _FakeConn:
    def __init__(self):
        self.executed = []
        self.executemany_used = []

    def cursor(self):
        return _FakeCur(self)

    def commit(self):
        pass

    def close(self):
        pass


def test_collect_membership():
    conn = _FakeConn()
    called = []

    def fetch(code):
        called.append(code)
        return [{"code": "HK21", "name": "公用事业", "pct": 0.5},
                {"code": "HK31", "name": "港股通(沪)", "pct": 0.9}]

    res = HS.collect_membership(lambda: conn, fetch, HS.conf_of(None))
    ck(sorted(called) == ["01816", "09988"], "对库里每只港股各查一次板块归属")
    ck(res["ok"] == 2 and res["fail"] == 0, "两只都采到")
    ins = [e for e in conn.executed if e[0].startswith("INSERT INTO sa_hk_stock_boards")]
    ck(len(ins) == 2, "每只票写一次 upsert")
    ck(conn.executemany_used.count(True) == 2,
       "多行 upsert 必须用 executemany（execute(sql, list) 在 psycopg2 上会炸）")
    rows = list(ins[0][1])
    ck(rows[0][0] == "01816" and rows[0][1] == "HK21", "upsert 参数含代码与板块代码")
    ck(rows[0][4] == "industry", "HK21 判成 industry")
    ck(rows[1][1] == "HK31" and rows[1][4] == "index",
       "港股通判成 index（不会拿去打分）")


def test_collect_membership_failure_kept():
    conn = _FakeConn()
    called = []

    def fetch(code):
        called.append(code)
        if code == "01816":
            raise RuntimeError("WAF 403")
        return [{"code": "HK21", "name": "公用事业", "pct": 0.5}]

    res = HS.collect_membership(lambda: conn, fetch, HS.conf_of(None))
    ck(res["ok"] == 1 and res["fail"] == 1, "一只成功一只失败，如实计数")
    ck(res["fail"] == 1, "失败不吞")


def test_wiring():
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    ck("import hk_sector" in app, "app.py 接了 hk_sector 模块")
    ck("/api/hk-sector/boards" in app, "app.py 有港股板块端点")
    ck("sa_hk_kline" in app, "app.py 回测读 sa_hk_kline")
    ck("_hk_sector_loop" in app, "app.py 起了港股板块采集线程")
    cs = (ROOT / "config_schema.py").read_text(encoding="utf-8")
    ck('"hk_sector"' in cs, "config_schema 有 hk_sector 段")
    ck("min_members" in cs, "港股板块参数由后端下发")
    ex = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    ck("hk_sector:" in ex, "config.example.yaml 有 hk_sector 段")
    ck("limit_up" in ex, "涨停家数权重在配置里显式标注为不参与计算")


def main():
    print("=== hk_sector 离线测试 ===")
    for fn in [test_conf, test_kind_of, test_compute_basic, test_thin_board_excluded,
               test_index_board_excluded, test_amount_missing_renormalize,
               test_pct_rank, test_two_boards_rank,
               test_collect_membership, test_collect_membership_failure_kept,
               test_wiring]:
        try:
            fn()
        except Exception as exc:
            import traceback
            ck(False, f"{fn.__name__} 抛异常: {type(exc).__name__}: {exc}")
            traceback.print_exc()
    print(f"\n=== {N - len(FAILS)}/{N} 通过 ===")
    if FAILS:
        print("失败：")
        for f in FAILS:
            print("  - " + f)
        sys.exit(1)
    print("全部通过")


if __name__ == "__main__":
    main()
