#!/usr/bin/env python3
"""FM-FONT-SNIFF 入口：读 stdin 的 JSON 行，分发 init / invoke。

主线程**只做分发**：任何一次扫描（COM、ExtendScript、读几百个字体文件）都可能
花几秒，放在主线程会让「再点一次齿轮」「再点一次菜单」全部排队。所以重活都扔到
daemon 线程，主线程继续读 stdin。
"""

from __future__ import annotations

import atexit
import json
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import api          # noqa: E402
import config       # noqa: E402
import execute      # noqa: E402
import menu         # noqa: E402
import selfcheck    # noqa: E402
import sniff        # noqa: E402
import sources      # noqa: E402
import state        # noqa: E402
from locales import set_locale, t  # noqa: E402
from proto import log, progress, toast   # noqa: E402

PLUGIN_ID = "FM-FONT-SNIFF"
POLL_INTERVAL = 3.0
FAST_POLL_INTERVAL = 0.12  # CorelDRAW 窗口快路的轮询间隔（只看窗口，约 3–10ms/次）
PROBE_COOLDOWN = 12.0      # 轻量探测「文档有没有换」的间隔（1–2 秒一次）
SCAN_COOLDOWN = 15.0       # 文档确实换了，两次全量扫描的最短间隔
DOC_CACHE = 600.0          # 同一份文档在这段时间内不重复全量扫描
WATCH_INTERVAL = 2.5

_scanning = threading.Lock()
_last_result = None
_last_publish_at = 0.0
_last_doc_key = ""
_seen: dict[str, tuple] = {}
_last_scan_at = 0.0
_last_probe_at = 0.0
_last_empty = ""             # 上一次「读不到文档」的原因，用来避免每轮都弹同一条
_panel_key = ""              # 上一次推给用户的待确认内容（文档 + 字体指纹）
_initialized = False
_reverted = False

APP_LABELS = {"coreldraw": "CorelDRAW", "illustrator": "Illustrator",
              "photoshop": "Photoshop"}


# ── 消息分发 ──────────────────────────────────────────────────────────

def handle_init(msg: dict) -> None:
    global _initialized
    api.set_api(str(msg.get("apiBase") or ""), str(msg.get("apiToken") or ""))
    cfg = config.load(force=True)
    set_locale(cfg.get("locale"))
    _initialized = True
    log(f"{PLUGIN_ID} 已就绪（api={api.api_base() or '未提供'}）")

    threading.Thread(target=_self_check, daemon=True).start()
    threading.Thread(target=_warm_library, daemon=True).start()
    threading.Thread(target=_poll_loop, daemon=True).start()
    threading.Thread(target=_watch_loop, daemon=True).start()
    atexit.register(_on_exit)


def _warm_library() -> None:
    """启动后就在后台预热：字体库拉进内存、面板服务先起好。

    这样第一份文档弹缺字体框时，不用再等 ~2 秒拉字体库、也不用等绑端口。
    """
    try:
        sniff.warm_library_async()
    except Exception as exc:
        log(f"字体库预热失败：{exc}")
    try:
        from ui import web_panel
        web_panel.warm()
    except Exception as exc:
        log(f"面板服务预热失败：{exc}")


def _self_check() -> None:
    try:
        info = selfcheck.run()
    except Exception as exc:
        log(f"自检异常：{exc}")
        return
    if info.get("error"):
        log(f"自检失败：{info['error']}")
        return
    log(selfcheck.summary_line(info))
    missing = info.get("missing") or ()
    if "write:fonts" in missing or "read:fonts" in missing:
        # 这是插件形态最大的摩擦，必须第一时间说，别等用户点了才失败
        toast(t("toast.permMissing"))
    elif info.get("gate") == "blocked":
        # token 权限齐了，但主程序的总开关没开——不说的话用户会以为插件坏了
        toast(t("toast.gateOff"))


def handle_invoke(hook: str, payload: dict) -> None:
    payload = payload or {}
    if hook == "settings":
        from ui.settings import open_settings_panel
        open_settings_panel()
        return
    if hook != "context-menu":
        log(f"忽略未处理的钩子：{hook}")
        return

    key = menu.dispatch_key(payload.get("menu") or "")
    if not key:
        log(f"未知菜单项：{payload.get('menu')!r}")
        return
    if key == menu.SCAN_DOC:
        _spawn(_do_scan_open)
    elif key == menu.PREFLIGHT:
        _spawn(_do_preflight)
    elif key == menu.LAST_RESULT:
        _spawn(_do_last_result)
    elif key == menu.UNDO:
        _spawn(_do_undo)


