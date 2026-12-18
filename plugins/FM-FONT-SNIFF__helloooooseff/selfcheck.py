"""启动自检：``/health`` + ``/routes``，结论落盘到 ``self-check.json``。

用户装完插件最常见的失败是「点启用 → 403」，而不是插件崩。所以启动 3 秒内
先把权限问清楚：缺 ``write:fonts`` 就提前禁用按钮并给出路径，别等他点了才失败。
"""

from __future__ import annotations

import json
import os
import time

import api
import config

NEEDED = ("read:fonts", "write:fonts", "read:apps")
CHECK_PATH = os.path.join(config.PLUGIN_DIR, "self-check.json")


def _allowed(permissions, needed: str) -> bool:
    """权限判断要认通配：主程序可能给 ``*`` 或 ``read:*`` 这种超级令牌。

    之前是 ``needed not in permissions``，拿到 ``['*']`` 时会误报「三个权限全缺」。
    """
    if "*" in permissions or needed in permissions:
        return True
    scope = needed.split(":", 1)[0]
    return f"{scope}:*" in permissions


def run(write_file: bool = True) -> dict:
    result = {
        "at": int(time.time()),
        "ok": False,
        "missing": list(NEEDED),
        "permissions": [],
        "version": "",
        "apiVersion": "",
        "routeCount": 0,
        "dangerousRoutes": [],
        "gate": "unknown",       # open / blocked / unknown：总开关状态
        "error": "",
    }
    try:
        health = api.health()
    except api.ApiError as exc:
        result["error"] = f"{exc.status}: {exc.message}"
        _store(result, write_file)
        return result

    permissions = [str(p) for p in (health.get("permissions") or ())]
    result["permissions"] = permissions
    result["version"] = str(health.get("version") or "")
    result["apiVersion"] = str(health.get("apiVersion") or "")
    result["routeCount"] = int(health.get("routeCount") or 0)
    result["missing"] = [p for p in NEEDED if not _allowed(permissions, p)]

    # 权限齐了还要看那道总开关，否则用户在界面上会看到「一切正常」然后一点就 403
    if not result["missing"]:
        result["gate"] = api.probe_gate()
    result["ok"] = not result["missing"] and result["gate"] != "blocked"

    try:
        routes = api.routes().get("routes") or []
        result["dangerousRoutes"] = sorted(
            r.get("path") for r in routes if r.get("dangerous") and r.get("path")
        )
    except api.ApiError:
        pass

    _store(result, write_file)
    return result


def _store(result: dict, write_file: bool) -> None:
    if not write_file:
        return
    try:
        with open(CHECK_PATH, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def summary_line(result: dict) -> str:
    if result.get("error"):
        return f"自检失败：{result['error']}"
    if result.get("missing"):
        return "缺少权限：" + ", ".join(result.get("missing") or ())
    if result.get("gate") == "blocked":
        return "权限够，但「允许危险操作」总开关没开——启用会被拦（设置 → 本地 API）"
    if result.get("gate") == "open":
        return f"一切就绪：权限齐、写操作已验证（主程序 {result['version'] or '?'}）"
    return f"权限正常（{len(result['permissions'])} 项，主程序 {result['version'] or '?'}），写权限未验证"
