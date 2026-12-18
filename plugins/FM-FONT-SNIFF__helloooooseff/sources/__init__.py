"""采集器调度：按主程序告知的「最近在用的设计软件」挑一个采集器。

三条腿：
- ``adobe``：Photoshop / Illustrator（ExtendScript，只读）；
- ``corel``：CorelDRAW（PowerShell COM，只读）；
- ``files``：离线解析（不碰任何外部进程）。
"""

from __future__ import annotations

import api
from proto import log
from sources import adobe, corel, files

APP_ADOBE = {"photoshop": adobe.PHOTOSHOP, "illustrator": adobe.ILLUSTRATOR}
APP_COREL = "coreldraw"


def active_app() -> str:
    """``GET /apps/active``。``null`` 是正常状态，不是错误。"""
    try:
        payload = api.apps_active()
    except api.ApiError as exc:
        log(f"读取活跃软件失败：{exc.message}")
        return ""
    return str(payload.get("app") or "").strip().lower()


def _probe_app() -> str:
    """主程序没给出软件名时，按进程兜底猜一个。

    主程序的「最近在用软件」可能因为软件先于它启动、或用户切走了窗口而为空。
    这时如果设计软件其实开着，直接说「没有在设计软件里打开文档」就是错的——
    用户明明开着文档。顺序上 CorelDRAW 在前（它最常配这个插件），其次 AI / PS。
    """
    if corel.available():
        return APP_COREL
    for name, app in APP_ADOBE.items():
        if adobe.available(app):
            return name
    return ""


def doc_key(app: str) -> str:
    """**轻量**探测当前文档身份，只回答「还是不是刚才那份」。

    全量扫描要几十秒，这个只要 1–2 秒，后台轮询靠它避免对同一份文档
    反复做全量遍历。拿不到（软件没开、探测失败、该软件暂无轻量通道）就返回空串，
    由调用方按时间兜底，不抛异常。
    """
    app = (app or "").lower()
    if app == APP_COREL:
        return corel.active_doc_key()
    return ""


def collect_for(app: str, report: dict | None = None) -> list:
    """按软件名采集。``app`` 为空返回空列表。"""
    app = (app or "").lower()
    if app in APP_ADOBE:
        return adobe.collect(APP_ADOBE[app], report)
    if app == APP_COREL:
        return corel.collect(report)
    return []


def collect_active(report: dict | None = None) -> tuple[list, str]:
    """采集当前在设计软件里打开的文档。返回 ``(文档列表, 软件名)``。"""
    if report is None:
        report = {}
    app = active_app()
    if not app:
        app = _probe_app()
        if app:
            report["appGuessed"] = True
            log(f"主程序没报活跃软件，按进程推测为 {app}")
    if not app:
        report["reason"] = "no-app"
        return [], ""
    # 采集器把原因写在 report 里，但不一定知道软件名——界面要靠它说清「谁在挡路」
    report["app"] = app
    return collect_for(app, report), app


def collect_paths(paths, library=None, report: dict | None = None) -> list:
    return files.collect(paths, library, report)
