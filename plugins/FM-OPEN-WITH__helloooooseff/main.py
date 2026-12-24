#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""FM-OPEN-WITH：用你自己指定的软件打开字体文件。

右键任意字族 →「插件 ›」→ 选一个已配置的软件 → 用那个软件打开这个字族的字体文件。
设置面板（设置 → 插件 → 齿轮）里自动列出本机已安装的软件（可勾选、可手动加 exe、最多 15 个），
保存后立刻生效。

与主程序只有两条通道（与其他插件一致）：

1. stdin/stdout 上的 JSON 行：`{"type":"init",…}` 握手、`{"type":"invoke",…}` 调用；
2. 本地 HTTP API（用 init 里给的受限令牌，权限只有 `read:fonts`）。

两套菜单形态（为什么有两套）：
FontManager 2.9.4 的插件菜单来自 plugin.json 里的**静态 `menus`**，不支持运行时动态菜单。
所以：

- **立即可用**：静态菜单「用指定软件打开…」→ 打开插件自己面板的「选择软件」页（`/pick`），
  页面上列出已配置的软件，点一个就用它打开；另一个静态项「选择要用的软件…」挂在插件行右键，
  等同点齿轮。
- **向前兼容**：init 握手后（以及每次保存设置后）向 stdout 发一行
  `{"type":"menus","menus":[…]}` —— 已配置的软件每项是 `{"title":"用 <name> 打开","on":"family"}`，
  末尾再带 `{"title":"选择要用的软件…","on":"plugin"}`（**整份替换**语义）。
  支持动态菜单的新版主程序会直接列出「用 X 打开」；旧主程序不认这个 type，静默忽略，无害。
  配置为空时发静态两项，把菜单复位。
- ctx 里收到「用 X 打开」这种动态标题 → 直接打开对应软件（不弹面板）；
  收到「用指定软件打开…」→ 走 `/pick` 选择页。