def _spawn(fn) -> None:
    def wrapper():
        try:
            fn()
        except Exception as exc:  # 任何异常都不许把插件带崩
            log(f"动作异常：{type(exc).__name__}: {exc}")

    threading.Thread(target=wrapper, daemon=True).start()


# ── 三个菜单动作 ──────────────────────────────────────────────────────

_waiting = threading.Lock()


def _do_scan_open() -> None:
    if not _acquire_scan(quiet=True):
        # 后台轮询正在读同一份文档：别起第二个 COM（会把两边都读空），
        # 等它读完直接把结果复用给用户。
        threading.Thread(target=_reuse_background_scan, daemon=True).start()
        return
    try:
        if not api.configured():
            toast(t("err.api", msg="尚未初始化"))
            return
        # 大文档实测要 40–80 秒（2542 个对象）。先给一条提示和进度条，
        # 否则用户点完菜单毫无反应，只会以为插件坏了——这是「没法正常工作」的主因。
        toast(t("toast.reading"))
        progress(t("toast.reading"), running=True)
        report: dict = {}
        try:
            result = sniff.scan_open(report=report)
        except api.ApiError as exc:
            progress(t("toast.scanFail", msg=exc.message), running=False)
            toast(t("err.noLib", msg=exc.message))
            return
        except TimeoutError as exc:
            progress(t("err.timeout"), running=False)
            toast(t("err.timeout"))
            log(f"采集超时：{exc}")
            return
        except RuntimeError as exc:
            progress(t("toast.scanFail", msg=str(exc)), running=False)
            toast(t("toast.scanFail", msg=str(exc)))
            return

        if not result.docs:
            why = _why_empty(report)
            progress(why, running=False)
            toast(why)
            return
        counts = result.counts()
        progress(t("toast.readDone", n=len(result.needs),
                   k=counts.get("needConfirm", 0)), running=False)
        _publish(result)
        _apply_green(result)
        doc_title = result.docs[0].info.title if result.docs else ""
        _open_panel_if_needed(result, doc_title)
    finally:
        _release_scan()


def _reuse_background_scan() -> None:
    """等后台那次扫描收尾，直接复用它的结果。

    用户点菜单时如果轮询正在读，硬起第二个 COM 会把两边都读空（真机实测），
    所以这里只等：锁一放，就拿刚发布的结果开面板。只有结果够新才复用，
    否则宁可让用户再点一次，也不拿上一份文档冒充这一份。
    """
    if not _waiting.acquire(blocking=False):
        return                     # 已经有一个在等了，别叠罗汉弹一堆窗口
    try:
        toast(t("toast.busyWait"))
        deadline = time.time() + 200
        while time.time() < deadline:
            time.sleep(0.4)
            if _scanning.locked():
                continue
            result = _last_result
            fresh = time.time() - _last_publish_at < 120
            if result is not None and fresh:
                doc_title = result.docs[0].info.title if result.docs else ""
                _open_panel_if_needed(result, doc_title)
            else:
                toast(t("win.scanning"))
            return
        toast(t("win.scanning"))
    finally:
        _waiting.release()


def _why_empty(report: dict) -> str:
    """把采集层回传的空结果原因翻成人话。

    以前一律说「当前没有在设计软件里打开文档」——用户明明开着文档，看到这句
    只会认为插件坏了。现在按原因分开说：软件没开 / 开着但没文档 / 文档里没文字 /
    COM 被占用 / **软件自己弹着对话框** / **开了多个实例接到空的那个**。
    """
    report = report or {}
    reason = report.get("reason") or ""
    label = APP_LABELS.get(str(report.get("app") or "").lower(), "设计软件")
    if reason == "not-running":
        return t("err.noProc")
    if reason == "modal":
        # 真机最常见的一种：CDR 弹「替代缺失字体」，文档还没真正打开
        return t("err.modal", app=label,
                 title=str(report.get("dialog") or "…"))
    if reason == "multi":
        return t("err.multi", app=label, n=int(report.get("instances") or 0))
    if reason == "com-error":
        return t("err.comBusy")
    if reason == "no-fonts":
        return t("win.empty")
    return t("toast.noApps")


