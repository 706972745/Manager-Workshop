"""读字体文件的 OS/2 / head / post 表，得到字重、斜体、字宽。

为什么必须自己写：``GET /fonts`` 的 ``faces[]`` 只有 ``id / family / style /
postscriptName / path``，**没有 usWeightClass**。三色判定里「完全一致」的
判据是字重、斜体、宽度数值相等，拿不到就判不了绿。

硬约束：
- 纯标准库（``struct`` + ``open``），**禁止 fontTools**——用户机器上跑插件的是
  软件下载的运行时，也可能是系统精简 Python，不能假设装了第三方库；
- 只读，不写任何文件；
- 单文件 200ms 预算，超预算就放弃（返回 ``None``，上层走样式词映射）；
- ``.ttc`` 必须逐个子字体读：直接读第 0 个会把「微软雅黑 Bold」读成 Regular，
  整条判绿直接失效。
"""

from __future__ import annotations

import struct
import time

from model import Metrics

MAX_BUDGET_MS = 200
MAX_TTC_FONTS = 64
MAX_TABLES = 512

SFNT_TAGS = (b"\x00\x01\x00\x00", b"true", b"typ1", b"OTTO")
# 不支持的容器：woff / woff2 有自己的压缩包装，不在字体库的常见形态里
UNSUPPORTED_TAGS = (b"wOFF", b"wOF2")


def _read_one(fh, offset: int) -> Metrics | None:
    """读 offset 处的一个 sfnt 头。表偏移是相对**文件头**的绝对偏移（TTC 亦然）。"""
    try:
        fh.seek(offset)
        header = fh.read(12)
        if len(header) < 12:
            return None
        num_tables = struct.unpack(">H", header[4:6])[0]
        if num_tables == 0 or num_tables > MAX_TABLES:
            return None
        fh.seek(offset + 12)
        records = fh.read(16 * num_tables)
        if len(records) < 16 * num_tables:
            return None
        tables: dict[bytes, tuple[int, int]] = {}
        for i in range(num_tables):
            tag, _checksum, off, length = struct.unpack(">4sIII", records[i * 16:(i + 1) * 16])
            tables[tag] = (off, length)
    except (OSError, struct.error):
        return None

    weight = None
    width = 5
    fs_selection = 0
    mac_style = 0
    italic_angle = 0.0

    os2 = tables.get(b"OS/2")
    if os2 and os2[1] >= 64:
        try:
            fh.seek(os2[0])
            data = fh.read(78)
            if len(data) >= 64:
                weight = struct.unpack(">H", data[4:6])[0]
                width = struct.unpack(">H", data[6:8])[0]
                fs_selection = struct.unpack(">H", data[62:64])[0]
        except (OSError, struct.error):
            pass

    head = tables.get(b"head")
    if head and head[1] >= 54:
        try:
            fh.seek(head[0])
            data = fh.read(54)
            if len(data) >= 46:
                mac_style = struct.unpack(">H", data[44:46])[0]
        except (OSError, struct.error):
            pass

    post = tables.get(b"post")
    if post and post[1] >= 8:
        try:
            fh.seek(post[0])
            data = fh.read(8)
            if len(data) >= 8:
                italic_angle = struct.unpack(">i", data[4:8])[0] / 65536.0
        except (OSError, struct.error):
            pass

    if weight is None:
        # 没有 OS/2 的极老字体：字重交给上层用样式词映射（fail-closed）
        return None
    if weight <= 0 or weight > 1000:
        weight = 400
    if width <= 0 or width > 9:
        width = 5

    italic = bool(fs_selection & 0x01) or bool(fs_selection & (1 << 9)) \
        or bool(mac_style & 0x02) or abs(italic_angle) > 0.5
    return Metrics(index=0, weight=int(weight), italic=italic, width=int(width))


def read_metrics(path: str, budget_ms: int = MAX_BUDGET_MS) -> list[Metrics] | None:
    """返回该文件里所有子字面的度量；读不出来返回 ``None``（不是空列表）。"""
    if not path:
        return None
    started = time.perf_counter()
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if len(head) < 12:
                return None
            tag = head[:4]
            if tag in UNSUPPORTED_TAGS:
                return None
            if tag == b"ttcf":
                count = struct.unpack(">I", head[8:12])[0]
                if count <= 0 or count > 4096:
                    return None
                raw = fh.read(4 * count)
                if len(raw) < 4 * count:
                    return None
                offsets = struct.unpack(">%dI" % count, raw)
            elif tag in SFNT_TAGS:
                offsets = (0,)
            else:
                return None

            out: list[Metrics] = []
            for index, offset in enumerate(offsets[:MAX_TTC_FONTS]):
                if (time.perf_counter() - started) * 1000 > budget_ms and out:
                    break
                metrics = _read_one(fh, offset)
                if metrics is not None:
                    out.append(Metrics(index=index, weight=metrics.weight,
                                       italic=metrics.italic, width=metrics.width))
            return out or None
    except OSError:
        return None


def pick_metrics(metrics: list[Metrics] | None, style_hint: str,
                 want_weight: int | None = None) -> Metrics | None:
    """在一个 ``.ttc`` 的多个子字面里挑出与 ``style`` 对应的那一条。

    挑不唯一就返回 ``None``——上层必须退回样式词映射，且不许用错的字面去判绿。
    """
    if not metrics:
        return None
    if len(metrics) == 1:
        return metrics[0]

    from fonts.normalize import style_weight_of

    wanted = want_weight if want_weight is not None else style_weight_of(style_hint)
    candidates = metrics
    if wanted is not None:
        matched = [m for m in metrics if m.weight == wanted]
        if len(matched) == 1:
            return matched[0]
        if matched:
            candidates = matched

    # 样式里带 italic 词就优先斜体条目
    hint = (style_hint or "").lower()
    if any(w in hint for w in ("italic", "oblique")):
        italic_only = [m for m in candidates if m.italic]
        if len(italic_only) == 1:
            return italic_only[0]
        if italic_only:
            candidates = italic_only
    elif any(w in hint for w in ("regular", "normal", "roman", "book")):
        upright = [m for m in candidates if not m.italic]
        if len(upright) == 1:
            return upright[0]
        if upright:
            candidates = upright

    return candidates[0] if len(candidates) == 1 else None
