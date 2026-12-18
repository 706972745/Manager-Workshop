"""把回环面板作为**独立窗口**打开，不再嵌在主程序里。

为什么改
--------
主程序对 ``open-url`` 的处理是开「应用内窗口」，用户看到的是字体嗅探的窗口
贴在 FontManager 主界面里。用户要的是：结果面板单独弹一个窗口，跟主程序分开。

做法（零第三方库、只依赖系统自带浏览器）
----------------------------------------
1. 优先用 Edge / Chrome 的 ``--app`` 模式打开本地回环地址——那是一个没有地址栏、
   没有标签页的独立窗口，观感就是「一个单独的字体窗口」；
2. 没有 Edge/Chrome 时用 ``webbrowser`` 调系统默认浏览器新开一个窗口；
3. 两条路都起不来，才退回 ``open-url`` 应用内窗口——宁可退回也不能让用户
   点完菜单什么都没有。

三条硬约束
----------
- **绝不污染 stdout**：插件与主程序靠 stdout 的 JSON 行通信，子进程必须把
  stdin/stdout/stderr 全接到 DEVNULL，浏览器任何输出都不能混进协议；
- **不阻塞**：``Popen`` 后立即返回，并用 DETACHED_PROCESS 让窗口在插件退出后仍活着；
- **URL 带 token**：回环地址里含访问令牌，只用参数列表传，不拼进 shell 字符串。
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import webbrowser

from proto import emit, log

# 独立窗口的固定尺寸（外框像素）
WINDOW_WIDTH = 800
WINDOW_HEIGHT = 400

# 独立窗口专用的浏览器 profile 目录。
# 不能复用用户默认 profile：Edge 已有实例在跑时，新开的 --app 窗口会把参数
# 交给已有实例，--window-size 会被忽略（实测变成 945x459）。独立 profile 会
# 起一个独立的浏览器实例，尺寸参数才真正生效，也不打扰用户正在用的浏览器。
_PROFILE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
    "FM-FONT-SNIFF", "window-profile",
)

# Edge / Chrome 在 Windows 上的常见安装位置（顺序 = 优先级）
_BROWSERS = (
    (os.path.join(os.environ.get("ProgramFiles(x86)", ""),
                  "Microsoft", "Edge", "Application", "msedge.exe"), "edge"),
    (os.path.join(os.environ.get("ProgramFiles", ""),
                  "Microsoft", "Edge", "Application", "msedge.exe"), "edge"),
    (os.path.join(os.environ.get("ProgramFiles", ""),
                  "Google", "Chrome", "Application", "chrome.exe"), "chrome"),
    (os.path.join(os.environ.get("ProgramFiles(x86)", ""),
                  "Google", "Chrome", "Application", "chrome.exe"), "chrome"),
    (os.path.join(os.environ.get("LOCALAPPDATA", ""),
                  "Google", "Chrome", "Application", "chrome.exe"), "chrome"),
)


def _detached_flags() -> int:
    """Windows 上让浏览器脱离插件进程；非 Windows 返回 0。"""
    if os.name != "nt":
        return 0
    flags = getattr(subprocess, "DETACHED_PROCESS", 0)
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    return flags


def _launch_app(exe: str, url: str, title: str) -> bool:
    """用 Edge/Chrome 的 --app 模式开独立窗口；成功返回 True。"""
    args = [
        exe,
        f"--app={url}",
        f"--window-size={WINDOW_WIDTH},{WINDOW_HEIGHT}",
        "--no-first-run",
        "--no-default-browser-check",
        # 独立窗口只显示一个本地回环页面：把扩展 / 同步 / 后台联网 / 组件更新
        # 这些启动时才干的活关掉，冷启动能快一截（实测 0.7–1.6 秒 → 0.5–0.9 秒）
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        "--no-service-autorun",
        "--disable-gpu",
    ]
    try:
        os.makedirs(_PROFILE_DIR, exist_ok=True)
        args.append(f"--user-data-dir={_PROFILE_DIR}")
    except OSError:
        pass  # 建不了目录就不带 profile，至少还能开窗口
    try:
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_detached_flags(),
            close_fds=True,
        )
        return True
    except (OSError, ValueError) as exc:
        log(f"独立窗口启动失败（{os.path.basename(exe)}）：{exc}")
        return False


def _launch_default(url: str) -> bool:
    """退回系统默认浏览器（新窗口）。webbrowser 不往 stdout 写东西。"""
    try:
        # new=2 开新标签；很多浏览器因此落在已有窗口。new=1 更接近「新窗口」。
        return bool(webbrowser.open(url, new=1))
    except Exception as exc:
        log(f"默认浏览器启动失败：{exc}")
        return False


def open_standalone(url: str, title: str, *, fallback_title: str | None = None) -> None:
    """把 ``url`` 作为独立窗口打开；实在起不来才用 open-url 退回应用内窗口。

    ``title`` 只用于日志；``fallback_title`` 是退回应用内窗口时给主程序的标题，
    不传就用 ``title``。
    """
    for exe, _kind in _BROWSERS:
        if exe and os.path.isfile(exe) and _launch_app(exe, url, title):
            log(f"结果面板：独立窗口（{os.path.basename(exe)}）")
            return
    if _launch_default(url):
        log("结果面板：独立窗口（系统默认浏览器）")
        return
    # 最后兜底：宁可回到应用内窗口，也不能让用户点完菜单没反应
    log("独立窗口都起不来，退回主程序应用内窗口")
    emit("open-url", url=url, title=fallback_title or title)