主程序 API 的短时缓存：`GET /fonts/{family}` 首次要 ~300ms（主程序现查数据库），
同一次点选流程里面板的 `/api/faces` 与 `/api/launch` 问的是同一个字族 —— 所以
`api_get()` 对**成功**的 `/fonts/` 响应做 30 秒 TTL 缓存（最多 32 条，只读复用），
错误绝不缓存。只缓存路径以 `/fonts/` 开头的 GET，`/health` 等接口照旧每次直连。
设置环境变量 `FM_OPEN_WITH_NO_CACHE=1` 可以临时关掉缓存（排障 / 测试用），
`clear_api_cache()` 随时清空。
"""

import json
import os
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

import config
import launcher
import panel

API_BASE = ""
API_TOKEN = ""

# 静态菜单项（与 plugin.json 里的 menus 保持一致）
MENU_PICK = "用指定软件打开…"
MENU_CHOOSE_APP = "选择要用的软件…"

# 动态菜单标题：「用 <name> 打开」
DYNAMIC_PREFIX = "用 "
DYNAMIC_SUFFIX = " 打开"

SETTINGS_PANEL_TITLE = "用指定软件打开 · 设置"
PICK_PANEL_TITLE = "用指定软件打开"

DEFAULT_TIMEOUT = 15

# 动态菜单的硬上限（主程序会按这个口径截断；这里先自己守住）
MAX_MENU_ITEMS = 20
MAX_TITLE_LEN = 40

# 主程序 ≥1.4.3 才处理 open-url（开应用内窗口）；老版本退回系统浏览器
PANEL_WINDOW_SINCE = (1, 4, 3)

# stdout 是协议管道：主线程和面板的 HTTP 线程都会往里写，必须串行化
_STDOUT_LOCK = threading.Lock()

# 主程序 API 短时缓存：只缓存 `/fonts/` 开头的成功 GET（字族详情响应 ~300ms，最值得省）
API_CACHE_TTL = 30
API_CACHE_MAX = 32
API_CACHE_PREFIX = "/fonts/"
# key = (API_BASE, route) → (过期时间戳 time.time()，响应对象)
_API_CACHE = OrderedDict()
_API_CACHE_LOCK = threading.Lock()
# 设成 1 / true / yes / on 时禁用缓存（读环境变量，方便测试与排障）
_CACHE_OFF_VALUES = ("1", "true", "yes", "on")


class ApiError(Exception):
    """主程序返回了 4xx/5xx，或者网络层出错。message 已经是人话。"""


def _cache_enabled():
    """缓存是否开启（每次调用都读环境变量，测试里 patch 环境变量即时生效）。"""
    raw = str(os.environ.get("FM_OPEN_WITH_NO_CACHE") or "").strip().lower()
    return raw not in _CACHE_OFF_VALUES


def clear_api_cache():
    """清空 API 响应缓存（线程安全；测试 / 排障用）。"""
    with _API_CACHE_LOCK:
        _API_CACHE.clear()


# ── stdout 协议 ───────────────────────────────────────────────────────────


def _configure_stdio():
    """stdout 强制 UTF-8 + LF（中文 Windows 上默认是 GBK，主程序按 UTF-8 解析）。

    没有 `reconfigure` 的流（被替换成别的对象时）就跳过，不影响主循环。
    """
    out_cfg = getattr(sys.stdout, "reconfigure", None)
    if out_cfg is not None:
        try:
            out_cfg(encoding="utf-8", newline="\n")
        except Exception:  # noqa: BLE001
            pass
    in_cfg = getattr(sys.stdin, "reconfigure", None)
    if in_cfg is not None:
        try:
            in_cfg(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def _write_line(obj):
    """往 stdout 写一行 JSON（单行、不缩进、UTF-8）。写不出去就放弃，别让插件崩。"""
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _STDOUT_LOCK:
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except Exception:  # noqa: BLE001 - 主程序把管道关了（正在退出）
            pass


def _emit(kind, message):
    _write_line({"type": kind, "message": message})


def log(message):
    _emit("log", message)


def toast(message):
    _emit("toast", message)


def emit_open_url(url, title):
    """请主程序开一个应用内窗口加载 url（1.4.3+）；老主程序会忽略。"""
    _write_line({"type": "open-url", "url": url, "title": title})


def emit_menus(menus):
    """请主程序替换本插件的右键菜单（整份替换语义）。

    老主程序 stdout 分发里没有 `"menus"` 分支，落到 `_ => {}` 静默忽略 —— 所以
    这段代码可以放心地一直发，不需要先问主程序版本。
    """
    _write_line({"type": "menus", "menus": menus})


# ── 本地 API（受限令牌） ──────────────────────────────────────────────────


def _call(method, route, body=None, timeout=DEFAULT_TIMEOUT):
    """调主程序本地 API。

    错误响应的正文是 `{"error": "人话"}`，比 `HTTP Error 400` 有用得多 ——
    这里把它抠出来重新抛，上层直接 toast / 400 给用户。
    """
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        API_BASE + route,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + API_TOKEN,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = (json.loads(exc.read().decode("utf-8", "replace")) or {}).get("error") or ""
        except Exception:  # noqa: BLE001 - 正文不是 JSON 就用状态码兜底
            detail = ""
        raise ApiError(detail or ("HTTP %s" % exc.code))
    except urllib.error.URLError as exc:
        raise ApiError("连不上 FontManager 的本地 API：%s" % exc.reason)
    except ValueError as exc:
        raise ApiError("主程序返回的内容看不懂：%s" % exc)


def api_get(route, timeout=DEFAULT_TIMEOUT):
    """GET 主程序本地 API；`/fonts/` 开头的**成功**响应走 30 秒短缓存。

    只缓存 `route` 以 `/fonts/` 开头的 GET（`/health` 等照旧每次直连），错误
    （ApiError / 任何异常）绝不进缓存 —— 下一次点击会重新问主程序，能立刻恢复。
    缓存 key 带 `API_BASE`，重新 init 换了主程序地址不会串数据。
    返回给调用方的响应对象是**只读共享**的：调用方（launcher / panel）只看不改；
    这里不做深拷贝，省掉每次几百 KB 的 JSON 拷贝。
    """
    key = None
    if _cache_enabled() and isinstance(route, str) and route.startswith(API_CACHE_PREFIX):
        key = (API_BASE, route)
        now = time.time()
        with _API_CACHE_LOCK:
            hit = _API_CACHE.get(key)
            if hit is not None:
                expires_at, cached = hit
                if expires_at > now:
                    _API_CACHE.move_to_end(key)
                    return cached
                _API_CACHE.pop(key, None)
    result = _call("GET", route, None, timeout)
    if key is not None:
        with _API_CACHE_LOCK:
            _API_CACHE[key] = (time.time() + API_CACHE_TTL, result)
            _API_CACHE.move_to_end(key)
            while len(_API_CACHE) > API_CACHE_MAX:
                _API_CACHE.popitem(last=False)
    return result


def api_post(route, body, timeout=DEFAULT_TIMEOUT):
    return _call("POST", route, body, timeout)


# ── 菜单 ──────────────────────────────────────────────────────────────────


def static_menus():
    """plugin.json 里那两项：字族右键的「用指定软件打开…」+ 插件行的「选择要用的软件…」。"""
    return [
        {"title": MENU_PICK, "on": "family"},
        {"title": MENU_CHOOSE_APP, "on": "plugin"},
    ]


def dynamic_title(app):
    """一个已配置软件的动态菜单标题：「用 <name> 打开」（≤40 字）。"""
    app = app if isinstance(app, dict) else {}
    name = str(app.get("name") or "").strip()
    if not name:
        name = os.path.splitext(os.path.basename(str(app.get("exe") or "")))[0].strip() or "软件"
    return (DYNAMIC_PREFIX + name + DYNAMIC_SUFFIX)[:MAX_TITLE_LEN]


def build_menus(apps):
    """已配置软件 → 一份完整的菜单（整份替换用）。

    没配置任何软件时退回静态两项（等于把菜单复位）。
    """
    usable = [
        a
        for a in (apps or [])
        if isinstance(a, dict) and str(a.get("exe") or "").strip()
    ][: config.MAX_APPS]
    if not usable:
        return static_menus()
    menus = [{"title": dynamic_title(app), "on": "family"} for app in usable]
    menus.append({"title": MENU_CHOOSE_APP, "on": "plugin"})
    return menus[:MAX_MENU_ITEMS]


def publish_menus():
    """把当前配置对应的菜单发给主程序（init 后、每次保存设置后）。"""
    menus = build_menus(config.list_apps())
    emit_menus(menus)
    log("菜单已发布：%d 项" % len(menus))
    return menus


def _match_dynamic_app(menu, apps):
    """菜单标题 → 已配置的软件；不是动态项就返回 None。"""
    text = str(menu or "").strip()
    if not text:
        return None
    for app in apps or []:
        if not isinstance(app, dict):
            continue
        if dynamic_title(app) == text:
            return app
    return None


# ── 打开面板 ──────────────────────────────────────────────────────────────


def _main_supports_panel_window():
    """主程序 ≥1.4.3 才会处理 open-url（应用内窗口）；问不到版本就当不支持。"""
    try:
        version = str((api_get("/health") or {}).get("version") or "")
        parts = tuple(int(x) for x in version.split(".")[:3])
        return parts >= PANEL_WINDOW_SINCE
    except Exception:  # noqa: BLE001 - 版本问不到就走浏览器兜底
        return False


def _show_url(url, title):
    """把 url 交给主程序（应用内窗口）；老主程序退回系统浏览器。"""
    if _main_supports_panel_window():
        emit_open_url(url, title)
    else:
        panel.open_in_browser(url)


def open_settings():
    """打开设置面板（齿轮 / 插件行「选择要用的软件…」都走这里）。"""
    url = panel.open_panel()
    _show_url(url, SETTINGS_PANEL_TITLE)
    log("设置面板已打开：%s" % url)


def open_pick(family):
    """打开「选择软件」页（静态菜单「用指定软件打开…」走这里）。"""
    url = panel.open_pick_url(family)
    _show_url(url, PICK_PANEL_TITLE)
    log("选择软件页面已打开（字族：%s）：%s" % (family or "?", url))


# ── 业务 ──────────────────────────────────────────────────────────────────


def launch_with(app, family):
    """用 app 打开 family 的字体文件（右键菜单里直接点动态项走这里）。"""
    name = str(app.get("name") or "").strip() or os.path.basename(str(app.get("exe") or ""))
    try:
        result = launcher.open_family_with(app, family, api_get)
    except launcher.LaunchError as exc:
        toast("失败：%s" % exc)
        log("用「%s」打开「%s」失败：%s" % (name, family, exc))
        return
    toast("已用「%s」打开「%s」" % (result.get("app") or name, family))
    log("已用「%s」打开「%s」→ %s" % (result.get("app") or name, family, result.get("path") or ""))


def on_context_menu(payload):
    """右键菜单调用（字族右键 / 插件行右键都走 context-menu 钩子）。"""
    payload = payload if isinstance(payload, dict) else {}
    family = str(payload.get("family") or "").strip()
    menu = str(payload.get("menu") or "").strip()

    # 1) 插件行右键（不依赖具体字族）：等同点齿轮
    if menu == MENU_CHOOSE_APP or menu.startswith(MENU_CHOOSE_APP.rstrip("…")):
        open_settings()
        return

    # 2) 动态菜单项：「用 X 打开」—— 直接打开 X，不弹面板
    apps = config.list_apps()
    matched = _match_dynamic_app(menu, apps)
    if matched is not None:
        if not family:
            # 动态项都是 on:family 的，理论上不会没 family；真遇到就退回设置页
            log("动态菜单项「%s」没有带字族，改为打开设置面板" % menu)
            open_settings()
            return
        launch_with(matched, family)
        return

    # 3) 静态菜单项「用指定软件打开…」：开选择页
    if menu.startswith(MENU_PICK.rstrip("…")) or not menu:
        if family:
            open_pick(family)
        else:
            open_settings()
        return

    # 4) 认不出来的标题（比如配置刚被改掉、菜单还是旧的）：退到设置页，别让点击没反应
    log("认不出的菜单项：%s" % menu)
    if family:
        open_pick(family)
    else:
        open_settings()


# ── 主循环 ────────────────────────────────────────────────────────────────


def _handle_invoke(hook, payload):
    if hook == "settings":
        open_settings()
        return
    if hook == "context-menu":
        on_context_menu(payload)
        return
    log("不认识的钩子：%s" % hook)


def main():
    global API_BASE, API_TOKEN
    _configure_stdio()
    # 面板线程要用的两样东西（panel 不 import main，避免循环依赖）
    panel.set_on_config_saved(publish_menus)
    panel.set_api_get(api_get)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            log("收到非 JSON 行，忽略")
            continue
        if not isinstance(msg, dict):
            log("收到非对象 JSON，忽略")
            continue
        kind = msg.get("type")
        if kind == "init":
            API_BASE = str(msg.get("apiBase") or "")
            API_TOKEN = str(msg.get("apiToken") or "")
            log(
                "已就绪：apiBase=%s，已配置 %d 个软件"
                % (API_BASE, len(config.list_apps()))
            )
            try:
                publish_menus()
            except Exception as exc:  # noqa: BLE001 - 发菜单失败不该拦着插件跑
                log("发布菜单失败：%s" % exc)
        elif kind == "invoke":
            try:
                _handle_invoke(msg.get("hook"), msg.get("payload") or {})
            except Exception as exc:  # noqa: BLE001 - 插件崩了用户什么都看不到
                toast("失败：%s" % exc)
                log("处理调用异常：%s" % traceback.format_exc(limit=3).replace("\n", " | "))
        else:
            # 主程序以后可能加新消息类型；不认识的记一行就好
            log("不认识的消息类型：%s" % kind)


if __name__ == "__main__":
    main()
