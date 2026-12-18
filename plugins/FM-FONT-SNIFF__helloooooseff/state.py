"""state.json 读写：批次台账、忽略列表、别名表、度量缓存、上次结果。

这个文件是插件「可撤销」的基础，写坏等于撤销能力丢失，所以：
每次修改都先写临时文件再 ``os.replace``（原子替换），并且整体加锁。
"""

from __future__ import annotations

import json
import os
import threading
import time

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(PLUGIN_DIR, "state.json")

MAX_BATCHES = 30
MAX_IGNORED = 500
MAX_METRICS_ENTRIES = 20000

_LOCK = threading.RLock()
_state: dict | None = None


def _empty() -> dict:
    return {"batches": [], "ignored": [], "aliases": {}, "metricsCache": {}, "lastResult": None}


def _read() -> dict:
    if not os.path.isfile(STATE_PATH):
        return _empty()
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    base = _empty()
    base.update({k: v for k, v in data.items() if k in base})
    if not isinstance(base["batches"], list):
        base["batches"] = []
    if not isinstance(base["ignored"], list):
        base["ignored"] = []
    if not isinstance(base["aliases"], dict):
        base["aliases"] = {}
    if not isinstance(base["metricsCache"], dict):
        base["metricsCache"] = {}
    return base


def load(force: bool = False) -> dict:
    global _state
    with _LOCK:
        if _state is None or force:
            _state = _read()
        return _state


def save() -> None:
    global _state
    with _LOCK:
        if _state is None:
            return
        data = dict(_state)
        data["batches"] = data["batches"][-MAX_BATCHES:]
        data["ignored"] = data["ignored"][-MAX_IGNORED:]
        cache = data.get("metricsCache") or {}
        if len(cache) > MAX_METRICS_ENTRIES:
            # 超量时按插入顺序砍掉最早的，避免文件无限膨胀
            keep = list(cache.items())[-MAX_METRICS_ENTRIES:]
            data["metricsCache"] = dict(keep)
        data["savedAt"] = int(time.time())
        tmp = STATE_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, STATE_PATH)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass


# ── 批次 ──────────────────────────────────────────────────────────────

def add_batch(batch: dict) -> dict:
    with _LOCK:
        st = load()
        batch = dict(batch)
        batch.setdefault("ts", int(time.time()))
        st["batches"].append(batch)
        del st["batches"][:-MAX_BATCHES]
        save()
        return batch


def last_batch() -> dict | None:
    with _LOCK:
        st = load()
        return st["batches"][-1] if st["batches"] else None


def get_batch(batch_id: str) -> dict | None:
    with _LOCK:
        for b in load()["batches"]:
            if b.get("id") == batch_id:
                return b
        return None


def mark_batch_reverted(batch_id: str, reverted_paths: list) -> None:
    with _LOCK:
        st = load()
        for b in st["batches"]:
            if b.get("id") == batch_id:
                done = set(b.get("reverted") or [])
                done.update(reverted_paths)
                b["reverted"] = sorted(done)
                break
        save()


def session_batches() -> list:
    """仍然「挂着」的会话批次（启用过、还没撤销）。"""
    with _LOCK:
        out = []
        for b in load()["batches"]:
            if b.get("scope") != "session":
                continue
            reverted = set(b.get("reverted") or [])
            pending = [p for p in (b.get("activated") or []) if p not in reverted]
            if pending:
                out.append(dict(b, pending=pending))
        return out


# ── 忽略 ──────────────────────────────────────────────────────────────

def ignore_add(kind: str, key: str, seconds: int = 0) -> None:
    until = 0 if seconds <= 0 else int(time.time()) + int(seconds)
    with _LOCK:
        st = load()
        st["ignored"] = [i for i in st["ignored"] if not (i.get("kind") == kind and i.get("key") == key)]
        st["ignored"].append({"kind": kind, "key": key, "until": until})
        del st["ignored"][:-MAX_IGNORED]
        save()


def is_ignored(kind: str, key: str) -> bool:
    now = int(time.time())
    with _LOCK:
        for item in reversed(load()["ignored"]):
            if item.get("kind") != kind or item.get("key") != key:
                continue
            until = int(item.get("until") or 0)
            if until == 0 or until > now:
                return True
            return False
    return False


def ignore_clear() -> None:
    with _LOCK:
        st = load()
        st["ignored"] = []
        save()


# ── 别名 ──────────────────────────────────────────────────────────────

def aliases() -> dict:
    with _LOCK:
        return dict(load()["aliases"])


# ── 度量缓存 ──────────────────────────────────────────────────────────

def metrics_get(path: str) -> dict | None:
    with _LOCK:
        return (load()["metricsCache"] or {}).get(path)


def metrics_put(path: str, entry: dict) -> None:
    with _LOCK:
        st = load()
        st["metricsCache"][path] = entry


def metrics_flush() -> None:
    with _LOCK:
        save()


# ── 上次结果 ──────────────────────────────────────────────────────────

def set_last_result(payload: dict | None) -> None:
    with _LOCK:
        st = load()
        st["lastResult"] = payload
        save()


def get_last_result() -> dict | None:
    with _LOCK:
        return load().get("lastResult")


def reset_cache() -> None:
    global _state
    with _LOCK:
        _state = None
