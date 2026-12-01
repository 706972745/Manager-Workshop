#!/usr/bin/env python3
"""界面桥：用 Windows 自带的 PowerShell + WinForms 弹**原生**对话框。

为什么不用 tkinter：FontManager 自带的运行时是 embeddable Python，不含 tkinter；
系统里的精简 Python 也常常没有。而 Windows PowerShell 5.1 一定在。

字符串为什么走 base64：Windows PowerShell 5.1 的 ConvertFrom-Json / ConvertTo-Json
会把 `C:\\Users` 变成 `C://Users`、把 `/` 变成 `//`（转义有 bug）。把每个字符串包成
"b64:..." 之后 JSON 里只剩 ASCII，中文和 Windows 路径都能原样往返。

panel.ps1 的硬约束（它出过事故）：纯 ASCII + CRLF + UTF-8 BOM。PS 5.1 读**没有 BOM**
的脚本时按系统 ANSI(GBK) 解码，一条中文注释就会变乱码并可能把下一行一起吞掉——
旧插件就这样把窗口宽度赋值注释掉了，对话框塌成 136px 窄条。`check_panel_encoding()`
每次调用前会扫一遍字节，发现非 ASCII 就记日志。
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile

PANEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel.ps1")
CREATE_NO_WINDOW = 0x08000000
BOM = b"\xef\xbb\xbf"
_WARNED_ENCODING = [False]
_USER32 = None


def _log(message):
    # stderr 会进 %APPDATA%\FontManager\activation.log，不污染 stdout 的 JSON 协议
    try:
        sys.stderr.write(f"[ui] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def enc(value):
    if isinstance(value, str):
        return "b64:" + base64.b64encode(value.encode("utf-8")).decode("ascii")
    return value


def dec(value):
    if isinstance(value, str) and value.startswith("b64:"):
        try:
            return base64.b64decode(value[4:]).decode("utf-8")
        except Exception:
            return ""
    return value


def to_path(value):
    text = str(dec(value) or "").strip()
    if not text:
        return ""
    return os.path.normpath(text) if os.name == "nt" else text


def powershell_path():
    for exe in ("powershell.exe", "pwsh.exe"):
        found = shutil.which(exe)
        if found:
            return found
    windir = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = os.path.join(windir, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return candidate if os.path.exists(candidate) else ""


def check_panel_encoding():
    """panel.ps1 必须纯 ASCII（跳过 BOM）。只记日志，不阻断。"""
    try:
        with open(PANEL, "rb") as fh:
            data = fh.read()
    except Exception:
        return
    body = data[len(BOM):] if data.startswith(BOM) else data
    bad = sum(1 for byte in body if byte >= 0x80)
    if bad and not _WARNED_ENCODING[0]:
        _WARNED_ENCODING[0] = True
        _log("panel.ps1 含非 ASCII 字节，PS 5.1 会按 ANSI 解码，可能导致界面错乱")


def user32():
    """user32 句柄，带显式签名。

    HWND 是指针大小，不声明 restype 时 ctypes 默认按 c_int(32 位) 收，句柄高位会被截断。
    用私有 WinDLL 实例，避免污染宿主进程里别的 ctypes.windll.user32 使用者。失败返回 None。
    """
    global _USER32
    if _USER32 is not None:
        return _USER32 or None
    try:
        from ctypes import POINTER, WinDLL, wintypes

        lib = WinDLL("user32", use_last_error=True)
        lib.GetForegroundWindow.restype = wintypes.HWND
        lib.GetForegroundWindow.argtypes = []
        lib.GetWindowThreadProcessId.restype = wintypes.DWORD
        lib.GetWindowThreadProcessId.argtypes = [wintypes.HWND, POINTER(wintypes.DWORD)]
        lib.GetWindowRect.restype = wintypes.BOOL
        lib.GetWindowRect.argtypes = [wintypes.HWND, POINTER(wintypes.RECT)]
        _USER32 = lib
    except Exception:
        _USER32 = False
    return _USER32 or None


def owner_rect():
    """宿主窗口的屏幕矩形，让对话框像原生对话框那样居中在父窗口上。

    只在窗口属于当前进程（插件被宿主直接加载）或父进程（插件被单独拉起）时才用，
    否则交给 PowerShell 走 CenterScreen，免得把对话框居中到别人家的窗口上。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        lib = user32()
        if not lib:
            return None
        hwnd = lib.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        lib.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        mine = {os.getpid()}
        try:
            mine.add(os.getppid())
        except Exception:
            pass
        if pid.value not in mine:
            return None
        rect = wintypes.RECT()
        if not lib.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        if (rect.right - rect.left) < 400 or (rect.bottom - rect.top) < 300:
            return None
        return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    except Exception:
        return None


def _common_payload(title):
    """两个对话框共用的原生文案与定位信息。

    msgTitle / msgNoSelection 是给原生 MessageBox 用的中文（MessageBox 不走 JSON，
    所以由 Python 侧编码、PowerShell 侧解码后直接用）；ownerRect 让对话框居中在宿主窗口上。
    """
    data = {
        "msgTitle": enc(title or "FontManager"),
        "msgNoSelection": enc("没有选中任何项目，已取消导出。"),
    }
    rect = owner_rect()
    if rect:
        data["ownerRect"] = rect
    return data


