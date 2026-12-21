"""调度层：把「采集 → 匹配 → 判定」串起来，并负责去重与合并。

这一层不碰界面、不碰 HTTP 细节，方便单测（``tests/selftest.py`` 直接喂
构造好的 ``CollectedDoc`` 进来）。
"""

from __future__ import annotations

import hashlib
import threading
import time

import config
import state
from fonts import grade as grade_mod
from fonts.library import Library
from model import (
    GREEN, RED, YELLOW, CollectedDoc, DocSide, Need, SniffResult,
)
from proto import log
from sources import collect_active, collect_paths

_ORDER = {RED: 0, YELLOW: 1, GREEN: 2}
LIBRARY_TTL = 120.0

_library_cache: dict = {"at": 0.0, "lib": None}
_library_refreshing = False
_library_lock = threading.Lock()


def _load_library_blocking() -> Library:
    """真正去拉全量字体库；主程序刚启动返回空时最多等 15 秒。"""
    library = Library.load()
    if not library.size:
        # 主程序刚启动时字体库可能还没加载完，/fonts 会暂时返回空。
        # 空库绝不能拿来判结果（会把文档里的字体全判成「库里没有」并弹一窗红），
        # 也不缓存：这里最多等 15 秒重试，仍为空就报错让上层跳过本次扫描、稍后再试。
        for _ in range(15):
            time.sleep(1.0)
            library = Library.load()
            if library.size:
                break
        if not library.size:
            raise RuntimeError("字体库还没就绪（主程序 /fonts 返回为空），稍后重试")
    return library


def _refresh_library_async() -> None:
    """后台拉字体库：别让「刚打开文档」的那一刻卡在拉库上（实测冷拉要 ~2 秒）。"""
    global _library_refreshing
    if _library_refreshing:
        return
    _library_refreshing = True

    def run() -> None:
        global _library_refreshing
        try:
            with _library_lock:
                library = _load_library_blocking()
                _library_cache["lib"] = library
                _library_cache["at"] = time.time()
                log(f"字体库已后台刷新 faces={library.size} families={library.family_count()}")
        except Exception as exc:
            log(f"字体库后台刷新失败：{exc}")
        finally:
            _library_refreshing = False

    threading.Thread(target=run, daemon=True).start()


def warm_library_async() -> None:
    """插件启动后预热字体库：第一份文档弹缺字体框时直接命中缓存。"""
    cached = _library_cache.get("lib")
    now = time.time()
    if cached is not None and now - _library_cache.get("at", 0.0) < LIBRARY_TTL:
        return
    _refresh_library_async()


def get_library(force: bool = False) -> Library:
    """字体字典缓存 2 分钟：轮询时不必每次都拉一遍上万面的 /fonts。

    过期后不阻塞调用方：先把旧库还回去，同时后台刷新（几秒内换新）。
    ``force=True`` 仍同步拉取（用户刚启用/停用字体后要立刻看到新状态）。
    """
    now = time.time()
    cached = _library_cache.get("lib")
    if not force and cached is not None:
        if now - _library_cache.get("at", 0.0) < LIBRARY_TTL:
            return cached
        _refresh_library_async()
        return cached
    # 没缓存（或 force）：同步加载；后台正在刷的话等它刷完直接用，别重复拉两遍
    with _library_lock:
        if not force:
            cached = _library_cache.get("lib")
            if cached is not None:
                return cached
        library = _load_library_blocking()
        _library_cache["lib"] = library
        _library_cache["at"] = time.time()
        log(f"字体库已加载 faces={library.size} families={library.family_count()}")
        return library


def invalidate_library() -> None:
    _library_cache["lib"] = None
    _library_cache["at"] = 0.0


def fonts_hash(fonts) -> str:
    keys = sorted({f"{f.family_key}|{f.weight}|{f.italic}|{f.width}" for f in fonts})
    return hashlib.sha1(";".join(keys).encode("utf-8")).hexdigest()[:12]


def _dedupe(fonts) -> list:
    """同一份文档里同名同字重的字体只留一条，次数相加。"""
    merged: dict[tuple, DocSide] = {}
    for font in fonts:
        key = (font.family_key, font.weight, font.italic, font.width, font.confidence)
        if key in merged:
            prev = merged[key]
            usage: dict[str, int] = {}
            for label, count in prev.usage:
                usage[label] = usage.get(label, 0) + count
            for label, count in font.usage:
                usage[label] = usage.get(label, 0) + count
            merged[key] = prev.with_usage(tuple(sorted(usage.items())))
        else:
            merged[key] = font
    return list(merged.values())


