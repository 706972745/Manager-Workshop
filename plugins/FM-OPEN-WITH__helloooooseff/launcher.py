# -*- coding: utf-8 -*-
"""把「用某个软件打开某个字族」真正落地：找字体文件 → 起目标软件。

两件事分得很开：

- `resolve_font_file()` 只问主程序要字族详情，从 `faces` 里挑一个有路径的字面
  （默认字面，或调用方指定的 `face_index`）；
- `launch_app()` 只负责把 `<exe> <font 文件>` 这个进程拉起来，不等待、不接管输出。

多字面：同一字族可以有多个字面（style），各有自己的文件路径（如 Regular / Bold /
Italic）。`_available_faces()` 把「有非空 path」的字面按原顺序过滤出来，
`list_faces()` 与 `resolve_font_file()` 都以**过滤后的列表**为准编号（0 起）——
这样面板先调 `/api/faces` 拿到的下标，随后传给 `/api/launch` 的 `face` 一定是同一个字面。

为什么子进程的 stdin / stdout / stderr 一律 `DEVNULL`：插件的 stdout 是跟主程序的
JSON 协议管道，子进程要是继承了它，目标软件往 stdout 吐一行字就会把协议搞坏。
同理 `close_fds=True` 不把插件的管道句柄漏给子进程。`shell=False`（默认）是必须的：
路径里有空格 / 中文 / `&`，走 cmd 会被拆词甚至当成命令执行。
"""

import os
import subprocess
import urllib.parse

# 插件是 Windows 专用（winreg 探测 + Windows 路径 + 用 exe 起进程）。
# 在别的系统上导入本模块不报错，真去打开的时候才抛人话错误。
IS_WINDOWS = os.name == "nt"


class LaunchError(Exception):
    """打开失败（字体找不到 / exe 失效 / 起不来 / 字面编号不对）。message 已经是人话中文。"""


def _available_faces(data):
    """从字族详情的 `faces` 里挑出有非空 `path` 的字面，保持原顺序。

    返回的是原 face dict 的列表（不复制字段）。**下标以这个列表为准（0 起）**：
    `/api/faces` 与 `/api/launch` 都走这里，保证同一 family 的下标一致。
    """
    faces = data.get("faces") if isinstance(data, dict) else None
    if not isinstance(faces, list):
        return []
    out = []
    for face in faces:
        if not isinstance(face, dict):
            continue
        if str(face.get("path") or "").strip():
            out.append(face)
    return out


def default_face_index(faces):
    """默认字面的下标：第一个 `style` 为 Regular（大小写不敏感）的字面；没有就 0。

    `faces` 传 `_available_faces()` 过滤后的列表；空列表返回 None —— 调用方
    （`list_faces` / `resolve_font_file`）已经先挡掉空列表，这里的 None 只是兜底。
    """
    if not isinstance(faces, list) or not faces:
        return None
    for index, face in enumerate(faces):
        if not isinstance(face, dict):
            continue
        if str(face.get("style") or "").strip().lower() == "regular":
            return index
    return 0


def _fetch_faces(family, api_get):
    """校验字族名并向主程序要 `/fonts/{family}`，返回可用的字面列表。

    `api_get(route)` 由 main 传进来（带 Bearer 令牌与短时缓存的那套），这里不自己拼 HTTP。
    任何失败都抛 `LaunchError`（人话消息）。
    """
    name = str(family or "").strip()
    if not name:
        raise LaunchError("没有拿到字族名，无法定位字体文件")

    route = "/fonts/%s" % urllib.parse.quote(name, safe="")
    try:
        data = api_get(route)
    except Exception as exc:  # noqa: BLE001 - 上层要的是人话，不是堆栈
        # main.ApiError 的 message 本来就是主程序给的人话（「找不到这个字族」等）
        raise LaunchError("问主程序要字体文件失败：%s" % exc)
    return _available_faces(data)