def _do_preflight() -> None:
    from ui.pick import pick_paths

    paths = pick_paths()
    if not paths:
        return
    if not _acquire_scan():
        return
    try:
        report: dict = {}
        result = sniff.preflight(paths, report=report)
        if not result.docs:
            # 「字体全部内嵌」「解析超时」「真的没有文字」要分开说，否则用户以为插件坏了
            if report.get("timeout"):
                toast(t("win.tooSlow"))
            elif report.get("embedded"):
                toast(t("win.embeddedOnly"))
            else:
                toast(t("win.empty"))
            return
        _publish(result)
        _apply_green(result)
        _open_panel_if_needed(result, result.docs[0].info.title if result.docs else "")
    except api.ApiError as exc:
        toast(t("err.noLib", msg=exc.message))
    except TimeoutError as exc:
        toast(t("err.timeout"))
        log(f"预检超时：{exc}")
    except RuntimeError as exc:
        toast(t("toast.scanFail", msg=str(exc)))
    finally:
        _release_scan()


def _do_last_result() -> None:
    global _last_result
    result = _last_result
    if result is None:
        saved = state.get_last_result()
        if not saved:
            # 别复用「没有可撤销的启用记录」那句：用户点的是「查看结果」，
            # 回一句撤销的文案会让人以为点错了菜单
            toast(t("toast.noResult"))
            return
        try:
            from model import SniffResult
            result = SniffResult.from_state(saved)
        except Exception as exc:
            log(f"恢复上次结果失败：{exc}")
            toast(t("toast.noResult"))
            return
    _open_panel(result)


def _do_undo() -> None:
    try:
        count = execute.undo()
    except api.ApiError as exc:
        toast(t("err.api", msg=exc.message))
        return
    if count:
        toast(t("toast.undone", n=count))
    else:
        toast(t("toast.nothing"))


# ── 结果处理 ──────────────────────────────────────────────────────────

def _publish(result) -> None:
    global _last_result, _last_publish_at, _last_doc_key
    _last_result = result
    _last_publish_at = time.time()
    _last_doc_key = result.docs[0].info.id if result.docs else ""
    try:
        state.set_last_result(result.to_state())
    except Exception as exc:
        log(f"保存上次结果失败：{exc}")


def _apply_green(result) -> int:
    try:
        count = sniff.apply_green_silently(result)
    except execute.GateError:
        toast(t("toast.gate403"))
        return 0
    except api.ApiError as exc:
        if exc.is_forbidden:
            toast(t("toast.gate403"))
        else:
            log(f"启用绿色项失败：{exc.message}")
        return 0
    if count:
        log(f"绿色项已自动启用 n={count}")
    return count


def _panel_key_of(result) -> str:
    """这份结果的身份：文档 + 字体指纹。用来判断「是不是同一批待确认项」。"""
    if not result.docs:
        return ""
    doc = result.docs[0]
    return f"{doc.info.id}|{sniff.fonts_hash(doc.fonts)}"


def _open_panel(result) -> None:
    global _panel_key
    _panel_key = _panel_key_of(result)
    from ui.panel import open_panel
    open_panel(result)


def _open_panel_if_needed(result, doc_title: str = "") -> bool:
    """只有「还有字体没启用 / 库里没有」时才弹窗；全都就绪就只提示一句。

    嗅探/预检这类动作也走同一条规则：文档用到的字体全都已经启用时，
    没必要再弹一个大面板占据屏幕。用户仍可随时用「查看上次结果」主动看清单。
    返回是否真的弹了窗。
    """
    attention = result.attention_count()
    if not attention:
        log("字体全部已启用，跳过弹窗")
        toast(t("toast.allReady"))
        return False
    _open_panel(result)
    return True


def _open_panel_once(result) -> bool:
    """同一份文档、同一批待确认内容只自动推一次窗口。

    用户抱怨的正是「文档开着，可确认的窗口一直不出现」——以前轮询只弹一条 toast，
    必须再点一次菜单才有窗口。现在文档一就绪就把窗口推出来；同一批内容只推一次，
    免得每轮都跳一个窗口出来。
    """
    key = _panel_key_of(result)
    if not key or key == _panel_key:
        return False
    _open_panel(result)
    return True


def _acquire_scan(quiet: bool = False) -> bool:
    if not _scanning.acquire(blocking=False):
        if not quiet:
            toast(t("win.scanning"))
        return False
    return True


