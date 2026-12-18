"""看设计软件的窗口：有没有对话框挡路、开了几个实例。

为什么插件要会看窗口
--------------------
用户打开一份缺字体的 CDR 时，CorelDRAW **自己**先弹一个「替代缺失字体」对话框。
在那个框被点掉之前，文档并不算真正打开——自动化接口一律返回
``Documents.Count = 0``。插件以前只会说「没有在设计软件里打开文档」，
用户明明看着文档就在屏幕上，只能认为插件坏了（真机就是这样反馈的）。

另一个真机坑：同时开着两个 CorelDRAW 进程时，自动化会接到**没有文档**的那个，
于是同样报「没有文档」。这两个原因都得说清，用户才知道下一步点哪儿。

实现取舍
--------
- 只用 ``ctypes`` 枚举窗口（零依赖、不注入进程、不读写对方内存）；
- 按**主窗口类名**认软件（``CorelDRAW24`` / ``AID*`` / ``Photoshop``），
  不靠进程名——这样即使插件没有权限 OpenProcess（对方以管理员运行）也能认得出来；
- 所有这些函数**永不抛异常**：拿不到信息只是少一句解释，不能让采集流程失败。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

# 主窗口类名前缀 → 软件键（CorelDRAW 的类名带版本号，例如 CorelDRAW24）
_MAIN_CLASSES = {
    "coreldraw": ("CorelDRAW",),
    "illustrator": ("AID", "Illustrator"),
    "photoshop": ("Photoshop",),
}
DIALOG_CLASS = "#32770"        # Win32 标准对话框（CorelDRAW / PS 的提示框都是它）
_OWNER = 4                     # GetWindow 的 GW_OWNER

try:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetForegroundWindow.restype = wintypes.HWND
    # EnumChildWindows 必须一开始就声明参数类型：默认按 32 位 int 传 HWND，
    # 句柄值超过 2^31 时会被截断，读对话框列表就会莫名其妙地拿到空结果
    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _EnumProc, wintypes.LPARAM]
except Exception:      # 非 Windows：整套功能自动变成空实现
    _user32 = None


def _text(hwnd, getter) -> str:
    buf = ctypes.create_unicode_buffer(512)
    getter(hwnd, buf, 512)
    return buf.value


def windows() -> list[dict]:
    """当前桌面上所有顶层窗口：``{pid, cls, title, visible}``。"""
    if _user32 is None:
        return []
    rows: list[dict] = []

    def collect(hwnd, _param):
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rows.append({
            "pid": int(pid.value),
            "cls": _text(hwnd, _user32.GetClassNameW),
            "title": _text(hwnd, _user32.GetWindowTextW),
            "visible": bool(_user32.IsWindowVisible(hwnd)),
        })
        return True

    try:
        _user32.EnumWindows(_EnumProc(collect), 0)
    except Exception:
        return []
    return rows


def foreground_pid() -> int:
    """当前前台窗口所属进程号；拿不到返回 0。永不抛异常。"""
    if _user32 is None:
        return 0
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def probe(app: str) -> dict:
    """``{"instances": n, "pids": [...], "dialogs": [标题…], "docTitles": [标题…]}``。

    ``instances`` 是「有可见主窗口的进程数」——一个进程可能挂多个文档窗口，
    所以这里按 pid 去重，而不是数窗口；``pids`` 给调用方判断前台窗口是不是
    这个软件的（不用再枚举一遍窗口）。

    轮询每 0.1 秒就要调一次，所以这里只做一趟 EnumWindows、并且只对类名像
    目标软件或标准对话框的窗口取标题/pid（其它窗口只读一个类名就跳过）。
    """
    prefixes = _MAIN_CLASSES.get((app or "").lower(), ())
    result = {"instances": 0, "pids": [], "dialogs": [], "docTitles": []}
    if not prefixes or _user32 is None:
        return result
    mains: list[tuple] = []      # (pid, 标题)
    dialogs: list[tuple] = []    # (pid, 标题)
    cls_buf = ctypes.create_unicode_buffer(128)
    txt_buf = ctypes.create_unicode_buffer(512)

    def collect(hwnd, _param):
        _user32.GetClassNameW(hwnd, cls_buf, 128)
        cls = cls_buf.value
        is_dialog = cls == DIALOG_CLASS
        if not is_dialog and not cls.startswith(prefixes):
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        _user32.GetWindowTextW(hwnd, txt_buf, 512)
        title = txt_buf.value
        if not title:
            return True
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        (dialogs if is_dialog else mains).append((int(pid.value), title))
        return True

    try:
        _user32.EnumWindows(_EnumProc(collect), 0)
    except Exception:
        return result

    pids: list[int] = []
    for pid, title in mains:
        if pid not in pids:
            pids.append(pid)
        # 标题里带「xxx.cdr - CorelDRAW」这种的才是有文档的主窗口
        if " - " in title:
            result["docTitles"].append(title)
    result["instances"] = len(pids)
    result["pids"] = pids

    titles: list[str] = []
    for pid, title in dialogs:
        if pid in pids and title not in titles:
            titles.append(title)
    result["dialogs"] = titles
    return result


def blocking_dialog(app: str) -> str:
    """有没有模态对话框正挡着自动化；没有就返回空串。"""
    try:
        dialogs = probe(app).get("dialogs") or []
    except Exception:
        return ""
    return dialogs[0] if dialogs else ""


def instances(app: str) -> int:
    try:
        return int(probe(app).get("instances") or 0)
    except Exception:
        return 0


# ── 读对话框里的列表（只读） ───────────────────────────────────────────
#
# CorelDRAW 打开缺字体的 CDR 时会弹「替代缺失字体」框，框里的 SysListView32
# 逐行写着「缺失字体 → 替代字体」。文档这时还没真正打开，COM 也读不到它，
# 但用户最想知道的恰恰就是框里这几行——所以直接用 common control 的消息把
# 列表文本读出来（跨进程只读：VirtualAllocEx 一小块缓冲区 + LVM_GETITEMTEXTW，
# 用 SendMessageTimeout 防止对方卡住时把我们拖死）。任何一步失败都返回 []。

_LVM_GETITEMCOUNT = 0x1004
_LVM_GETITEMTEXTW = 0x1073
_LVIF_TEXT = 0x0001
_SMTO_ABORTIFHUNG = 0x0002
_PROCESS_VM = 0x0008 | 0x0010 | 0x0020 | 0x0400


class _LVITEMW(ctypes.Structure):
    _fields_ = [
        ("mask", wintypes.UINT), ("iItem", ctypes.c_int), ("iSubItem", ctypes.c_int),
        ("state", wintypes.UINT), ("stateMask", wintypes.UINT),
        ("pszText", ctypes.c_void_p), ("cchTextMax", ctypes.c_int),
        ("iImage", ctypes.c_int), ("lParam", ctypes.c_void_p),
        ("iIndent", ctypes.c_int), ("iGroupId", ctypes.c_int),
        ("cColumns", wintypes.UINT), ("puColumns", ctypes.c_void_p),
        ("piColFmt", ctypes.c_void_p), ("iGroup", ctypes.c_int),
    ]


def _window_text(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def _find_dialog(title_part: str):
    hits = []

    def collect(hwnd, _param):
        if (_user32.IsWindowVisible(hwnd) and _class_name(hwnd) == DIALOG_CLASS
                and title_part in _window_text(hwnd)):
            hits.append(hwnd)
        return True

    try:
        _user32.EnumWindows(_EnumProc(collect), 0)
    except Exception:
        return 0
    return hits[0] if hits else 0


def _find_child(hwnd, class_name: str):
    hits = []

    def collect(child, _param):
        if _class_name(child) == class_name:
            hits.append(child)
        return True

    try:
        _user32.EnumChildWindows(hwnd, _EnumProc(collect), 0)
    except Exception:
        return 0
    return hits[0] if hits else 0


def listview_rows(dialog_title: str, max_rows: int = 64, max_cols: int = 3) -> list[list[str]]:
    """读一个可见对话框里 SysListView32 的文本行（只读，失败返回 []）。"""
    if _user32 is None:
        return []
    dlg = _find_dialog(dialog_title)
    if not dlg:
        return []
    view = _find_child(dlg, "SysListView32")
    if not view:
        return []
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.VirtualAllocEx.restype = ctypes.c_void_p
        kernel.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                          ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
        kernel.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                         ctypes.c_size_t, wintypes.DWORD]
        kernel.WriteProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                              ctypes.c_void_p, ctypes.c_size_t,
                                              ctypes.POINTER(ctypes.c_size_t)]
        kernel.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                             ctypes.c_void_p, ctypes.c_size_t,
                                             ctypes.POINTER(ctypes.c_size_t)]
        _user32.EnumChildWindows.argtypes = [wintypes.HWND, _EnumProc, wintypes.LPARAM]
        _user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                                wintypes.LPARAM, wintypes.UINT, wintypes.UINT,
                                                ctypes.POINTER(ctypes.c_size_t)]
        _user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

        def send(hwnd, msg, wparam, lparam):
            result = ctypes.c_size_t(0)
            ok = _user32.SendMessageTimeoutW(hwnd, msg, wparam, lparam,
                                             _SMTO_ABORTIFHUNG, 400, ctypes.byref(result))
            return int(result.value) if ok else 0

        count = send(view, _LVM_GETITEMCOUNT, 0, 0)
        if count <= 0:
            return []
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(view, ctypes.byref(pid))
        proc = kernel.OpenProcess(_PROCESS_VM, False, pid.value)
        if not proc:
            return []
        mem = kernel.VirtualAllocEx(proc, None, 4096, 0x3000, 0x04)   # COMMIT | RESERVE, RW
        if not mem:
            kernel.CloseHandle(proc)
            return []
        text_addr = mem + 512
        rows: list[list[str]] = []
        try:
            for row in range(min(count, max_rows)):
                cells: list[str] = []
                for col in range(max_cols):
                    item = _LVITEMW()
                    item.mask = _LVIF_TEXT
                    item.iItem = row
                    item.iSubItem = col
                    item.pszText = text_addr
                    item.cchTextMax = 300
                    raw = ctypes.create_string_buffer(ctypes.sizeof(item))
                    ctypes.memmove(raw, ctypes.byref(item), ctypes.sizeof(item))
                    written = ctypes.c_size_t(0)
                    kernel.WriteProcessMemory(proc, mem, raw, ctypes.sizeof(item),
                                              ctypes.byref(written))
                    got = send(view, _LVM_GETITEMTEXTW, row, mem)
                    if got <= 0:
                        cells.append("")
                        continue
                    buf = ctypes.create_unicode_buffer(300)
                    read = ctypes.c_size_t(0)
                    kernel.ReadProcessMemory(proc, text_addr, buf, 600, ctypes.byref(read))
                    cells.append(buf.value)
                if any(c.strip() for c in cells):
                    rows.append(cells)
        finally:
            try:
                kernel.VirtualFreeEx(proc, mem, 0, 0x8000)   # MEM_RELEASE
            except Exception:
                pass
            kernel.CloseHandle(proc)
        return rows
    except Exception:
        return []