def _run(mode, payload, timeout=300):
    """跑一次 panel.ps1 并读回结果。

    timeout 是硬上限：正常人工操作几秒就够，就算真卡住（例如弹了个没人点的模态框）
    也别让用户干等。
    """
    exe = powershell_path()
    if not exe:
        _log("找不到 PowerShell，无法弹窗")
        return None
    if not os.path.exists(PANEL):
        _log(f"缺少 panel.ps1：{PANEL}")
        return None
    check_panel_encoding()

    tmp = tempfile.mkdtemp(prefix="fm-exp-")
    in_path = os.path.join(tmp, "in.json")
    out_path = os.path.join(tmp, "out.json")
    try:
        data = dict(payload)
        data["mode"] = mode
        with open(in_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=True)

        cmd = [
            exe,
            "-NoProfile",
            "-NonInteractive",
            "-STA",
            "-ExecutionPolicy", "Bypass",
            "-File", PANEL,
            "-Mode", mode,
            "-InFile", in_path,
            "-OutFile", out_path,
        ]
        if os.environ.get("FM_ZIP_UI_DRYRUN") == "1":
            # 自检用：只搭界面不显示，直接回默认值（见 README「调试」）
            cmd.append("-DryRun")
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        if not os.path.exists(out_path):
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()[:400]
            _log(f"界面进程没有返回结果（rc={proc.returncode}）：{err}")
            return None
        with open(out_path, encoding="utf-8-sig") as fh:
            result = json.load(fh)
        if not isinstance(result, dict):
            _log("界面返回的不是对象")
            return None
        if not result.get("ok"):
            if result.get("error"):
                _log(f"界面返回失败：{result.get('error')}")
            return None
        return result
    except subprocess.TimeoutExpired:
        _log("界面超时未关闭")
        return None
    except Exception as e:
        _log(f"界面调用异常：{e}")
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pick(title, subtitle, items, note="", ok_text="确定", all_text="全选 / 全不选",
         dir_path="", dir_label="导出到", option_text="", option_checked=False):
    """多选列表 +（可选）导出去向 +（可选）一个附加勾选项。

    dir_path 传 None 表示这次不显示目录行；option_text 为空表示不显示勾选项。
    返回 {"selected": [下标…], "dir": 目录, "option": bool}；取消返回 None。
    """
    payload = {
        "title": enc(title),
        "subtitle": enc(subtitle),
        "note": enc(note),
        "okText": enc(ok_text),
        "cancelText": enc("取消"),
        "allText": enc(all_text),
        "items": [{"text": enc(it.get("text", "")), "checked": bool(it.get("checked"))} for it in items],
    }
    if dir_path is not None:
        payload["showDir"] = True
        payload["dirLabel"] = enc(dir_label)
        payload["dirPath"] = enc(dir_path or "")
        payload["browseText"] = enc("更改…")
        payload["browseTitle"] = enc("选择保存目录")
    if option_text:
        payload["option"] = {"text": enc(option_text), "checked": bool(option_checked)}
    payload.update(_common_payload(title))

    result = _run("pick", payload)
    if not result:
        return None
    picked = result.get("selected") or []
    if isinstance(picked, int):
        picked = [picked]
    out = []
    for i in picked:
        try:
            out.append(int(i))
        except Exception:
            continue
    chosen_dir = to_path(result.get("dir")) if result.get("dir") else ""
    return {
        "selected": out,
        "dir": chosen_dir or (dir_path or ""),
        # panel.ps1 的线协议字段叫 exclude（那是旧插件「排除系统字体」的语义），
        # 本插件改成中性的 option，语义由调用方定义（这里就是「包含系统字体」）。
        "option": bool(result["exclude"]) if "exclude" in result else bool(option_checked),
    }


def choose(title, subtitle, items, note="", ok_text="继续"):
    """原生单选列表（ListBox）。返回选中的下标；取消返回 None。"""
    payload = {
        "title": enc(title),
        "subtitle": enc(subtitle),
        "note": enc(note),
        "okText": enc(ok_text),
        "cancelText": enc("取消"),
        "items": [{"text": enc(it.get("text", "")), "checked": False} for it in items],
        "selected": 0,
    }
    payload.update(_common_payload(title))

    result = _run("choose", payload)
    if not result:
        return None
    try:
        index = int(result.get("index"))
    except Exception:
        return None
    if index < 0 or index >= len(items):
        return None
    return index


def settings(title, fields, note=""):
    """设置表单。返回 {key: value}；取消返回 None。"""
    safe_fields = []
    for f in fields:
        item = {
            "key": f.get("key"),
            "label": enc(f.get("label") or ""),
            "type": f.get("type") or "text",
            "browse": bool(f.get("browse")),
        }
        if item["type"] == "bool":
            item["value"] = bool(f.get("value"))
        else:
            item["value"] = enc(str(f.get("value") or ""))
        safe_fields.append(item)

    payload = {
        "title": enc(title),
        "heading": enc(title),
        "subtitle": enc("改完点「保存」立即生效"),
        "note": enc(note),
        "okText": enc("保存"),
        "cancelText": enc("取消"),
        "browseText": enc("更改…"),
        "browseTitle": enc("选择默认导出目录"),
        "fields": safe_fields,
    }
    payload.update(_common_payload(title))

    result = _run("settings", payload)
    if not result:
        return None
    values = result.get("values")
    if not isinstance(values, dict):
        return None
    out = {}
    for key, value in values.items():
        if isinstance(value, bool):
            out[key] = value
        else:
            out[key] = dec(value)
    if "exportDir" in out:
        out["exportDir"] = to_path(out["exportDir"])
    return out


def folder(title, initial=""):
    """原生目录选择框（FolderBrowserDialog）。取消返回 None。"""
    result = _run("folder", {"description": enc(title), "value": enc(initial or "")}, timeout=300)
    if not result:
        return None
    return to_path(result.get("path")) or None


def message(text, title="FontManager", icon="info"):
    """原生 MessageBox。icon: info / warning / error。只作视觉反馈，无返回值。"""
    payload = {
        "title": enc(title or "FontManager"),
        "text": enc(text),
        "icon": icon,
    }
    payload.update(_common_payload(title))
    _run("message", payload, timeout=300)
    return None
