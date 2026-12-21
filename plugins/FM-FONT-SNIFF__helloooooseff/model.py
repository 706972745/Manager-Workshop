"""数据结构。跨模块只传这里的类型，不传裸 dict。

设计要点（对应 PRD P0-9b「两端必须都在」）：
- ``DocSide`` 是「被替换」那一端，``raw`` 保留文档原文，**不许归一化后展示**；
- ``Need.lib`` 允许为 ``None``，但此时 ``none_reason`` 必有值 —— 把「没找到」
  变成显式状态，前端只可能渲染出四种原因之一，渲染不出空白格。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional

# ── 三色 ──────────────────────────────────────────────────────────────
GREEN = "green"
YELLOW = "yellow"
RED = "red"
GRADES = (GREEN, YELLOW, RED)

# ── 无候选的四种原因（i18n 键 none.* 与之一一对应） ────────────────────
NO_FAMILY = "no-family"
NO_CANDIDATE = "no-candidate"
AMBIGUOUS = "ambiguous"
UNPARSED = "unparsed"
NONE_REASONS = (NO_FAMILY, NO_CANDIDATE, AMBIGUOUS, UNPARSED)

# ── 采集置信度 ────────────────────────────────────────────────────────
EXACT = "exact"
HEURISTIC = "heuristic"


@dataclass(frozen=True)
class Metrics:
    """一个字体文件里某个子字面的度量。``.ttc`` 会返回多条。"""

    index: int
    weight: int      # OS/2.usWeightClass
    italic: bool
    width: int       # OS/2.usWidthClass，1..9，默认 5


@dataclass(frozen=True)
class NameParts:
    """字体名拆解结果（纯函数产物，无 IO）。"""

    family: str
    family_key: str
    style_key: str      # "semibold" / "bolditalic" / ""（没识别出样式词）
    weight: int         # 识别不出时按 Regular=400
    italic: bool
    width: int          # 识别不出时按 5
    weight_inferred: bool
    width_inferred: bool
    italic_inferred: bool


@dataclass(frozen=True)
class DocSide:
    """「被替换」：文档里那只字体。"""

    raw: str
    family_key: str
    style_key: str = ""
    weight: Optional[int] = None
    italic: Optional[bool] = None
    width: Optional[int] = None
    usage: tuple = ()          # ((标签, 次数), ...)
    source: str = ""           # "adobe" / "corel" / "file:pdf"
    confidence: str = EXACT

    def with_usage(self, usage: tuple) -> "DocSide":
        return replace(self, usage=usage)


@dataclass(frozen=True)
class LibSide:
    """「替换为」：库内准备顶上去的字体。"""

    face_id: str
    family: str                # 展示用的原始族名，不归一化
    style: str
    weight: int
    italic: bool
    width: int
    postscript_name: str = ""
    path: str = ""             # 启用时要提交给主程序的就是它
    where: str = "library"     # library / system
    metrics_source: str = "file"   # file（自读 OS/2）/ style（样式词映射）
    active: Optional[bool] = None  # 主程序若给出启用状态就用它，避免重复启用


@dataclass
class Need:
    """一个待处理条目 = 一对（被替换 → 替换为）。"""

    id: str
    doc: DocSide
    lib: Optional[LibSide]
    none_reason: Optional[str]
    grade: str
    delta_weight: int          # 拿不到为 -1
    diff_code: str             # "same" / "weight:600>700" / "family" ...
    risk: str                  # low / medium / high / none
    selected: bool
    doc_id: str = ""           # 属于哪份文档（多文档合并时用来分组）

    def __post_init__(self) -> None:
        if self.lib is None and self.none_reason not in NONE_REASONS:
            # 把「忘了填原因」变成构造期错误，而不是界面上的一片空白
            raise ValueError("lib 为 None 时 none_reason 必须是 %r" % (NONE_REASONS,))
        if self.grade not in GRADES:
            raise ValueError("grade 非法：%r" % (self.grade,))

    @property
    def confirm_required(self) -> bool:
        """非绿色一律要用户点头。"""
        return self.grade != GREEN

    def with_selected(self, flag: bool) -> "Need":
        return replace(self, selected=bool(flag))

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "docId": self.doc_id,
            "doc": {
                "raw": self.doc.raw,
                "familyKey": self.doc.family_key,
                "styleKey": self.doc.style_key,
                "weight": self.doc.weight,
                "italic": self.doc.italic,
                "width": self.doc.width,
                "usage": [list(u) for u in self.doc.usage],
                "source": self.doc.source,
                "confidence": self.doc.confidence,
            },
            "lib": None if self.lib is None else {
                "faceId": self.lib.face_id,
                "family": self.lib.family,
                "style": self.lib.style,
                "weight": self.lib.weight,
                "italic": self.lib.italic,
                "width": self.lib.width,
                "postscriptName": self.lib.postscript_name,
                "path": self.lib.path,
                "where": self.lib.where,
                "metricsSource": self.lib.metrics_source,
                "active": self.lib.active,
            },
            "noneReason": self.none_reason,
            "grade": self.grade,
            "deltaWeight": self.delta_weight,
            "diffCode": self.diff_code,
            "risk": self.risk,
            "selected": self.selected,
        }

    @staticmethod
    def from_dict(d: dict) -> "Need":
        doc = DocSide(
            raw=d["doc"]["raw"],
            family_key=d["doc"]["familyKey"],
            style_key=d["doc"].get("styleKey") or "",
            weight=d["doc"].get("weight"),
            italic=d["doc"].get("italic"),
            width=d["doc"].get("width"),
            usage=tuple((u[0], int(u[1])) for u in d["doc"].get("usage") or ()),
            source=d["doc"].get("source") or "",
            confidence=d["doc"].get("confidence") or EXACT,
        )
        lib_d = d.get("lib")
        lib = None if not lib_d else LibSide(
            face_id=lib_d["faceId"],
            family=lib_d["family"],
            style=lib_d.get("style") or "",
            weight=int(lib_d.get("weight") or 400),
            italic=bool(lib_d.get("italic")),
            width=int(lib_d.get("width") or 5),
            postscript_name=lib_d.get("postscriptName") or "",
            path=lib_d.get("path") or "",
            where=lib_d.get("where") or "library",
            metrics_source=lib_d.get("metricsSource") or "file",
            active=lib_d.get("active"),
        )
        return Need(
            id=d["id"],
            doc=doc,
            lib=lib,
            none_reason=d.get("noneReason"),
            grade=d["grade"],
            delta_weight=int(d.get("deltaWeight", -1)),
            diff_code=d.get("diffCode") or "",
            risk=d.get("risk") or "none",
            selected=bool(d.get("selected")),
            doc_id=d.get("docId") or "",
        )


@dataclass(frozen=True)
class DocInfo:
    """一份文档的身份信息。``id`` 用作去重键，别用 path（不同来源可能给不同写法）。"""

    id: str
    path: str
    title: str
    app: str = ""            # coreldraw / illustrator / photoshop / ""
    app_version: str = ""
    source: str = ""         # adobe / corel / file:cdr ...
    confidence: str = EXACT
    captured_at: int = 0
    truncated: bool = False
    fonts_hash: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id, "path": self.path, "title": self.title,
            "app": self.app, "appVersion": self.app_version, "source": self.source,
            "confidence": self.confidence, "capturedAt": self.captured_at,
            "truncated": self.truncated, "fontsHash": self.fonts_hash,
        }

    @staticmethod
    def from_dict(d: dict) -> "DocInfo":
        return DocInfo(
            id=d.get("id") or "",
            path=d.get("path") or "",
            title=d.get("title") or "",
            app=d.get("app") or "",
            app_version=d.get("appVersion") or "",
            source=d.get("source") or "",
            confidence=d.get("confidence") or EXACT,
            captured_at=int(d.get("capturedAt") or 0),
            truncated=bool(d.get("truncated")),
            fonts_hash=d.get("fontsHash") or "",
        )


@dataclass(frozen=True)
class CollectedDoc:
    """采集器的统一产物（一个采集器可能给出多份文档，如目录预检）。"""

    info: DocInfo
    fonts: tuple    # tuple[DocSide, ...]


@dataclass
class SniffResult:
    """一次嗅探的完整结果。"""

    docs: list          # list[CollectedDoc]
    needs: list         # list[Need]
    policy: str = "ask"
    source: str = ""    # scan / preflight

    def counts(self) -> dict:
        out = {GREEN: 0, YELLOW: 0, RED: 0}
        for n in self.needs:
            out[n.grade] = out.get(n.grade, 0) + 1
        out["total"] = len(self.needs)
        out["needConfirm"] = sum(1 for n in self.needs if n.confirm_required)
        out["autoEnabled"] = sum(1 for n in self.needs if n.grade == GREEN and not n.confirm_required)
        out["missing"] = sum(1 for n in self.needs if n.lib is None)
        return out

    def attention_count(self) -> int:
        """"值得弹窗"的字体数：没启用，或库里根本没有这个字体。

        判断只看「启用状态」，不看三色分级——用户明确要求：文档用到的字体
        全都已经启用（或系统已装、无需启用）时就别弹窗打扰；只要有任何一个
        还没启用 / 没找到，才把面板推出来。返回个数，0 表示可以安静放过。

        - ``lib is None``：库里没有 → 计入
        - 系统字体（where=system）：本来就在系统里、不需要启用 → 跳过
        - ``active is True``：已启用 → 跳过
        - 其余（active=False 或未取到状态）：没启用 → 计入
        """
        count = 0
        for n in self.needs:
            lib = n.lib
            if lib is None:
                count += 1
                continue
            if lib.where == "system" or lib.active is True:
                continue
            count += 1
        return count

    def to_dict(self) -> dict:
        return {
            "policy": self.policy,
            "source": self.source,
            "summary": self.counts(),
            "docs": [
                dict(d.info.to_dict(), needs=[n.to_dict() for n in self.needs_of(d.info.id)])
                for d in self.docs
            ],
        }

    def needs_of(self, doc_id: str) -> list:
        return [n for n in self.needs if n.doc_id == doc_id]

    def to_state(self) -> dict:
        """落盘用（体积小，足够恢复界面）。"""
        return {
            "policy": self.policy,
            "source": self.source,
            "docs": [d.info.to_dict() for d in self.docs],
            "needs": [n.to_dict() for n in self.needs],
        }

    @staticmethod
    def from_state(d: dict) -> "SniffResult":
        return SniffResult(
            docs=[CollectedDoc(DocInfo.from_dict(x), ()) for x in d.get("docs") or ()],
            needs=[Need.from_dict(x) for x in d.get("needs") or ()],
            policy=d.get("policy") or "ask",
            source=d.get("source") or "",
        )