def _release_scan() -> None:
    try:
        _scanning.release()
    except RuntimeError:
        pass


# ── 后台轮询：发现在用软件里有文档，就扫一次 ──────────────────────────
#
# CorelDRAW 走「只看窗口」的快路（零 COM）：
#   * 主窗口标题里就带当前 .cdr 的完整路径（``CorelDRAW - E:\...\a.cdr``），拿到路径
#     直接离线读文件里的字体清单（sources.files.parse_cdr：metadata.xml 的 <FontsUsed>
#     或 RIFF 的 font 表，参考开源 libcdr 的读法）——毫秒级，不用等 30–80 秒的 COM 遍历；
#   * 它停在自己的模态框上（最常见「替代缺失字体」）时也绝不碰 COM：实测这样会把
#     CorelDRAW 2022 直接弄崩（CrlPlatform.dll 0xc000041d）。改成把框里的缺失字体
#     清单读出来，直接弹字体面板。
# 只有标题里拿不到磁盘路径（未保存的新文档）才退回老的 COM 扫描；Adobe 仍走 ExtendScript。

_last_scan_ok_at = 0.0        # 最近一次扫描确认过文档的时间（含「同一份文档、结果没变」）
_prev_doc_id = ""             # 上一次轮询看到的文档 id：换了文档要清掉「弹过窗」的记忆
_poll_file = ("", 0.0)        # 上次离线解析的 (路径, mtime)
_poll_file_at = 0.0
_last_dialog = ""             # 上一次处理过的模态框（app|标题）
_no_path_since = 0.0          # 标题里有文档名但还没带磁盘路径的起始时刻（宽限用）
_last_poll_app = ""           # 上一次轮询到的活跃软件（只在其变化时记日志）

# 这些标题的模态框说明「文档缺字体」——框里列着的就是缺哪些，值得单独读出来弹面板
_FONT_DIALOG_HINTS = ("缺失字体", "缺字体", "替代字体", "字体替换", "substitut",
                      "missing font", "font")


def _is_font_dialog(title: str) -> bool:
    low = (title or "").lower()
    return any(word in low for word in _FONT_DIALOG_HINTS)


def _is_busy_dialog(title: str) -> bool:
    """不用用户处理、也不代表「文档卡在字体上」的 CorelDRAW 对话框。

    两类：① 载入文档时的进度/忙碌框，标题就叫「CorelDRAW」，会和「替代缺失字体」
    框交替闪现几秒；② 标准的文件对话框（「打开绘图」/「另存为」），用户自己在
    挑文件，不是缺字体。看见了都别弹 toast，也不记成「已处理」。
    """
    low = (title or "").strip().lower()
    if low.startswith("coreldraw"):
        return True
    if low.startswith(("打开", "另存为", "保存", "open ", "save ")):
        return True
    return False


def _same_doc(app: str) -> bool:
    """当前文档是不是刚扫过的那一份——是就别再全量扫了。

    以前这里拿 ``_last_publish_at`` 判 600 秒有效期，可「同一份文档、字体没变」时
    根本不会 publish，于是 10 分钟后每一轮轮询都做一次全量扫描（实测每 30 秒一次、
    永远停不下来，COM 一直被占着）。现在单独记「最近一次扫描确认的时间」。
    """
    if not _last_doc_key or time.time() - _last_scan_ok_at > DOC_CACHE:
        return False
    key = sources.doc_key(app)
    if not key or key != _last_doc_key:
        return False
    log(f"轮询跳过：文档没变（{key}）")
    return True


def _note_active_doc(doc_id: str) -> None:
    """换文档（或同一份文件关掉再打开）时，把「扫过 / 弹过窗」的记忆清掉。

    以前 ``_seen`` / ``_panel_key`` 只按文档 id 记：同一份文件关掉再打开，字体指纹
    没变，既不重新判定也不弹窗——用户看到的就是「再打开一次没反应」。
    """
    global _prev_doc_id, _panel_key
    if not doc_id:
        _prev_doc_id = ""
        return
    if doc_id != _prev_doc_id:
        _seen.pop(doc_id, None)
        _panel_key = ""
        _prev_doc_id = doc_id