def list_faces(family, api_get):
    """列出字族的可选择字面（给面板的 `/api/faces` 用）。

    返回：`{"family": <字族名>, "faces": [{"index", "style", "file", "exists",
    "is_default"}, ...], "default": <默认字面下标>}`。

    只给**文件名**（basename），不向页面泄露本机完整路径 —— 页面只需要展示，
    真正打开时用的是后端按 `face` 下标自己重新解析出来的路径。
    没有可用字面时抛 `LaunchError`（人话消息）。
    """
    name = str(family or "").strip()
    faces = _fetch_faces(name, api_get)
    if not faces:
        raise LaunchError("这个字族没有可用的字体文件（可能还没扫描完，或路径已失效）")

    default = default_face_index(faces)
    if default is None:  # 兜底：faces 非空时不该走到这里
        default = 0
    items = []
    for index, face in enumerate(faces):
        path = str(face.get("path") or "").strip()
        items.append(
            {
                "index": index,
                "style": str(face.get("style") or "").strip(),
                "file": os.path.basename(path),
                "exists": os.path.isfile(path),
                "is_default": index == default,
            }
        )
    return {"family": name, "faces": items, "default": default}


def resolve_font_file(family, api_get, face_index=None):
    """按字族名找到要打开的字体文件，返回 `(字体文件绝对路径, 字面 style)`。

    - `face_index is None`：默认字面 —— `faces` 里优先 `style == "Regular"`，
      没有就取第一个有路径的字面。为什么优先 Regular —— 一个字族常常装着 Thin /
      Black 十几个字重，随手点开想看的是最普通的那个。
    - `face_index` 给了：必须是合法的整数字面下标（0 起，按过滤后的列表算）；
      非 int / bool / 负数 / 越界都抛 `LaunchError`（人话消息）。

    `api_get(route)` 由 main 传进来（带 Bearer 令牌的那套），这里不自己拼 HTTP。
    失败一律抛 `LaunchError`：上层无论是 toast 还是 HTTP 400 都直接用它。
    """
    if face_index is not None:
        # bool 是 int 的子类，`True` 不能当字面编号 1 用
        if isinstance(face_index, bool) or not isinstance(face_index, int) or face_index < 0:
            raise LaunchError("字面编号不对")

    faces = _fetch_faces(family, api_get)
    if not faces:
        if face_index is not None:
            raise LaunchError("这个字面已经不在列表里了，请返回重新选择")
        raise LaunchError("这个字族没有可用的字体文件（可能还没扫描完，或路径已失效）")

    if face_index is None:
        index = default_face_index(faces)
        if index is None:  # 兜底：faces 非空时不该走到这里
            index = 0
    else:
        if face_index >= len(faces):
            raise LaunchError("这个字面已经不在列表里了，请返回重新选择")
        index = face_index

    chosen = faces[index]
    path = str(chosen.get("path") or "").strip()
    if not os.path.isfile(path):
        raise LaunchError("字体文件已经不在那个位置了：%s" % path)
    return path, str(chosen.get("style") or "").strip()


def launch_app(app, font_path):
    """用 `app["exe"]` 打开 `font_path`，返回软件显示名。失败抛 `LaunchError`。

    不等待、不回读输出：软件是用户自己的，插件只负责把它拉起来。
    """
    if not IS_WINDOWS:
        raise LaunchError("目前仅支持 Windows")

    app = app if isinstance(app, dict) else {}
    exe = str(app.get("exe") or "").strip()
    name = str(app.get("name") or "").strip() or os.path.splitext(os.path.basename(exe))[0] or "软件"
    if not exe:
        raise LaunchError("「%s」没有配置 exe 路径，请到设置里补上" % name)
    if not os.path.isfile(exe):
        raise LaunchError(
            "「%s」的可执行文件已经不在了：%s —— 请到 设置 → 插件 → 齿轮 里更新或移除它"
            % (name, exe)
        )
    if not str(font_path or "").strip() or not os.path.isfile(font_path):
        raise LaunchError("字体文件不存在：%s" % font_path)

    try:
        subprocess.Popen(
            [exe, font_path],
            cwd=os.path.dirname(exe) or None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except (OSError, ValueError) as exc:
        raise LaunchError("启动「%s」失败：%s" % (name, exc))
    return name


def open_family_with(app, family, api_get, face_index=None):
    """用 `app` 打开 `family` 的字体文件（`face_index` 缺省 = 默认字面）。

    成功返回 `{"app": 软件名, "style": 字面 style, "path": 字体文件路径}`；
    任何一步失败都抛 `LaunchError`。
    """
    font_path, style = resolve_font_file(family, api_get, face_index=face_index)
    name = launch_app(app, font_path)
    return {"app": name, "style": style, "path": font_path}
