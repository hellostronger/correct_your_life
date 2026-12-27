# -*- coding: utf-8 -*-
"""数据库连接配置（纯逻辑，不 import app、不联网）。

三个新脚本（逐票日K同步 / 新鲜度巡检）共用同一套读法：
    1) 环境变量 DB_* 优先
    2) 否则读 .env（容器里是 /opt/.env，本机是仓库根 .env）
读不到就报错，**不猜默认库** —— 连错库比连不上更坏。
"""
from __future__ import annotations

import os
import pathlib

BASE = pathlib.Path(__file__).resolve().parent.parent

_ENV_CANDIDATES = (BASE.parent / ".env", pathlib.Path("/opt/.env"))

_KEYMAP = {
    "DB_HOST": "host", "DB_PORT": "port",
    "DB_USERNAME": "user", "DB_PASSWORD": "password",
    "DB_DATABASE": "dbname",
}


def _env_file():
    for cand in _ENV_CANDIDATES:
        try:
            if cand.exists():
                return cand
        except OSError:
            continue
    return None


def load_db_conf() -> dict:
    """返回 psycopg2.connect(**conf) 可用的参数字典。"""
    conf = {
        "host": os.environ.get("DB_HOST", "127.0.0.1"),
        "port": int(os.environ.get("DB_PORT", "5432")),
        "user": os.environ.get("DB_USERNAME", "postgres"),
        "password": os.environ.get("DB_PASSWORD", ""),
        "dbname": os.environ.get("DB_DATABASE", "postgres"),
    }
    env_file = _env_file()
    if env_file is None:
        return conf
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        name = _KEYMAP.get(key.strip())
        if not name:
            continue
        val = value.strip()
        conf[name] = int(val) if name == "port" else val
    return conf
