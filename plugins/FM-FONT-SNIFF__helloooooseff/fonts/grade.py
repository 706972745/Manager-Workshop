"""三色判定：绿 = 完全一致可免确认；黄 = 只差一点字重必确认；红 = 其余一切必确认。

六项判绿检查，**任何一项拿不到数据都拒绝判绿**（fail-closed）。
成本不对称决定了这个方向：把「其实一样」判成黄，用户多点一次；把「其实不一样」
判成绿，用户排版静默出错且永远发现不了。
"""

from __future__ import annotations

from model import EXACT, GREEN, RED, YELLOW, DocSide, LibSide

# 差异码：UI 层用 i18n 渲染，日志里直接可读
DIFF_SAME = "same"
DIFF_FAMILY = "family"
DIFF_WIDTH = "width"
DIFF_ITALIC = "italic"
DIFF_ITALIC_UNKNOWN = "italicUnknown"
DIFF_WEIGHT_UNKNOWN = "weightUnknown"
DIFF_UNTRUSTED = "untrusted"
DIFF_AMBIGUOUS = "ambiguous"
DIFF_NONE = "none"          # 库里根本没有 → 右侧写「未找到可用替换 · 原因」
DIFF_WEIGHT_FMT = "weight:{a}>{b}"

# 风险档（只影响抽屉里那一列，不影响颜色）
RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_NONE = "none"

DEFAULT_WIDTH = 5


def _risk_of(diff_code: str, delta: int) -> str:
    if diff_code == DIFF_SAME:
        return RISK_NONE
    if diff_code == DIFF_NONE:
        # 没有替换动作 → 也就没有「替换风险」，别让用户以为点一下会换掉什么
        return RISK_NONE
    if diff_code.startswith("weight:"):
        if delta <= 0:
            return RISK_LOW
        if delta <= 200:
            return RISK_LOW if delta <= 100 else RISK_MEDIUM
        return RISK_HIGH
    if diff_code in (DIFF_ITALIC, DIFF_WIDTH):
        return RISK_MEDIUM      # 这两项会直接改断行
    if diff_code == DIFF_FAMILY:
        return RISK_MEDIUM
    return RISK_HIGH


def grade(doc: DocSide, lib: LibSide | None, threshold: int = 50,
          unique: bool = True, family_equal: bool | None = None) -> tuple[str, str, int]:
    """返回 ``(grade, diff_code, delta_weight)``。

    ``threshold`` 是黄色容差（默认 50）。因为 ``usWeightClass`` 取 100 的整数倍，
    默认 50 时黄色几乎不出现——这是用户明确选择的「宁可多点，不可错排」。
    """
    if lib is None:
        return RED, DIFF_NONE, -1

    # 判据 6：名称可信度。启发式命中的名字连自己都不可信，直接红。
    if doc.confidence != EXACT:
        return RED, DIFF_UNTRUSTED, -1

    if family_equal is None:
        from fonts.normalize import families_equal
        family_equal = families_equal(doc.family_key, lib.family)
    if not family_equal:
        return RED, DIFF_FAMILY, -1

    # 判据 4：宽度。文档侧拿不到按 5 保守处理；库内不是 5 就拒绝判绿。
    doc_width = doc.width if doc.width is not None else DEFAULT_WIDTH
    if int(doc_width) != int(lib.width):
        return RED, DIFF_WIDTH, -1

    # 判据 3：斜体。拿不到就不敢说「相等」。
    if doc.italic is None:
        return RED, DIFF_ITALIC_UNKNOWN, -1
    if bool(doc.italic) != bool(lib.italic):
        return RED, DIFF_ITALIC, -1

    # 判据 2：字重必须是数值，不能是「看起来像」。
    if doc.weight is None or lib.weight is None:
        return RED, DIFF_WEIGHT_UNKNOWN, -1

    delta = abs(int(doc.weight) - int(lib.weight))
    if delta == 0:
        # 判据 5：候选唯一。
        if not unique:
            return RED, DIFF_AMBIGUOUS, 0
        return GREEN, DIFF_SAME, 0

    code = DIFF_WEIGHT_FMT.format(a=int(doc.weight), b=int(lib.weight))
    if delta <= int(threshold):
        return YELLOW, code, delta
    return RED, code, delta


def risk_of(diff_code: str, delta: int) -> str:
    return _risk_of(diff_code, delta)


def default_selected(grade_value: str, ask_green: bool, red_preselect: bool) -> bool:
    """默认勾选策略：绿、黄默认勾上（绿是否免确认由 gate 决定，不影响勾选）；
    红默认不勾——用户对「不一样」的那几项必须逐个点头。"""
    if grade_value in (GREEN, YELLOW):
        return True
    return bool(red_preselect)


def gate(grade_value: str, policy: str, ask_green: bool) -> str:
    """动作闸门（纯函数，必须有单测矩阵）。

    返回 ``apply-silently`` / ``ask`` / ``ask-confirm-twice`` / ``skip``。
    **``auto`` 只覆盖绿色**——黄红即便是 auto 也必须停下来问。
    """
    if policy == "off":
        return "skip"
    if grade_value == GREEN:
        return "ask" if ask_green else "apply-silently"
    if grade_value == YELLOW:
        return "ask"
    return "ask-confirm-twice"
