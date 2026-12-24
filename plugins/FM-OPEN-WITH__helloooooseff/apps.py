# -*- coding: utf-8 -*-
"""探测本机已安装的软件（Windows，纯标准库）。

三条来源 + 一个内置项，全部包在 try 里 —— **任何一步失败都只降级，绝不让插件崩**：

1. **注册表 App Paths**（HKLM / HKCU，含 WOW6432Node）：默认值就是 exe 全路径，
   这里最干净的一条来源（Photoshop、Illustrator 这类软件都会登记）。
2. **注册表 Uninstall 项**（同样是 HKLM / HKCU + WOW6432Node）：读
   `DisplayName` / `DisplayIcon` / `InstallLocation`。`DisplayIcon` 最常见，
   常写成 `"C:\\…\\app.exe,0"`；只有 `InstallLocation` 时在该目录里找一个对得上名字的 exe。
3. **开始菜单 .lnk**：用一次 PowerShell 批量解析（`WScript.Shell.CreateShortcut`），
   拿快捷方式的 `TargetPath`（只收 .exe）。一次进程搞定全部，不是每个 .lnk 起一个。
   PowerShell 不在 / 超时 / 报错 → 只返回前两条的结果。
4. **内置**：`%WINDIR%\\System32\\fontview.exe`（「Windows 字体查看器」）——
   这是 Windows 自带、唯一能直接双击打开 .ttf 的查看器，作为兜底选项很实用。

合并时按 `normcase(abspath)` 去重，过滤「卸载 / 安装 / 更新 / 帮助」这类噪声，
只保留**真实存在**的 .exe。结果进内存缓存（约 300 秒），面板点「重新扫描」时 refresh。

非 Windows（或没有 winreg）直接返回空列表：导入不崩，调用不抛。
"""

import base64
import os
import subprocess
import sys
import threading
import time

try:
    import winreg
except Exception:  # noqa: BLE001 - 非 Windows 上没有 winreg
    winreg = None

IS_WINDOWS = os.name == "nt"

# 缓存多久（秒）。注册表 + 开始菜单扫一遍 0.5~2 秒，没必要每次开面板都扫。
CACHE_TTL = 300
# 结果上限：面板里是带搜索的列表，几百条已经足够，再多只是拖慢渲染。
MAX_RESULTS = 200
# 内置的 Windows 字体查看器（显示名固定，exe 路径按 %WINDIR% 拼）。
FONT_VIEWER_NAME = "Windows 字体查看器"

# 噪声词（小写匹配：显示名 + exe 文件名）。这些不是「用来看/编辑字体的软件」，
# 列出来只会把真正想选的软件挤到下面去。
NOISE_KEYWORDS = (
    "unins", "uninstall", "卸载",
    "install", "安装", "setup",
    "update", "更新", "upgrade", "升级",
    "repair", "修复",
    "help", "帮助", "readme", "manual", "手册", "教程", "文档",
    "crash", "report", "反馈", "feedback",
    "license", "eula", "许可", "激活", "activation",
)

_CACHE = {"at": 0.0, "items": None}
_CACHE_LOCK = threading.Lock()


