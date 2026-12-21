"""Windows 侧的两个小工具：跑 PowerShell、判断进程在不在。

采集器（Illustrator / Photoshop / CorelDRAW）共用；单独成文件是为了让
「怎么调 PowerShell」只有一处实现——超时、杀掉整棵子进程树、编码，这三件事
写错任何一件都会留下锁住设计软件的残留进程。
"""

from __future__ import annotations

import base64
import html
import re
import subprocess

CREATE_NO_WINDOW = 0x08000000


class WinError_(RuntimeError):
    """PowerShell 调用失败（不叫 WinError 是为了避免和内置异常混淆）。"""


def _decode(data: bytes) -> str:
    """PowerShell 的输出编码：脚本里设了 UTF-8 就是 UTF-8，否则是系统 ANSI。

    之前一律按 UTF-8 解，中文错误信息会变成 ``ʹ�á�1��������`` 这种乱码，
    用户和日志都读不懂，所以这里按「UTF-8 → 本地代码页」逐级回退。
    """
    if not data:
        return ""
    for encoding in ("utf-8", "mbcs", "gbk"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _clean_error(text: str) -> str:
    """PowerShell 失败时 stderr 是 CLIXML，直接抛给用户等于什么都没说。"""
    if "#< CLIXML" not in text and "<Objs" not in text:
        return text.strip()
    chunks = re.findall(r'<S S="Error">(.*?)</S>', text, re.S)
    body = "\n".join(chunks) if chunks else text
    body = html.unescape(body)
    body = body.replace("_x000D_", "").replace("_x000A_", "\n")
    return body.strip()


def run_powershell(script: str, timeout: float = 30, sta: bool = False) -> str:
    """执行一段 PowerShell，返回 stdout。

    - 用 ``-EncodedCommand`` 传（UTF-16LE + base64），避免中文路径和被控制台编码搞坏；
    - 超时后 ``taskkill /T /F`` 杀整棵树，否则子进程会一直握着设计软件的 COM 引用；
    - ``sta=True`` 时加 ``-STA``，WinForms 对话框必须跑在单线程单元里；
    - 失败抛 :class:`WinError_`，错误里带 stderr 原文。
    """
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive",
           "-ExecutionPolicy", "Bypass"]
    if sta:
        cmd.append("-STA")
    cmd += ["-EncodedCommand", encoded]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        raise WinError_("找不到 powershell.exe（系统未安装 Windows PowerShell 5.1）") from None

    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc.pid)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        raise TimeoutError(f"PowerShell 超过 {timeout:g} 秒未返回（已终止）") from None

    text = _decode(out).strip()
    if proc.returncode != 0:
        message = _clean_error(_decode(err)) or text or "未知错误"
        raise WinError_(message)
    return text


def kill_tree(pid: int) -> None:
    """杀掉整个进程树。设计软件的 COM 调用会派生子进程，只 kill 父进程不够。"""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=CREATE_NO_WINDOW, timeout=15)
    except Exception:
        pass


def process_running(exe_name: str) -> bool:
    """判断某个 exe 是否在运行（不新开实例，避免「点一下把 PS 拉起来」）。"""
    script = (
        "$ErrorActionPreference='SilentlyContinue'\n"
        f"$p = Get-Process -Name '{exe_name}' -ErrorAction SilentlyContinue\n"
        "if ($p) { 'yes' } else { 'no' }\n"
    )
    try:
        return run_powershell(script, timeout=10).strip().lower() == "yes"
    except Exception:
        return False