def _poll_loop() -> None:
    global _last_poll_app
    while True:
        interval = POLL_INTERVAL
        try:
            cfg = config.load()
            if (cfg.get("policy") or "ask") == "off":
                time.sleep(interval)
                continue
            if not api.configured():
                time.sleep(interval)
                continue
            # 先看窗口（~3ms、零 COM）：CorelDRAW 在前台或正弹着框时走快路，
            # 每 0.12 秒看一次，用户双击 CDR 后一眨眼就能发现缺字体框；
            # 其它软件（Adobe COM / ExtendScript）仍按 3 秒慢轮询，省得白占 COM。
            state = sources.corel.window_state()
            hot = bool(state.get("instances")) and bool(state.get("foreground") or state.get("dialog"))
            if hot:
                app = sources.APP_COREL
            else:
                app = sources.active_app()
                if not app and sources.corel.is_foreground():
                    # 主程序的活跃软件可能滞后，或刚被结果面板（浏览器）抢走焦点；
                    # 只要前台确实是 CorelDRAW 就照常轮询（只看窗口、零 COM，很便宜）
                    app = sources.APP_COREL
            if app != _last_poll_app:
                _last_poll_app = app
                log(f"轮询目标软件：{app or '（无）'}")
            if app == sources.APP_COREL:
                _poll_corel(cfg, state)
                interval = FAST_POLL_INTERVAL
            elif app:
                _poll_com(app, cfg)
        except TimeoutError as exc:
            log(f"轮询超时：{exc}")
        except Exception as exc:
            log(f"轮询异常：{type(exc).__name__}: {exc}")
        time.sleep(interval)


def _is_untitled(title: str) -> bool:
    """标题是不是「未保存的新文档」（未命名 / Untitled）。"""
    low = (title or "").lower()
    return any(word in low for word in ("未命名", "untitled", "无标题", "未标题"))


def _poll_corel(cfg: dict, state: dict | None = None) -> None:
    """CorelDRAW 轮询：只看窗口（零 COM），文档字体直接离线读文件。"""
    global _last_dialog, _last_scan_at, _poll_file, _poll_file_at, _no_path_since
    if state is None:
        state = sources.corel.window_state()
    dialog = state.get("dialog") or ""
    if dialog:
        _handle_corel_dialog(cfg, dialog)
        return
    if _last_dialog:
        _last_dialog = ""
    title = state.get("title") or ""
    if not title:
        # CorelDRAW 开着但没打开文档：什么都不用做，更不要去碰 COM——
        # 否则用户双击文件的瞬间正好有一次 COM 调用在飞，撞上它的字体对话框会把它弄崩。
        _prev_doc_id = ""
        _no_path_since = 0.0
        return
    path = state.get("path") or ""
    if not path:
        # 标题里有文档名却没带磁盘路径，两种可能：
        # ① CorelDRAW 刚打开文件，标题先只写文件名、过一会儿才补上目录（实测会这样）；
        # ② 真的未保存的新文档（未命名 / Untitled）。
        # ①时绝不能退 COM：COM 扫描一撞上缺字体框就把 CorelDRAW 弄崩。所以给 3 秒
        # 宽限等标题补上路径；「未命名」或过了宽限才退回老的 COM 扫描。
        if _is_untitled(title):
            _poll_com(sources.APP_COREL, cfg)
            return
        now = time.time()
        if not _no_path_since:
            _no_path_since = now
        if now - _no_path_since < 3.0:
            return
        _poll_com(sources.APP_COREL, cfg)
        return
    _no_path_since = 0.0
    key = os.path.normcase(path)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return
    if _poll_file == (key, mtime) and time.time() - _poll_file_at < DOC_CACHE:
        return
    now = time.time()
    if now - _last_scan_at < 1.0:
        return
    _last_scan_at = now
    report: dict = {}
    result = sniff.preflight([path], cfg, report=report)
    _poll_file = (key, mtime)
    _poll_file_at = now
    if not result.docs:
        _report_empty(report)
        return
    doc = result.docs[0]
    _note_active_doc(doc.info.id)
    if not _is_new(doc):
        return
    log(f"轮询命中：app=coreldraw doc={doc.info.title} needs={len(result.needs)}")
    _publish(result)
    _apply_green(result)
    # 弹窗依据 = 是否还有字体没启用 / 库里没有（不看三色）。
    # _apply_green 之后绿色项已 active=True，会被自动排除；
    # 全部都已启用（或系统已装）时 attention=0，安静放过，不打扰用户。
    attention = result.attention_count()
    if attention and not _open_panel_once(result):
        toast(t("toast.found", doc=doc.info.title, n=attention))


