# -*- coding: utf-8 -*-
"""把 app.py 里的**事件日历接线**幂等地重放一遍（防并发会话覆盖工作区）。

背景：app.py 是共享文件 —— 并发会话在 101 上连续发版、整目录 COPY，
有可能把工作区的 app.py 换回它自己那一版 ⇒ 我加的三处接线（import /
init_db 建表 / /api/event-calendar）就没了。

这个脚本**只做加法**：先查标记，不在才插；已存在就什么都不做。
可重复跑，幂等。
"""
from __future__ import annotations

import io
import pathlib
import sys

APP = pathlib.Path(__file__).resolve().parent.parent / "app.py"   # 脚本在 scripts/ 下，app.py 在其上一级

IMPORT_OLD = "import etf_flows\nimport factor_api"
# 🔴 防御式导入（2026-12-28 改）：app.py 在 import 期就跑 init_db，模块缺失 =
#    ImportError 冒泡 = **整个服务起不来**。镜像可能是从 git 取文件构建的，
#    本地未提交的新模块不会跟着进去 ⇒ 这里绝不能硬 import。
IMPORT_NEW = (
    "import etf_flows\nimport factor_api\n\n"
    "# 事件日历模块（2026-12-28）。\n"
    "# 🔴 **必须防御式导入**：app.py 在 import 期就会跑 init_db，模块一旦缺失 =\n"
    "#    ImportError 冒泡 = **整个服务起不来**（端口不通，比少一个接口严重得多）。\n"
    "#    镜像可能是从 git 取文件构建的，本地未提交的新模块不会跟着进去 ⇒ 这里不能硬 import。\n"
    "try:\n"
    "    import event_calendar\n"
    "except Exception as _evc_exc:            # noqa: BLE001\n"
    "    event_calendar = None\n"
    "    print(f\"[app] 事件日历模块不可用（非致命，接口将不可用）: {_evc_exc}\", flush=True)"
)

INIT_OLD = "        _migrate_json_if_any()\n        _migrate_ts_columns()"
INIT_NEW = ("        _migrate_json_if_any()\n        _migrate_ts_columns()\n"
            "        # 事件日历表（2026-12-28）：模型「发布/开源/权重可下载/仓库上线」事件，\n"
            "        # 每条带**原链接**与**页面上的原发稿时刻**（用户要求「后面保留原链接」）。\n"
            "        # 建表失败不阻断启动（幂等，下次启动补建）；每条 DDL 自己带 lock_timeout。\n"
            "        try:\n"
            "            with get_conn() as econn:\n"
            "                event_calendar.ensure_table(econn)\n"
            "        except Exception as exc:\n"
            "            print(f\"[init_db] 事件日历建表失败（非致命）: {exc}\", flush=True)")

API_OLD = '@app.post("/api/news/fetch")'
API_NEW = '''@app.get("/api/event-calendar")
def list_event_calendar(code: str = "", limit: int = 100):
    """事件日历（模型发布/开源/权重可下载/仓库上线）——**每条带原链接与原发稿时刻**。

    口径分开存（用户 2026-12-28 定调）：市场交易的是「仓库先出现」这个预期，
    而「权重真能下载」当天反而可能暴跌 ⇒ 四种口径必须能分开查。
    返回里 publish_raw = 页面上的原发稿时刻原文，time_source = 这个时刻从哪儿来，
    source_url = 原链接（一手来源：官方博客 / GitHub / HF / 交易所报道）。
    event_time 拿不到精确时刻时是 null（不编时刻）。
    """
    try:
        with get_conn() as conn:
            rows = event_calendar.list_events(conn, code=code, limit=limit)
    except Exception as exc:                                # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200], "events": [], "count": 0}
    data = event_calendar.to_jsonable(rows)
    return {"ok": True, "count": len(data), "events": data}


@app.post("/api/news/fetch")'''


def main() -> int:
    src = APP.read_text(encoding="utf-8")
    acts = []
    if "import event_calendar" not in src:
        if IMPORT_OLD not in src:
            print("!! 找不到 import 锚点，人工处理"); return 2
        src = src.replace(IMPORT_OLD, IMPORT_NEW, 1); acts.append("import")
    if "event_calendar = None" not in src and "import event_calendar" in src:
        print("⚠ app.py 里是硬 import —— 改成防御式导入")
    if "event_calendar.ensure_table" not in src:
        if INIT_OLD not in src:
            print("!! 找不到 init_db 锚点，人工处理"); return 2
        src = src.replace(INIT_OLD, INIT_NEW, 1); acts.append("init_db")
    if "def list_event_calendar" not in src:
        if API_OLD not in src:
            print("!! 找不到 API 锚点，人工处理"); return 2
        src = src.replace(API_OLD, API_NEW, 1); acts.append("api")
    if not acts:
        print("app.py 接线已完整，无需改动")
        return 0
    APP.write_text(src, encoding="utf-8", newline="\n")
    print("已重放: %s" % ", ".join(acts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