def _warn(message):
    """写 stderr（主程序会把 stderr 收进 activation.log），不影响协议。"""
    try:
        print("[FM-OPEN-WITH] %s" % message, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def _key_of(path):
    """去重用的键：绝对路径 + normcase（Windows 上不区分大小写与斜杠方向）。"""
    try:
        return os.path.normcase(os.path.abspath(path))
    except (OSError, ValueError):
        return os.path.normcase(str(path))


def _is_noisy(name, exe):
    text = ("%s %s" % (str(name or ""), os.path.basename(str(exe or "")))).lower()
    for word in NOISE_KEYWORDS:
        if word in text:
            return True
    return False


def _add(items, seen, name, exe):
    """把候选收进 items；不存在 / 不是 exe / 噪声 / 重复的都跳过。"""
    try:
        raw = str(exe or "").strip().strip('"').strip()
        if not raw:
            return
        # DisplayIcon 常写成 `"C:\…\app.exe,0"`：逗号后面是图标序号
        if "," in raw:
            raw = raw.split(",", 1)[0].strip().strip('"').strip()
        if not raw.lower().endswith(".exe"):
            return
        if not os.path.isfile(raw):
            return
        raw = os.path.normpath(raw)
        display = str(name or "").strip() or os.path.splitext(os.path.basename(raw))[0]
        if _is_noisy(display, raw):
            return
        key = _key_of(raw)
        if key in seen:
            return
        seen.add(key)
        items.append({"name": display[:60], "exe": raw})
    except Exception as exc:  # noqa: BLE001 - 一条候选出问题不该毁掉整次扫描
        _warn("跳过一条候选（%r）：%r" % (exe, exc))


# ── 注册表 ────────────────────────────────────────────────────────────────


def _query(key, name):
    """读一个注册表值；没有 / 取值失败返回 None。"""
    try:
        value, _ = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    if isinstance(value, bytes):
        try:
            return value.decode("utf-16", "replace")
        except Exception:  # noqa: BLE001
            return None
    return value


def _read_app_paths(items, seen):
    """App Paths：默认值就是可执行文件全路径。"""
    if winreg is None:
        return
    locations = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths",
        ),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
    )
    for root, path in locations:
        try:
            key = winreg.OpenKey(root, path)
        except OSError:
            continue  # 这个键不存在很正常（比如 HKCU 下没有）
        try:
            count = winreg.QueryInfoKey(key)[0]
            for i in range(count):
                try:
                    sub_name = winreg.EnumKey(key, i)
                    sub = winreg.OpenKey(key, sub_name)
                except OSError:
                    continue
                try:
                    exe = _query(sub, "")
                    # 子键名一般就是 xxx.exe，去掉后缀当显示名；exe 自己的基名更可靠
                    display = os.path.splitext(os.path.basename(str(exe or "")))[0]
                    if not display:
                        display = os.path.splitext(sub_name)[0]
                    _add(items, seen, display, exe)
                finally:
                    try:
                        winreg.CloseKey(sub)
                    except OSError:
                        pass
        except Exception as exc:  # noqa: BLE001
            _warn("读 App Paths 失败（%s）：%r" % (path, exc))
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass


def _alnum(text):
    """只留小写字母数字，用来做「名字对不对得上」的比较。"""
    return "".join(ch for ch in str(text or "").lower() if ch.isalnum())


def _best_exe_in_dir(location, display_name):
    """在 InstallLocation 里找一个对得上 DisplayName 的 exe；找不到返回空串。

    只在目录顶层看（不递归，递归会很慢）。规则保守：名字对得上的优先；
    都没有名字线索时，只有目录里**只有一个**候选才敢用 —— 宁可漏，不可乱指。
    """
    try:
        location = str(location or "").strip().strip('"').strip()
        if not location or not os.path.isdir(location):
            return ""
        try:
            names = os.listdir(location)
        except OSError:
            return ""
        candidates = []
        for entry in names[:400]:
            if not entry.lower().endswith(".exe"):
                continue
            if _is_noisy("", entry):
                continue
            candidates.append(os.path.join(location, entry))
        if not candidates:
            return ""
        want = _alnum(display_name)
        if want:
            for cand in candidates:
                stem = _alnum(os.path.splitext(os.path.basename(cand))[0])
                if stem and (stem in want or want in stem):
                    return cand
        return candidates[0] if len(candidates) == 1 else ""
    except Exception as exc:  # noqa: BLE001
        _warn("在安装目录里找 exe 失败（%s）：%r" % (location, exc))
        return ""


def _read_uninstall(items, seen):
    """Uninstall 项：DisplayName + DisplayIcon / InstallLocation。"""
    if winreg is None:
        return
    locations = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for root, path in locations:
        try:
            key = winreg.OpenKey(root, path)
        except OSError:
            continue
        try:
            count = winreg.QueryInfoKey(key)[0]
            for i in range(count):
                try:
                    sub_name = winreg.EnumKey(key, i)
                    sub = winreg.OpenKey(key, sub_name)
                except OSError:
                    continue
                try:
                    display = str(_query(sub, "DisplayName") or "").strip()
                    if not display:
                        continue  # 没有显示名的基本是组件 / 补丁，不是用户装的软件
                    # SystemComponent=1 是 VC 运行库那类；ParentKeyName 是补丁 —— 都不要
                    if str(_query(sub, "SystemComponent") or "") == "1":
                        continue
                    if _query(sub, "ParentKeyName"):
                        continue
                    icon = str(_query(sub, "DisplayIcon") or "").strip()
                    exe = ""
                    if icon:
                        head = icon.split(",", 1)[0].strip().strip('"').strip()
                        if head.lower().endswith(".exe"):
                            exe = head
                    if not exe:
                        exe = _best_exe_in_dir(_query(sub, "InstallLocation"), display)
                    if exe:
                        _add(items, seen, display, exe)
                finally:
                    try:
                        winreg.CloseKey(sub)
                    except OSError:
                        pass
        except Exception as exc:  # noqa: BLE001
            _warn("读 Uninstall 失败（%s）：%r" % (path, exc))
        finally:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass


