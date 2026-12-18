"""字体名归一化：把文档里那只字体和库内的字体名拆成可比较的 (族名, 样式) 二元组。

规则只有「确定等价」的几刀，**绝不做模糊匹配**：
1. 剥 PDF 子集前缀 ``ABCDEF+``；
2. NFKC 归一（全角转半角、康熙部首等兼容字符）；
3. 按空白 / 连字符 / 下划线切成 token；
4. 从**右端**吃掉样式词（SemiBold、Bold Italic、Condensed…），剩下的才是族名；
5. 族名 squash：小写后去掉空白 / ``_`` / ``-``。

刻意没做的：
- 编辑距离、同义词猜测（``HelveticaNeueLT`` ≠ ``Helvetica Neue``，宁可判红让用户确认）；
- 把中文样式词（黑体 / 宋体 / 楷体）当字重——它们**是族名**，这是中文场景最容易踩的坑；
- 把数字当字重（汉仪的 ``65S``、``85S`` 是族名的一部分，整串参与比对）。

PostScript 字体名（2026-12-18 修复）
----------------------------------
PDF / AI / PSD 里的 ``/BaseFont`` 常常是 **PostScript 名**而不是展示用的族名：
``ArialMT``、``Arial-BoldMT``、``TimesNewRomanPSMT``。老代码把它们整串当族名，
得到 ``arialmt`` / ``arialboldmt`` / ``timesnewromanpsmt``，而字体库里的族名是
``Arial`` / ``Times New Roman``，于是**库里明明有、界面却说没有**。这里新增：
- :func:`postscript_family_name`：剥掉 PostScript 的 ``MT``/``PSMT``/``PS`` 铸造厂
  后缀与 ``-Style`` 尾部，还原出可读族名（``ArialMT`` → ``Arial``）；
- :func:`aliases_for`：Matplotlib / Office / Adobe 等常用的**同一字体不同写法**
  （``微软雅黑`` ↔ ``Microsoft YaHei``、``宋体`` ↔ ``SimSun``）；只列**确实同一款**
  的，绝不把「相近」当「相同」。
两处都只提供**候选键**，最终仍由 :class:`fonts.library.Library` 用严格的全等比较
去查库；查不到依旧判红，不会误判绿。

Hiragino 的 W 字重（2026-12-18）
--------------------------------
``Hiragino Sans GB W3`` 这种「族名 + 空格 + W数字」写法，末尾的 ``W3`` 是字重
（与字体文件 OS/2 一致：W3=300、W6=600），不是族名的一部分。只认**空格分隔**的
末尾 ``W[1-9]``；``DFKinBun-W3`` 这类连字符粘连的仍整串当族名，不受影响。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Optional

from model import NameParts

# 子集前缀：PDF / AI / PSD 里 6 个大写字母 + '+'
_SUBSET_RE = re.compile(r"^[A-Z]{6}\+")
# token 分隔符：空白、连字符、下划线、间隔号、斜杠
_TOKEN_SPLIT_RE = re.compile(r"[\s\-_·・/\\]+")
_SQUASH_RE = re.compile(r"[\s\-_·・]+")
# PostScript 铸造厂后缀（大小写不敏感）：Monotype 的 MT、Adobe 的 PS、两者都有 PSMT。
# 这些是 PostScript 命名习惯，不是族名的一部分。
_PS_FOUNDARY_RE = re.compile(r"(?:psmt|mt|ps)$", re.I)

# 字重词表（键是 token 小写、去分隔符后的形式）
STYLE_WEIGHT = {
    "thin": 100, "hairline": 100,
    "extralight": 200, "ultralight": 200, "ultrathin": 100,
    "light": 300, "lighter": 300,
    "book": 400, "regular": 400, "normal": 400, "roman": 400,
    "plain": 400, "standard": 400, "text": 400,
    "medium": 500,
    "semibold": 600, "demibold": 600, "demi": 600, "semib": 600,
    "bold": 700,
    "extrabold": 800, "ultrabold": 800,
    "black": 900, "heavy": 900, "ultrablack": 900, "ultra": 900,
}

# 字宽词表（usWidthClass：1..9，默认 5）
STYLE_WIDTH = {
    "ultracondensed": 1, "extracondensed": 2, "condensed": 3, "narrow": 3,
    "semicondensed": 4, "semi": 4,
    "normal": 5, "regular": 5, "book": 5,
    "semiexpanded": 6, "expanded": 7, "extended": 7, "wide": 7,
    "extraexpanded": 8, "ultraexpanded": 9,
}

STYLE_ITALIC = {"italic", "oblique", "kursiv", "slanted", "inclined", "ital"}

# 同一款字体的不同写法。键 / 值都写**展示名**，由调用方过 squash() 再比对。
# 只收「换了个名字、字形完全一致」的写法；相近但不同的（如 Noto Sans SC 与
# Source Han Sans SC 的字重命名体系不同）一律不收，宁可判红。
_ALIAS_PAIRS = (
    ("Microsoft YaHei", "微软雅黑"),
    ("Microsoft YaHei UI", "微软雅黑 UI"),
    ("SimSun", "宋体"),
    ("NSimSun", "新宋体"),
    ("SimHei", "黑体"),
    ("KaiTi", "楷体"),
    ("FangSong", "仿宋"),
    ("DengXian", "等线"),
    ("Arial", "ArialMT"),
    ("Times New Roman", "TimesNewRoman"),
    ("Courier New", "CourierNew"),
    ("Helvetica", "HelveticaMT"),
)


def strip_subset(raw: str) -> str:
    """剥掉 ``ABCDEF+`` 这类子集前缀。"""
    return _SUBSET_RE.sub("", (raw or "").strip())


def squash(text: str) -> str:
    """族名 / 样式词的比较键：NFKC → 小写 → 去空白与分隔符。"""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text).strip().lower()
    return _SQUASH_RE.sub("", normalized)


def _tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).strip()
    return [t for t in _TOKEN_SPLIT_RE.split(normalized) if t]


_TOKEN_RE = re.compile(r"[^\s\-_·・/\\]+")
# Hiragino 一类字体的字重写法：W3 = 300、W6 = 600（与字体文件 OS/2 一致）
_W_STYLE_RE = re.compile(r"^[Ww]([1-9])$")


def _tokens_with_sep(text: str) -> list[tuple[str, str]]:
    """切 token 并保留每个 token 前面的分隔符。

    用来区分「Hiragino Sans GB W3」（空格分隔，W3 是样式）与
    「DFKinBun-W3」（连字符粘连，W3 是族名的一部分）。
    """
    normalized = unicodedata.normalize("NFKC", text).strip()
    out: list[tuple[str, str]] = []
    prev_end = 0
    for match in _TOKEN_RE.finditer(normalized):
        out.append((match.group(0), normalized[prev_end:match.start()]))
        prev_end = match.end()
    return out


def strip_ps_foundary(raw: str) -> str:
    """剥掉 PostScript 铸造厂后缀：``TimesNewRomanPSMT`` → ``TimesNewRoman``。

    只剥一次、只剥已知后缀，且要求剥完还剩至少 3 个字符——避免把短族名
    （``MS`` / ``PS``）整个吃掉。
    """
    text = (raw or "").strip()
    match = _PS_FOUNDARY_RE.search(text)
    if not match:
        return text
    head = text[:match.start()]
    return head if len(head) >= 3 else text


def _tail_is_style(tail: str) -> bool:
    """PostScript 名里 ``-`` 后面那段是不是样式/铸造厂写法。

    ``Arial-BoldMT`` 的 ``BoldMT`` 是；``SimSun-ExtG`` 的 ``ExtG`` 不是——
    后者是族名的一部分（ExtG = 扩展 G 区），截掉会把 SimSun-ExtG 认成 SimSun。
    """
    text = strip_ps_foundary(tail)
    key = squash(text)
    if not key:
        return False
    if key in STYLE_WEIGHT or key in STYLE_WIDTH or key in STYLE_ITALIC:
        return True
    parts = [squash(p) for p in _tokens(text) if squash(p)]
    if not parts:
        return False
    return all(
        p in STYLE_WEIGHT or p in STYLE_WIDTH or p in STYLE_ITALIC
        or bool(_PS_FOUNDARY_RE.fullmatch(p))
        for p in parts
    )


def postscript_family_name(raw: str) -> str:
    """把 PostScript 字体名还原成可读族名。

    ``ArialMT`` → ``Arial``；``Arial-BoldMT`` → ``Arial``；
    ``TimesNewRomanPSMT`` → ``TimesNewRoman``；``STSong-Light`` → ``STSong``。
    做法：先剥子集前缀，按 ``-`` 取第一段（仅当 ``-`` 后是样式/铸造厂写法时；
    ``SimSun-ExtG`` 这类族名自带连字符的保持原样），再剥铸造厂后缀。
    """
    clean = strip_subset(raw).strip()
    if "-" in clean:
        head, tail = clean.split("-", 1)
        if _tail_is_style(tail):
            return strip_ps_foundary(head).strip()
        return strip_ps_foundary(clean).strip()
    return strip_ps_foundary(clean).strip()


def aliases_for(raw: str) -> list[str]:
    """返回 ``raw`` 的等价写法（展示名），供建库与匹配双向查表。

    ``微软雅黑`` ↔ ``Microsoft YaHei`` 这一类中英文字体名，文档侧和字体库侧
    可能各用一种写法。这里给出**另一侧的写法**，调用方仍要做严格 squash 全等。
    """
    wanted = squash(raw)
    out: list[str] = []
    for left, right in _ALIAS_PAIRS:
        if wanted == squash(left):
            out.append(right)
        elif wanted == squash(right):
            out.append(left)
    return out


def equivalent_keys(raw: str) -> set[str]:
    """一个字体名的所有严格等价族名键：本名 + PostScript 还原 + 别名。"""
    keys: set[str] = set()
    names = [raw or ""]
    ps_name = postscript_family_name(names[0])
    if ps_name:
        names.append(ps_name)
    for name in list(names):
        for alias in aliases_for(name):
            names.append(alias)
        for alias in aliases_for(postscript_family_name(name)):
            names.append(alias)
    for name in names:
        key = split(name).family_key or squash(name)
        if key:
            keys.add(key)
    return keys


def families_equal(doc_key: str, lib_family: str) -> bool:
    """文档族名键与库内族名是否**确定等价**（PostScript 名 / 别名）。

    匹配阶段已经据此找到同一张 face，判定阶段必须用同一套等价规则，
    否则会出现「找到了候选，却又判成族名不同」的自相矛盾。
    """
    if not doc_key or not lib_family:
        return False
    if doc_key == split(lib_family).family_key:
        return True
    return bool(equivalent_keys(doc_key) & equivalent_keys(lib_family))


def style_weight_of(style: str) -> Optional[int]:
    """从样式字符串（如 ``Bold Italic``）里映射出字重；映射不出返回 ``None``。

    这是「路线 B」：字体文件读不出来时才用，映射不出的样式（``65S`` / ``Display``）
    一律返回 ``None``，上层据此拒绝判绿。
    """
    tokens = [t.lower() for t in _tokens(style or "")]
    if not tokens:
        return None
    for i, token in enumerate(tokens):
        if token in STYLE_WEIGHT:
            return STYLE_WEIGHT[token]
        if i + 1 < len(tokens):
            pair = token + tokens[i + 1]
            if pair in STYLE_WEIGHT:
                return STYLE_WEIGHT[pair]
    return None


def style_italic_of(style: str) -> Optional[bool]:
    """从样式字符串判断是否斜体。含斜体词 → True；只有字重词 → False；都没有 → None。"""
    tokens = [t.lower() for t in _tokens(style or "")]
    if not tokens:
        return None
    if any(token in STYLE_ITALIC for token in tokens):
        return True
    if any(token in STYLE_WEIGHT for token in tokens):
        return False
    return None


def split(raw: str) -> NameParts:
    """把字体名拆成族名 + 样式。

    返回的 ``weight`` / ``italic`` / ``width`` 可能来自样式词推断：
    ``weight_inferred`` 为真表示「没识别到字重词，按 Regular=400」，
    调用方需要据此决定能不能判绿。

    特例：``Hiragino Sans GB W3`` / ``W6`` 这种「族名 + 空格 + W数字」的写法，
    ``W3`` 是字重（OpenType 里就是 300 / 600），不是族名的一部分。
    只认**空格分隔**的末尾 ``W[1-9]``；``DFKinBun-W3`` 这类连字符粘连的
    仍是族名（``-W3`` 是字体名自带的）。
    """
    clean = strip_subset(raw)
    pairs = _tokens_with_sep(clean)
    tokens = [t for t, _ in pairs]
    if not tokens:
        return NameParts(family="", family_key="", style_key="", weight=400,
                         italic=False, width=5, weight_inferred=True,
                         width_inferred=True, italic_inferred=True)

    weight: Optional[int] = None
    width: Optional[int] = None
    italic: Optional[bool] = None
    consumed: list[str] = []

    # 从右端最多吃 3 个样式 token；k >= 2 保证族名至少留一个 token。
    # PostScript 样式词会带铸造厂后缀（BoldMT / ItalicPS / SemiboldPSMT），
    # 先剥掉再查词表，否则 Arial-BoldMT 会被当成族名而不是 Arial + Bold。
    def _style_token(value: str) -> str:
        return strip_ps_foundary(value.lower())

    # 从右端最多吃 3 个样式 token；k >= 2 保证族名至少留一个 token
    k = len(tokens)
    while k >= 2 and len(consumed) < 3:
        one = _style_token(tokens[k - 1])
        two = _style_token(tokens[k - 2] + tokens[k - 1]) if k >= 2 else ""

        if weight is None and two in STYLE_WEIGHT:
            weight = STYLE_WEIGHT[two]
            consumed[0:0] = [tokens[k - 2], tokens[k - 1]]
            k -= 2
            continue
        if weight is None and one in STYLE_WEIGHT:
            weight = STYLE_WEIGHT[one]
            consumed.insert(0, tokens[k - 1])
            k -= 1
            continue
        # 末尾「空格 + W数字」：Hiragino Sans GB W3 的 W3 是字重，不是族名
        w_match = _W_STYLE_RE.match(tokens[k - 1])
        if weight is None and w_match and " " in pairs[k - 1][1]:
            weight = int(w_match.group(1)) * 100
            consumed.insert(0, tokens[k - 1])
            k -= 1
            continue
        if width is None and two in STYLE_WIDTH and two not in STYLE_WEIGHT:
            width = STYLE_WIDTH[two]
            consumed.insert(0, tokens[k - 1])
            consumed.insert(0, tokens[k - 2])
            k -= 2
            continue
        if width is None and one in STYLE_WIDTH and one not in STYLE_WEIGHT:
            width = STYLE_WIDTH[one]
            consumed.insert(0, tokens[k - 1])
            k -= 1
            continue
        if italic is None and one in STYLE_ITALIC:
            italic = True
            consumed.insert(0, tokens[k - 1])
            k -= 1
            continue
        break

    family_tokens = tokens[:k]
    family = " ".join(family_tokens)
    return NameParts(
        family=family,
        family_key=squash(family),
        style_key=squash("".join(consumed)),
        weight=400 if weight is None else weight,
        italic=bool(italic),
        width=5 if width is None else width,
        weight_inferred=weight is None,
        width_inferred=width is None,
        italic_inferred=italic is None,
    )