def _poll_com(app: str, cfg: dict) -> None:
    """COM / ExtendScript 轮询：Adobe 软件，以及 CorelDRAW 标题里拿不到路径的文档。"""
    global _last_probe_at, _last_scan_at, _last_doc_key, _last_scan_ok_at
    now = time.time()
    # 轻量探测比全量扫描便宜两个数量级（1–2 秒 vs 80 秒），所以放它先跑；
    # 全量扫描的频率由「文档有没有换」决定，而不是由时间硬拦。
    if now - _last_probe_at < PROBE_COOLDOWN:
        return
    # 单飞：菜单扫描 / 目录监听 / 轮询三者必须排队。
    # 实测两个 PowerShell 同时驱动 CorelDRAW 时，后到的那个会拿到
    # Documents.Count=0，看起来像「没有打开的文档」，其实是 COM 被前一个占着。
    if not _scanning.acquire(blocking=False):
        return
    try:
        _last_probe_at = now
        if _same_doc(app):
            return
        if now - _last_scan_at < SCAN_COOLDOWN:
            return
        _last_scan_at = now
        report: dict = {}
        result = sniff.scan_open(cfg, report=report)
    finally:
        _release_scan()
    if not result.docs:
        # 被对话框挡住 / 接到空实例：说一次就够，不用每轮刷
        _report_empty(report)
        return
    doc = result.docs[0]
    _last_doc_key = doc.info.id
    _last_scan_ok_at = time.time()
    _note_active_doc(doc.info.id)
    if not _is_new(doc):
        return
    log(f"轮询命中：app={app} doc={doc.info.title} needs={len(result.needs)}")
    _publish(result)
    _apply_green(result)
    attention = result.attention_count()
    if attention and not _open_panel_once(result):
        toast(t("toast.found", doc=doc.info.title, n=attention))


def _handle_corel_dialog(cfg: dict, dialog: str) -> None:
    """CorelDRAW 停在自己的模态框上：全程不碰 COM，同一句只处理一次。

    是「替代缺失字体」框时，把框里列着的缺失字体读出来，按它们匹配字体库并弹面板
    （和用户手动点「嗅探」看到的是同一套三色/启用规则）；读不到或是别的框就提示一句。
    """
    global _last_dialog, _prev_doc_id
    _prev_doc_id = ""
    key = f"coreldraw|{dialog}"
    if key == _last_dialog:
        return
    if _is_font_dialog(dialog):
        fonts = []
        try:
            fonts = sources.corel.dialog_missing_fonts(dialog)
        except Exception as exc:
            log(f"读取「{dialog}」里的字体失败：{type(exc).__name__}: {exc}")
        if not fonts:
            # 框刚弹出来时列表还没填上（或读不到）：先不记已处理也不提示，
            # 下一轮（0.12 秒后）再看；被别的框挡着时同样等它出现。
            return
        _last_dialog = key
        log(f"轮询没读到文档：modal|{dialog}")
        log("对话框缺失字体：" + "、".join(item["missing"] for item in fonts))
        try:
            result = _result_from_dialog(dialog, fonts, cfg)
        except Exception as exc:
            log(f"对话框字体匹配失败：{type(exc).__name__}: {exc}")
        else:
            _publish(result)
            # 这里故意不 _apply_green：缺失字体正是要用户看一眼、点头启用的，
            # 静默启用会让窗口又「消失」，用户依旧不知道刚才发生了什么。
            # 弹窗依据是「对话框里确实列出了缺失字体」（不看三色）：
            # 全是绿色（库里有、未启用）也必须弹，否则用户不知道能一键启用。
            if result.needs:
                # 同一个框只推一次窗口：CorelDRAW 载入时框会一闪一闪的，
                # 闪掉再出现时别又弹一个新窗口
                if _panel_key != _panel_key_of(result):
                    _open_panel(result)
                return
        toast(_why_empty({"reason": "modal", "app": "coreldraw", "dialog": dialog}))
        return
    if _is_busy_dialog(dialog):
        # 载入文档时的忙碌框，转瞬即逝：不记、不提示，等真正的框或标题出来
        return
    _last_dialog = key
    log(f"轮询没读到文档：modal|{dialog}")
    toast(_why_empty({"reason": "modal", "app": "coreldraw", "dialog": dialog}))


