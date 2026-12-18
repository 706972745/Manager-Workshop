"""config.json 读写。用户可改，插件只负责补齐默认值与校验。

所有写入都走「读-合并-写」，避免旧版本升上来时把新键冲掉。
"""

from __future__ import annotations

import json
import os
import threading

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")

DEFAULTS = {
    "policy": "ask",           # ask / auto / off
    "weightDelta": 50,         # 50 / 100 / 200，上限 200
    "askGreen": False,         # 绿色是否也要问
    "watchDirs": [],           # 预检目录，最多 3 个
    "watchEnabled": False,
    "sessionRevert": True,     # 设计软件不再活跃时还原本次启用的字体
    "redPreselect": False,     # 红项是否默认勾选
    "locale": "auto",          # auto / zh-CN / en
}

WEIGHT_DELTA_CHOICES = (50, 100, 200)
MAX_WATCH_DIRS = 3
POLICIES = ("ask", "auto", "off")

_LOCK = threading.Lock()
_cache: dict | None = None


def _sanitize(raw: dict) -> dict:
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
    if cfg.get("policy") not in POLICIES:
        cfg["policy"] = DEFAULTS["policy"]
    try:
        delta = int(cfg.get("weightDelta") or 50)
    except Exception:
        delta = 50
    if delta not in WEIGHT_DELTA_CHOICES:
        delta = 50 if delta < 75 else (100 if delta < 150 else 200)
    cfg["weightDelta"] = delta
    for key in ("askGreen", "watchEnabled", "sessionRevert", "redPreselect"):
        cfg[key] = bool(cfg.get(key))
    dirs = cfg.get("watchDirs") or []
    if not isinstance(dirs, list):
        dirs = []
    cleaned = []
    for d in dirs:
        if isinstance(d, str) and d.strip() and d.strip() not in cleaned:
            cleaned.append(d.strip())
    cfg["watchDirs"] = cleaned[:MAX_WATCH_DIRS]
    if cfg.get("locale") not in ("auto", "zh-CN", "en"):
        cfg["locale"] = "auto"
    return cfg


def load(force: bool = False) -> dict:
    global _cache
    with _LOCK:
        if _cache is not None and not force:
            return dict(_cache)
        raw = {}
        if os.path.isfile(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:
                raw = {}
        cfg = _sanitize(raw)
        _cache = cfg
        return dict(cfg)


def save(patch: dict) -> dict:
    """合并写入。返回写盘后的完整配置。"""
    global _cache
    with _LOCK:
        current = dict(_cache) if _cache is not None else _sanitize({})
        current.update(patch or {})
        cfg = _sanitize(current)
        tmp = CONFIG_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
        _cache = cfg
        return dict(cfg)


def reset_cache() -> None:
    global _cache
    with _LOCK:
        _cache = None