# ── 开始菜单快捷方式（一次 PowerShell 批量解析） ─────────────────────────

_PS_LNK = r'''
$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$dirs = @(
  [Environment]::GetFolderPath("CommonPrograms"),
  [Environment]::GetFolderPath("Programs")
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) }
$shell = New-Object -ComObject WScript.Shell
$seen = New-Object System.Collections.Generic.HashSet[string]
foreach ($d in $dirs) {
  Get-ChildItem -LiteralPath $d -Recurse -Filter *.lnk -File | ForEach-Object {
    try {
      $sc = $shell.CreateShortcut($_.FullName)
      $t = $sc.TargetPath
      if ($t -and $t.ToLower().EndsWith(".exe")) {
        if ($seen.Add($t)) {
          [Console]::Out.Write($_.BaseName + "`t" + $t + "`n")
        }
      }
    } catch { }
  }
}
'''


def _read_start_menu():
    """解析开始菜单 .lnk，返回 `[(显示名, exe 路径)]`；失败返回空列表（只降级）。"""
    if not IS_WINDOWS:
        return []
    try:
        encoded = base64.b64encode(_PS_LNK.encode("utf-16-le")).decode("ascii")
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001 - 没 PowerShell / 超时：只降级
        _warn("解析开始菜单失败：%r" % (exc,))
        return []

    text = (proc.stdout or b"").decode("utf-8", "replace")
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if "\t" in line:
            name, path = line.split("\t", 1)
        else:
            name, path = "", line
        path = path.strip().strip('"').strip()
        if not path.lower().endswith(".exe"):
            continue
        if not os.path.isfile(path):
            continue
        out.append((name.strip() or os.path.splitext(os.path.basename(path))[0], path))
    return out


# ── 对外入口 ─────────────────────────────────────────────────────────────


def _collect():
    """真正去扫一遍（不带缓存）。任何一步异常都不抛出。"""
    items = []
    seen = set()

    # 4 先放进来：内置的 Windows 字体查看器，最后会按名字一起排序
    try:
        windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
        _add(items, seen, FONT_VIEWER_NAME, os.path.join(windir, "System32", "fontview.exe"))
    except Exception as exc:  # noqa: BLE001
        _warn("加入内置字体查看器失败：%r" % (exc,))

    try:
        _read_app_paths(items, seen)
    except Exception as exc:  # noqa: BLE001
        _warn("App Paths 扫描失败：%r" % (exc,))

    try:
        _read_uninstall(items, seen)
    except Exception as exc:  # noqa: BLE001
        _warn("Uninstall 扫描失败：%r" % (exc,))

    try:
        for name, exe in _read_start_menu():
            _add(items, seen, name, exe)
    except Exception as exc:  # noqa: BLE001
        _warn("开始菜单扫描失败：%r" % (exc,))

    items.sort(key=lambda x: (x["name"].lower(), x["exe"].lower()))
    return items[:MAX_RESULTS]


def detect_installed(refresh=False):
    """返回本机已安装软件列表 `[{"name": …, "exe": …}]`（带内存缓存，约 300 秒）。

    `refresh=True` 忽略缓存重新扫一遍。非 Windows 返回空列表。
    返回的是副本，调用方随便改都不会污染缓存。
    """
    if not IS_WINDOWS or winreg is None:
        return []

    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get("items")
        if cached is not None and not refresh and (now - float(_CACHE.get("at") or 0.0)) < CACHE_TTL:
            return [dict(x) for x in cached]

    try:
        items = _collect()
    except Exception as exc:  # noqa: BLE001 - 兜底：扫描怎么坏都不能让插件崩
        _warn("扫描已安装软件失败：%r" % (exc,))
        items = []

    with _CACHE_LOCK:
        _CACHE["at"] = time.time()
        _CACHE["items"] = [dict(x) for x in items]
    return [dict(x) for x in items]


def clear_cache():
    """清掉缓存（测试 / 调试用）。"""
    with _CACHE_LOCK:
        _CACHE["at"] = 0.0
        _CACHE["items"] = None