def _result_from_dialog(dialog: str, fonts: list, cfg: dict):
    """把「替代缺失字体」框里的清单做成一份正常的嗅探结果。"""
    from fonts.normalize import split
    from model import EXACT, CollectedDoc, DocInfo, DocSide

    sides = []
    for item in fonts:
        raw = str(item.get("missing") or "").strip()
        if not raw:
            continue
        parts = split(raw)
        sides.append(DocSide(
            raw=raw, family_key=parts.family_key, style_key=parts.style_key,
            weight=parts.weight, italic=parts.italic, width=parts.width,
            usage=(("doc", 1),), source="corel-dialog", confidence=EXACT,
        ))
    info = DocInfo(
        id=f"corel-dialog|{dialog}", path="", title=f"CorelDRAW · {dialog}",
        app="coreldraw", app_version="", source="corel-dialog", confidence=EXACT,
        captured_at=int(time.time()), truncated=False, fonts_hash="",
    )
    return sniff.result_from_docs([CollectedDoc(info=info, fonts=tuple(sides))], cfg, "scan")


def _is_new(doc) -> bool:
    digest = sniff.fonts_hash(doc.fonts)
    previous = _seen.get(doc.info.id)
    _seen[doc.info.id] = (digest, time.time())
    return previous is None or previous[0] != digest


def _report_empty(report: dict) -> None:
    """轮询读不到文档时，只在新原因出现时提示一次。

    只对「用户能动手解决」的两种原因说话：软件自己弹着对话框、开了多个实例。
    其它原因（没开软件、没文档）轮询里天天出现，说了只是噪音。
    """
    global _last_empty
    report = report or {}
    reason = report.get("reason") or ""
    if reason not in ("modal", "multi"):
        _last_empty = ""
        return
    key = f"{reason}|{report.get('dialog') or ''}|{report.get('instances') or 0}"
    if key == _last_empty:
        return
    _last_empty = key
    log(f"轮询没读到文档：{key}")
    toast(_why_empty(report))


# ── 目录监听：文件落地就提示（不打开任何软件） ────────────────────────

def _watch_loop() -> None:
    seen: dict[str, float] = {}
    while True:
        time.sleep(WATCH_INTERVAL)
        try:
            cfg = config.load()
            if not cfg.get("watchEnabled") or not cfg.get("watchDirs"):
                seen.clear()
                continue
            if _scanning.locked():
                continue
            for directory in cfg.get("watchDirs") or ():
                try:
                    entries = list(os.scandir(directory))
                except OSError:
                    continue
                for entry in entries:
                    try:
                        if not entry.is_file():
                            continue
                        mtime = entry.stat().st_mtime
                    except OSError:
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext not in sources.files.RASTER_EXTS:
                        continue
                    key = entry.path.lower()
                    if seen.get(key) == mtime:
                        continue
                    seen[key] = mtime
                    if not _scanning.acquire(blocking=False):
                        continue
                    try:
                        result = sniff.preflight([entry.path], cfg)
                    finally:
                        _scanning.release()
                    if not result.needs:
                        continue
                    _publish(result)
                    _apply_green(result)
                    attention = result.attention_count()
                    if attention:
                        toast(t("toast.found", doc=entry.name, n=attention))
                        log(f"监听命中：{entry.name} needs={len(result.needs)}")
        except Exception as exc:
            log(f"监听异常：{type(exc).__name__}: {exc}")


# ── 退出 ──────────────────────────────────────────────────────────────

def _on_exit() -> None:
    global _reverted
    if _reverted:
        return
    _reverted = True
    try:
        if not config.load().get("sessionRevert", True):
            return
        if not api.configured():
            return
        count = execute.revert_session()
        if count:
            log(f"退出时还原会话字体 n={count}")
    except Exception as exc:
        log(f"退出还原失败：{type(exc).__name__}: {exc}")


# ── 主循环 ────────────────────────────────────────────────────────────

def main() -> int:
    log(f"{PLUGIN_ID} 启动（pid={os.getpid()}，python={sys.version.split()[0]}）")
    while True:
        try:
            line = sys.stdin.readline()
        except Exception:
            break
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            log(f"收到非 JSON 行：{line[:120]}")
            continue
        if not isinstance(msg, dict):
            continue
        kind = str(msg.get("type") or "")
        if kind == "init":
            handle_init(msg)
        elif kind == "invoke":
            handle_invoke(str(msg.get("hook") or ""), msg.get("payload") or {})
        else:
            log(f"忽略未知消息类型：{kind}")
    _on_exit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
