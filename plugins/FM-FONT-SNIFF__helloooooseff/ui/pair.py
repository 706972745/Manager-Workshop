"""``render_pair()``：**全插件唯一**拼「被替换 → 替换为」的地方。

主窗口、设置面板、toast、复制清单四处都调它。四处各写一遍的后果很具体：
迟早有一处只渲染右边，用户就只看到「换成什么」而不知道「换掉了什么」。
``tests/selftest.py`` 会检查除本文件外没有第二处拼这对字符串。
"""

from __future__ import annotations

from locales import t
from model import GREEN, RED, YELLOW


def weight_label(value) -> str:
    if value is None:
        return t("pair.weightUnknown")
    return str(int(value))


def style_suffix(italic) -> str:
    if italic is None:
        return ""
    return f" · {t('pair.italicTag')}" if italic else ""


def render_pair(need) -> tuple[str, str]:
    """返回 ``(左, 右)``，两端都非空。"""
    doc = need.doc
    left = f"{doc.raw}  ({weight_label(doc.weight)}){style_suffix(doc.italic)}"

    if need.lib is None:
        reason = t(f"none.{_camel(need.none_reason)}")
        right = f"{t('pair.none')} · {reason}"
        return left, right

    lib = need.lib
    name = " ".join(part for part in (lib.family, lib.style) if part)
    right = f"{name}  ({weight_label(lib.weight)}){style_suffix(lib.italic)}"
    return left, right


def render_pair_plain(need) -> tuple[str, str]:
    """复制清单用：只要名字和字重，不要界面装饰。"""
    doc = need.doc
    left = f"{doc.raw} ({weight_label(doc.weight)})"
    if need.lib is None:
        return left, t("copy.none")
    lib = need.lib
    name = " ".join(part for part in (lib.family, lib.style) if part)
    return left, f"{name} ({weight_label(lib.weight)})"


def _camel(reason: str | None) -> str:
    mapping = {
        "no-family": "noFamily",
        "no-candidate": "noCandidate",
        "ambiguous": "ambiguous",
        "unparsed": "unparsed",
    }
    return mapping.get(reason or "", "unparsed")


def render_diff(need) -> str:
    code = need.diff_code or ""
    if code == "same":
        return t("diff.same")
    if code.startswith("weight:"):
        _, _, pair = code.partition(":")
        a, _, b = pair.partition(">")
        return t("diff.weight", a=a, b=b)
    return t(f"diff.{code}")


def render_risk(need) -> str:
    risk = need.risk or "none"
    if risk == "none":
        return t("win.riskNone")
    return t(f"win.risk{risk.capitalize()}")


def check_glyph(need) -> str:
    return "☑" if need.selected else "☐"


def render_row(need) -> tuple:
    """主窗口一行。列顺序与表头一致：勾选 / 左 / 右 / 差异 / 风险。"""
    left, right = render_pair(need)
    return (check_glyph(need), left, right, render_diff(need), render_risk(need))


def tag_of(need) -> str:
    return {GREEN: "green", YELLOW: "yellow", RED: "red"}.get(need.grade, "red")


def usage_text(need) -> str:
    usage = need.doc.usage or ()
    if not usage:
        return t("pair.usageUnknown")
    parts = []
    for label, count in usage:
        parts.append(f"{label} ×{count}")
    return " · ".join(parts)


def copy_list(result) -> str:
    """发给客户/同事要能一眼对上：一行一条，两端都在。"""
    lines = []
    by_doc: dict[str, list] = {}
    for need in result.needs:
        by_doc.setdefault(need.doc_id, []).append(need)

    titles = {d.info.id: d.info.title for d in result.docs}
    if not by_doc:
        return ""
    for doc_id, needs in by_doc.items():
        title = titles.get(doc_id) or doc_id
        lines.append(t("copy.header", doc=title))
        for need in needs:
            left, right = render_pair_plain(need)
            tag = t(f"grade.{need.grade}")
            lines.append(t("copy.line", **{"from": left, "to": right}) + f"   [{tag}]")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
