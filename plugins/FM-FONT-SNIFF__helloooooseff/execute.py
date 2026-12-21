"""启用 / 撤销 / 会话还原。**唯一**调用 ``POST /fonts/activate`` 的地方。

三条纪律：
1. 一批只打一次 API（每个 path 都是一次系统级写，逐个打会拖垮主程序）；
2. 只撤销「本批次启用过」的，别碰用户原本就启用的；
3. 403 不吞——那是两道闸没开，用户必须知道去哪儿开。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import replace

import api
import state
from proto import log


class GateError(RuntimeError):
    """主程序用「重大操作」两道闸拦下了写入。"""


# 同一次运行里一旦被 403 拦过，就不再反复试（避免用户连点十几下都是失败）
_gate_blocked = False


def gate_blocked() -> bool:
    return _gate_blocked


def reset_gate() -> None:
    global _gate_blocked
    _gate_blocked = False


def _batch_id() -> str:
    return "S-" + secrets.token_hex(3)


def activatable(needs) -> list[str]:
    """需要启用的文件路径（去重、跳过已启用、跳过系统已装）。"""
    paths: list[str] = []
    seen: set[str] = set()
    for need in needs:
        lib = need.lib
        if lib is None or not need.selected:
            continue
        if not lib.path or lib.where != "library":
            continue
        if lib.active is True:
            continue
        key = lib.path.lower()
        if key in seen:
            continue
        seen.add(key)
        paths.append(lib.path)
    return paths


def activate(needs, scope: str = "session", doc_title: str = "") -> dict:
    """批量启用。返回 ``{ok, batch, paths, ms}``；403 抛 :class:`GateError`。"""
    global _gate_blocked
    paths = activatable(needs)
    if not paths:
        return {"ok": True, "batch": None, "paths": [], "ms": 0}

    started = time.perf_counter()
    try:
        api.activate(paths)
    except api.ApiError as exc:
        if exc.is_forbidden:
            _gate_blocked = True
            log(f"activate 被拒绝（403）：{exc.message}")
            raise GateError(exc.message) from None
        raise

    elapsed = int((time.perf_counter() - started) * 1000)
    by_path = {}
    for need in needs:
        if need.lib and need.lib.path and need.selected:
            by_path.setdefault(need.lib.path.lower(), need)

    for path in paths:
        need = by_path.get(path.lower())
        if need is None:
            continue
        log(
            'activate from="%s" w=%s to="%s" w=%s path=%s result=ok ms=%d'
            % (need.doc.raw, need.doc.weight, need.lib.family, need.lib.weight, path, elapsed)
        )
        # 标成已启用：界面上的「确认使用」不会把同一批再提交一次
        if need.lib is not None:
            need.lib = replace(need.lib, active=True)

    batch = state.add_batch({
        "id": _batch_id(),
        "ts": int(time.time()),
        "doc": doc_title,
        "scope": scope,
        "activated": paths,
        "grades": sorted({n.grade for n in needs if n.selected and n.lib}),
        "reverted": [],
    })
    return {"ok": True, "batch": batch, "paths": paths, "ms": elapsed}


def undo(batch_id: str | None = None) -> int:
    """撤销一个批次（默认最近一批）。返回真正停用的个数。"""
    batch = state.get_batch(batch_id) if batch_id else state.last_batch()
    if not batch:
        return 0
    reverted = set(batch.get("reverted") or ())
    pending = [p for p in (batch.get("activated") or ()) if p not in reverted]
    if not pending:
        return 0
    api.deactivate(pending)
    state.mark_batch_reverted(batch.get("id") or "", pending)
    log(f"undo batch={batch.get('id')} n={len(pending)} result=ok")
    return len(pending)


def revert_session() -> int:
    """会话还原：把还挂着的 session 批次全部停用。设计软件不再活跃/插件退出时调用。"""
    total = 0
    for batch in state.session_batches():
        pending = batch.get("pending") or []
        if not pending:
            continue
        try:
            api.deactivate(pending)
        except api.ApiError as exc:
            log(f"revert_session 失败 batch={batch.get('id')} err={exc.message}")
            continue
        state.mark_batch_reverted(batch.get("id") or "", pending)
        total += len(pending)
    if total:
        log(f"revert_session total={total}")
    return total