def build_needs(docs, library: Library, cfg: dict | None = None) -> list:
    """把「文档里的字体」变成「待确认条目」。"""
    cfg = cfg or config.load()
    threshold = int(cfg.get("weightDelta") or 50)
    ask_green = bool(cfg.get("askGreen"))
    red_preselect = bool(cfg.get("redPreselect"))
    policy = cfg.get("policy") or "ask"

    needs: list[Need] = []
    for doc in docs:
        if state.is_ignored("doc", doc.info.id):
            continue
        for index, font in enumerate(_dedupe(doc.fonts)):
            if font.family_key and state.is_ignored("family", font.family_key):
                continue
            lib_side, unique, reason = library.match(font)
            grade_value, diff_code, delta = grade_mod.grade(
                font, lib_side, threshold=threshold, unique=unique)
            if lib_side is None and reason is None:
                reason = "no-candidate"
            need = Need(
                id=f"need:{doc.info.id}:{index}",
                doc=font,
                lib=lib_side,
                none_reason=None if lib_side is not None else reason,
                grade=grade_value,
                delta_weight=delta,
                diff_code=diff_code,
                risk=grade_mod.risk_of(diff_code, delta),
                selected=grade_mod.default_selected(grade_value, ask_green, red_preselect),
                doc_id=doc.info.id,
            )
            needs.append(need)

    needs.sort(key=lambda n: (_ORDER.get(n.grade, 3), n.doc.family_key))
    log(
        "needs docs=%d total=%d green=%d yellow=%d red=%d policy=%s"
        % (len(docs), len(needs),
           sum(1 for n in needs if n.grade == GREEN),
           sum(1 for n in needs if n.grade == YELLOW),
           sum(1 for n in needs if n.grade == RED),
           policy)
    )
    return needs


def _result(docs, needs, source: str, cfg: dict) -> SniffResult:
    return SniffResult(docs=list(docs), needs=list(needs),
                       policy=cfg.get("policy") or "ask", source=source)


def result_from_docs(docs, cfg: dict | None = None, source: str = "scan") -> SniffResult:
    """把现成的 ``CollectedDoc`` 列表变成结果（匹配字体库、分级、排序）。

    给「不经过采集器」的入口用：CorelDRAW 主窗口标题里的 .cdr 离线解析、
    「替代缺失字体」对话框里读到的缺失字体清单。
    """
    cfg = cfg or config.load()
    library = get_library()
    return _result(list(docs), build_needs(docs, library, cfg), source, cfg)


def scan_open(cfg: dict | None = None, report: dict | None = None) -> SniffResult:
    """嗅探当前在设计软件里打开的文档。

    ``report`` 回传「为什么没读到」以及是否按进程推测过软件，供界面把提示说准。
    """
    cfg = cfg or config.load()
    library = get_library()
    docs, app = collect_active(report)
    if not docs:
        return _result([], [], "scan", cfg)
    for doc in docs:
        log('sniff source=%s doc="%s" conf=%s needs=%d'
            % (doc.info.source or app, doc.info.title, doc.info.confidence, len(doc.fonts)))
    return _result(docs, build_needs(docs, library, cfg), "scan", cfg)


def preflight(paths, cfg: dict | None = None, report: dict | None = None) -> SniffResult:
    """离线预检：文件/目录，不打开任何软件。

    ``report`` 回传「被跳过的原因」（例如字体全部内嵌），用来把界面提示说准。
    """
    cfg = cfg or config.load()
    library = get_library()
    docs = collect_paths(paths, library, report)
    for doc in docs:
        log('sniff source=%s doc="%s" conf=%s needs=%d'
            % (doc.info.source, doc.info.title, doc.info.confidence, len(doc.fonts)))
    return _result(docs, build_needs(docs, library, cfg), "preflight", cfg)


def apply_green_silently(result: SniffResult, cfg: dict | None = None) -> int:
    """把「可以免确认」的那批直接启用。

    只有 ``gate(...) == "apply-silently"`` 才动手：默认策略下是绿色（且用户没要求
    「绿色也问我」）；策略为 ``auto`` 时同样只有绿色。黄红永远走人工确认。
    """
    import execute

    cfg = cfg or config.load()
    policy = cfg.get("policy") or "ask"
    if policy == "off":
        return 0
    ask_green = bool(cfg.get("askGreen"))
    targets = [n for n in result.needs
               if n.lib is not None
               and grade_mod.gate(n.grade, policy, ask_green) == "apply-silently"]
    if not targets:
        return 0
    for need in targets:
        need.selected = True
    info = execute.activate(targets, scope="session",
                           doc_title=result.docs[0].info.title if result.docs else "")
    return len(info.get("paths") or ())


def merge(results) -> SniffResult:
    """多份结果合并（同一字体只留一条，文档各自保留）。"""
    docs: list[CollectedDoc] = []
    needs: list[Need] = []
    seen: set[str] = set()
    for result in results:
        for doc in result.docs:
            if doc.info.id in seen:
                continue
            seen.add(doc.info.id)
            docs.append(doc)
        needs.extend(result.needs)
    return SniffResult(docs=docs, needs=needs,
                       policy=results[0].policy if results else "ask",
                       source=results[0].source if results else "")


def refresh_grades(result: SniffResult, cfg: dict | None = None) -> SniffResult:
    """阈值或别名改了以后重算三色（不重新采集）。"""
    cfg = cfg or config.load()
    threshold = int(cfg.get("weightDelta") or 50)
    for need in result.needs:
        if need.lib is None:
            continue
        value, code, delta = grade_mod.grade(need.doc, need.lib, threshold=threshold)
        need.grade = value
        need.diff_code = code
        need.delta_weight = delta
        need.risk = grade_mod.risk_of(code, delta)
    return result
