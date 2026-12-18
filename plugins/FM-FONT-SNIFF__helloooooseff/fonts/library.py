"""字体字典：拉 ``GET /fonts``、按族分桶、按需补全度量、给出匹配候选。

两个关键取舍：
1. **按需补全**：只对文档里出现的字族读字体文件，而不是把整个库（上万面）读一遍。
   首次嗅探通常只涉及 5~20 个族，耗时从「几秒」降到「几十毫秒」。
2. **度量缓存**：按 ``(path, mtime, size)`` 缓存到 ``state.json``，字体库不变时二次嗅探直接命中。
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Iterable, Optional

import api
import state
from fonts.normalize import (
    aliases_for, postscript_family_name, split, squash, style_italic_of,
    style_weight_of,
)
from model import (
    AMBIGUOUS, NO_CANDIDATE, NO_FAMILY, Metrics, LibSide,
)
from fontmetrics import pick_metrics, read_metrics

PAGE_SIZE = 2000
MAX_PAGES = 20
READ_THREADS = 8


@dataclass
class Face:
    face_id: str
    family: str
    style: str
    postscript: str
    path: str
    active: Optional[bool] = None
    family_key: str = ""
    weight: Optional[int] = None
    italic: Optional[bool] = None
    width: int = 5
    metrics_source: str = "none"     # file / style / none
    named_width: int = 5             # 从**族名**推断的宽度（Condensed=3 / 默认 5）
    named_width_inferred: bool = True
    _resolved: bool = field(default=False, repr=False)

    @property
    def where(self) -> str:
        return "library"

    def to_lib_side(self) -> Optional[LibSide]:
        if self.weight is None or self.italic is None:
            return None
        return LibSide(
            face_id=self.face_id,
            family=self.family,
            style=self.style,
            weight=int(self.weight),
            italic=bool(self.italic),
            # 宽度用**名字**推断值，不用文件里的 usWidthClass：
            # 文档侧只有名字可比，拿文件度量去比名字会系统性误判——
            # 实测 HarmonyOS Sans Condensed / Altinn-DIN Exp 的文件里
            # usWidthClass 仍是 5，同一个字体也会被判成「宽度不同」。
            width=int(self.named_width),
            postscript_name=self.postscript,
            path=self.path,
            where=self.where,
            metrics_source=self.metrics_source,
            active=self.active,
        )


class Library:
    """一次嗅探期内的字体字典。线程安全（内部粗粒度锁）。"""

    def __init__(self, faces: Iterable[Face], aliases: dict | None = None) -> None:
        self.faces: list[Face] = list(faces)
        self.by_key: dict[str, list[Face]] = {}
        self.alias: dict[str, str] = {}
        for face in self.faces:
            parts = split(face.family)
            if not face.family_key:
                face.family_key = parts.family_key
            # 宽度以**名字**为准：库内很多字体（如 HarmonyOS Sans Condensed）
            # 的 OS/2 usWidthClass 仍写 5，只看文件会把 Condensed 当成常规宽度。
            face.named_width = parts.width
            face.named_width_inferred = parts.width_inferred
            # 一个字体可能被文档用几种写法指认（PostScript 名 / 中文名 / 别名）。
            # 这些**确定等价**的写法都指向同一个 face，缺一就会误判「库里没有」。
            for key in self._face_keys(face):
                bucket = self.by_key.setdefault(key, [])
                if face not in bucket:
                    bucket.append(face)
        for canonical, alias_list in (aliases or {}).items():
            canonical_key = split(canonical).family_key
            for alias in alias_list or ():
                alias_key = split(alias).family_key
                if alias_key and alias_key != canonical_key:
                    self.alias[alias_key] = canonical_key
        self._lock = threading.RLock()
        self._load_error = ""
        self._metrics_dirty = False

    @staticmethod
    def _face_keys(face: "Face") -> set[str]:
        """库内一个 face 能被文档指认的全部族名键（严格等价，不做模糊）。"""
        keys: set[str] = set()
        names = [face.family]
        if face.postscript:
            names.append(face.postscript)
            ps_name = postscript_family_name(face.postscript)
            if ps_name:
                names.append(ps_name)
        for name in names:
            key = split(name).family_key
            if key:
                keys.add(key)
            for alias in aliases_for(name):
                alias_key = split(alias).family_key
                if alias_key:
                    keys.add(alias_key)
        return keys

    # ── 构建 ──────────────────────────────────────────────────────────
    @classmethod
    def from_payload(cls, payloads: list, aliases: dict | None = None) -> "Library":
        faces: list[Face] = []
        for payload in payloads:
            for raw in (payload.get("faces") or ()):
                if not isinstance(raw, dict):
                    continue
                family = str(raw.get("family") or "").strip()
                if not family:
                    continue
                active = raw.get("active", raw.get("enabled"))
                faces.append(Face(
                    face_id=str(raw.get("id") or raw.get("postscriptName") or family),
                    family=family,
                    style=str(raw.get("style") or ""),
                    postscript=str(raw.get("postscriptName") or ""),
                    path=str(raw.get("path") or ""),
                    active=None if active is None else bool(active),
                ))
        return cls(faces, aliases)

    @classmethod
    def load(cls) -> "Library":
        """分页拉全量。失败抛 ``api.ApiError``（上层负责 toast）。

        分页判据同时看 ``total``：主程序可能把 ``limit`` 截到更小（服务端上限），
        只看「返回条数 < 请求条数」会误以为拉完了，导致库少了半截。

        知道总数时剩余页**并发**拉：主程序 /fonts 一页 2000 面要 1–5 秒，
        串行 3 页就是十秒开外——冷启动/后台刷新都等不起。
        """
        first = api.fonts(limit=PAGE_SIZE, offset=0)
        payloads = [first]
        got = len(first.get("faces") or ())
        if got:
            total = first.get("total")
            if isinstance(total, int):
                offsets = list(range(got, total, PAGE_SIZE))
                if len(offsets) > 1:
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(max_workers=min(4, len(offsets))) as pool:
                        payloads.extend(pool.map(
                            lambda off: api.fonts(limit=PAGE_SIZE, offset=off), offsets))
                elif offsets:
                    payloads.append(api.fonts(limit=PAGE_SIZE, offset=offsets[0]))
            elif got >= PAGE_SIZE:
                # 不知道总数：顺着再取，直到取不满一页（保持原行为，最多 MAX_PAGES 页）
                offset = got
                for _ in range(MAX_PAGES - 1):
                    page = api.fonts(limit=PAGE_SIZE, offset=offset)
                    payloads.append(page)
                    got = len(page.get("faces") or ())
                    if got == 0 or got < PAGE_SIZE:
                        break
                    offset += got
        return cls.from_payload(payloads, state.aliases())

    # ── 查询 ──────────────────────────────────────────────────────────
    @property
    def size(self) -> int:
        return len(self.faces)

    def family_count(self) -> int:
        return len(self.by_key)

    def canonical_key(self, key: str) -> str:
        return self.alias.get(key, key)

    @staticmethod
    def _doc_keys(doc) -> list[str]:
        """文档侧一只字体能被用来查库的全部族名键（严格等价写法）。"""
        keys: list[str] = []
        names = [getattr(doc, "raw", ""), getattr(doc, "family_key", "")]
        ps_name = postscript_family_name(names[0])
        if ps_name:
            names.append(ps_name)
        for name in list(names):
            for alias in aliases_for(name):
                names.append(alias)
        for name in names:
            key = split(name).family_key or squash(name)
            if key and key not in keys:
                keys.append(key)
        return keys

    def find_by_family(self, family_key: str) -> list[Face]:
        return list(self.by_key.get(self.canonical_key(family_key), ()))

    def families(self) -> list[str]:
        return sorted(self.by_key.keys())

    # ── 度量补全 ──────────────────────────────────────────────────────
    def _cached_metrics(self, path: str) -> Optional[list[Metrics]]:
        entry = state.metrics_get(path)
        if not entry:
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        if entry.get("mtime") != int(st.st_mtime) or entry.get("size") != int(st.st_size):
            return None
        out = []
        for item in entry.get("faces") or ():
            try:
                out.append(Metrics(index=int(item["index"]), weight=int(item["weight"]),
                                   italic=bool(item["italic"]), width=int(item["width"])))
            except Exception:
                return None
        return out or None

    def _store_metrics(self, path: str, metrics: list[Metrics]) -> None:
        try:
            st = os.stat(path)
        except OSError:
            return
        state.metrics_put(path, {
            "mtime": int(st.st_mtime),
            "size": int(st.st_size),
            "faces": [{"index": m.index, "weight": m.weight, "italic": m.italic, "width": m.width}
                      for m in metrics],
        })
        self._metrics_dirty = True

    def _resolve_face(self, face: Face) -> None:
        if face._resolved:
            return
        with self._lock:
            if face._resolved:
                return
            face._resolved = True

        # 路线 A：读字体文件
        if face.path and os.path.isfile(face.path):
            metrics = self._cached_metrics(face.path)
            if metrics is None:
                metrics = read_metrics(face.path)
                if metrics:
                    self._store_metrics(face.path, metrics)
            chosen = pick_metrics(metrics, face.style)
            if chosen is not None:
                face.weight = chosen.weight
                face.italic = chosen.italic
                face.width = chosen.width
                face.metrics_source = "file"
                return

        # 路线 B：样式词映射（映射不出就留 None，上层据此拒绝判绿）
        weight = style_weight_of(face.style)
        italic = style_italic_of(face.style)
        if weight is not None:
            face.weight = weight
            face.metrics_source = "style"
        if italic is not None:
            face.italic = italic
        face.width = 5

    def enrich(self, family_key: str) -> None:
        bucket = self.by_key.get(self.canonical_key(family_key))
        if bucket:
            self._enrich_faces(bucket)

    def _enrich_faces(self, faces) -> None:
        pending = [f for f in faces if not f._resolved]
        if not pending:
            return
        if len(pending) == 1:
            self._resolve_face(pending[0])
        else:
            with ThreadPoolExecutor(max_workers=min(READ_THREADS, len(pending))) as pool:
                list(pool.map(self._resolve_face, pending))
        if self._metrics_dirty:
            state.metrics_flush()
            self._metrics_dirty = False

    # ── 匹配 ──────────────────────────────────────────────────────────
    def match(self, doc) -> tuple[Optional[LibSide], bool, Optional[str]]:
        """返回 ``(候选, 是否唯一, 无候选原因)``。

        匹配只看族名全等（归一化后），**不做跨族模糊**；同族内按
        字重 / 斜体 / 宽度挑最近的一条。多条并列 → 歧义，不许猜。

        宽度还要再分一层：``split()`` 会把 ``Condensed`` 从族名里剥成宽度词，
        于是「HarmonyOS Sans」和「HarmonyOS Sans Condensed」共用一个 family_key。
        不分层的话，文档里的 Condensed 会被同族*别的宽度*的 Regular 顶掉——
        实测就是这样把「库里明明有 Condensed」判成了「换成 Regular」。
        """
        # 文档里的名字可能是 PostScript 名（ArialMT）或别名（微软雅黑），
        # 库里同名 face 已按所有等价写法入索引；这里把所有候选写法都查一遍。
        # 只要有一个写法命中就算同族——它们都是**确定等价**的，不是模糊猜测。
        candidates: dict[int, Face] = {}
        for key in self._doc_keys(doc):
            for face in self.by_key.get(self.canonical_key(key), ()):
                candidates[id(face)] = face
        if not candidates:
            return None, True, NO_FAMILY
        bucket = list(candidates.values())

        doc_weight = doc.weight
        doc_italic = doc.italic
        doc_width = doc.width if doc.width is not None else 5

        # 名字宽度相同的优先；一个都没有才退回整个族（宁可给候选也不给「库里没有」）
        same_width = [f for f in bucket if int(f.named_width) == int(doc_width)]
        pool = same_width or bucket

        self._enrich_faces(pool)
        usable = [f for f in pool if f.to_lib_side() is not None]
        if not usable:
            return None, True, NO_CANDIDATE

        def distance(face: Face) -> tuple:
            weight_gap = abs(int(face.weight) - int(doc_weight)) if doc_weight is not None else 0
            style_gap = 0
            if doc_italic is not None and bool(face.italic) != bool(doc_italic):
                style_gap += 1
            if int(face.named_width) != int(doc_width):
                style_gap += 1
            return (style_gap, weight_gap)

        scored = sorted(usable, key=distance)
        best = scored[0]
        best_key = distance(best)
        tied = [f for f in scored if distance(f) == best_key]

        unique = len(tied) == 1
        return best.to_lib_side(), unique, None if unique else AMBIGUOUS
