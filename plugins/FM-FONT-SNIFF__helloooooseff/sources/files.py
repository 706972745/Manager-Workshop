"""离线文件解析：不碰任何外部进程，只读字节。

置信度分级（产品话术必须照这个说，不能统一说「支持 cdr/ai/ps」）：

| 格式 | 路径 | 置信度 |
|---|---|---|
| pdf / ai / eps | ``/BaseFont``（含 Flate 压缩的对象流） | exact |
| psd | ``TySh`` 文本块里的 ``/Name``（UTF-16BE 带 BOM） | exact |
| idml / docx / pptx / svg | zip+xml 或纯文本，直接读属性 | exact |
| cdr | CorelDRAW 自己写进容器的 ``<FontsUsed>`` 清单，或按 libcdr 的读法解 RIFF 的 ``font`` 记录 | exact（两处都拿不到时退回候选串比对，heuristic） |

硬约束：单文件 ≤ 200MB、单文件 ≤ 500ms 预算、零写操作、零外部进程。
"""

from __future__ import annotations

import html
import os
import re
import struct
import time
import zipfile
import zlib

from fonts.normalize import split, strip_subset
from model import (
    EXACT, HEURISTIC, CollectedDoc, DocInfo, DocSide,
)

MAX_BYTES = 200 * 1024 * 1024
TIME_BUDGET = 0.5
# 放弃阈值（秒）。原来是 2 秒，实测一份 21MB 的 PDF 冷启动要 3.6 秒，
# 于是「解析成功」被时间预算静默丢掉，界面上表现为「没有读到字体」。
# 预检本来就在后台线程里跑，多等几秒远好过给出一个错误结论。
ABORT_AFTER = 12.0
# 对象级正则（``N 0 obj ... endobj``）在超大文件上会明显变慢，超过这个尺寸只做线性扫描
MAX_OBJ_SCAN = 24 * 1024 * 1024
# CDR 候选串扫描的解码上限：名字通常在容器前部，没必要把 200MB 全解三遍
MAX_DECODE = 32 * 1024 * 1024
MAX_NAMES = 200
MAX_UNZIP_BYTES = 64 * 1024 * 1024

RASTER_EXTS = {
    ".pdf", ".ai", ".eps", ".ps", ".psd", ".psb", ".cdr", ".cdt", ".svg",
    ".idml", ".docx", ".pptx", ".indd", ".sketch",
}

# PDF/AI 里不是字体名的 CMap 名
_CMAP_RE = re.compile(
    r"^(uni|adobe|identity)[a-z0-9-]*-(ucs2|utf16|gbk|cns|jis|ksc|h|v)$", re.I)
_SUBSET_ONLY_RE = re.compile(r"^[A-Z]{6}\+$")


def _clean_name(name: str) -> str:
    name = (name or "").strip().strip("\x00")
    if not name or len(name) > 120:
        return ""
    if _SUBSET_ONLY_RE.match(name):
        return ""
    if _CMAP_RE.match(name):
        return ""
    if any(ord(ch) < 9 for ch in name):
        return ""
    # 首尾的样式分隔符先剪掉，避免 "Bold," 这类
    return name.strip(" ,;\"'()[]{}")


def _add(names: dict, raw: str, count: int = 1) -> None:
    cleaned = _clean_name(raw)
    if not cleaned:
        return
    names[cleaned] = names.get(cleaned, 0) + max(1, count)


# ── PDF / AI / EPS ────────────────────────────────────────────────────

_PDF_NAME_RE = re.compile(rb"/BaseFont\s*(?:/([^\s/\[\]<>(){}]+)|\(([^)]{1,120})\))")
_OBJ_RE = re.compile(rb"(\d+)\s+0\s+obj(.*?)endobj", re.S)
_DESC_REF_RE = re.compile(rb"/FontDescriptor\s+(\d+)\s+0\s+R")
_PDF_HEX_RE = re.compile(rb"#([0-9A-Fa-f]{2})")


def _pdf_decode_name(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", "replace")
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", "replace")
    unescaped = _PDF_HEX_RE.sub(lambda m: bytes([int(m.group(1), 16)]), raw)
    for encoding in ("utf-8", "latin-1"):
        try:
            return unescaped.decode(encoding)
        except UnicodeDecodeError:
            continue
    return unescaped.decode("latin-1", "replace")


def _pdf_chunks(data: bytes) -> list[bytes]:
    """原始字节 + 所有能解开的 Flate 流。PDF 1.5+ 的字体名大多在对象流里。"""
    chunks = [data]
    budget = 32 * 1024 * 1024
    pos = 0
    while True:
        start = data.find(b"stream", pos)
        if start < 0 or budget <= 0:
            break
        head_end = start + 6
        if data[head_end:head_end + 2] == b"\r\n":
            head_end += 2
        elif data[head_end:head_end + 1] in (b"\n", b"\r"):
            head_end += 1
        end = data.find(b"endstream", head_end)
        if end < 0:
            break
        blob = data[head_end:end]
        pos = end + 9
        if len(blob) < 8 or len(blob) > 8 * 1024 * 1024:
            continue
        try:
            inflated = zlib.decompressobj().decompress(blob, 4 * 1024 * 1024)
        except zlib.error:
            continue
        if inflated:
            chunks.append(inflated)
            budget -= len(inflated)
    return chunks


def parse_pdf(data: bytes) -> tuple[dict, str, dict]:
    """返回 ``(名字→次数, 置信度, 附加标记)``。"""
    names: dict[str, int] = {}
    embedded_objects: set[int] = set()
    font_objects: dict[int, str] = {}
    descriptor_owner: dict[int, int] = {}

    for chunk in _pdf_chunks(data):
        if len(chunk) > MAX_OBJ_SCAN:
            # 大文件跳过逐对象解析，直接线性扫（快、可能把已内嵌的也报出来，
            # 但有内嵌标记时会整体跳过，坏处有限）
            for match in _PDF_NAME_RE.finditer(chunk):
                _add(names, _pdf_decode_name(match.group(1) or match.group(2) or b""))
            continue
        for match in _OBJ_RE.finditer(chunk):
            try:
                num = int(match.group(1))
            except ValueError:
                continue
            body = match.group(2)
            base = _PDF_NAME_RE.search(body)
            if base:
                raw = base.group(1) or base.group(2) or b""
                name = _pdf_decode_name(raw)
                if name:
                    font_objects[num] = name
                    if b"/FontFile" in body:
                        embedded_objects.add(num)
                    ref = _DESC_REF_RE.search(body)
                    if ref:
                        try:
                            descriptor_owner[int(ref.group(1))] = num
                        except ValueError:
                            pass
            if b"/FontFile" in body and not base:
                embedded_objects.add(num)

    # 字体对象引用了一个带 FontFile 的 FontDescriptor → 该字体已内嵌
    for desc_num, owner in descriptor_owner.items():
        if desc_num in embedded_objects:
            embedded_objects.add(owner)

    embedded_names = {font_objects[n] for n in embedded_objects if n in font_objects}
    for num, name in font_objects.items():
        if name in embedded_names:
            continue          # 已内嵌 → 不需要启用，别报缺失
        _add(names, name)

    if not names and not embedded_names:
        # 对象流解析不出来时退回直接扫（可能是没压缩的老 PDF）。
        # 但**已知有内嵌字体**时不能退：那说明对象解析是成功的，只是全被过滤了，
        # 再直扫一遍会把刚排除的内嵌字体又捞回来，全内嵌的 PDF 于是报出一堆
        # 根本不需要启用的「缺失字体」。
        for match in _PDF_NAME_RE.finditer(data):
            raw = match.group(1) or match.group(2) or b""
            _add(names, _pdf_decode_name(raw))

    return names, EXACT, {"embedded": bool(embedded_names)}


def parse_eps(data: bytes) -> tuple[dict, str, dict]:
    names: dict[str, int] = {}
    for match in re.finditer(rb"%%DocumentFonts:\s*([^\r\n]+)", data):
        for part in re.split(rb"[,;\s]+", match.group(1)):
            _add(names, _pdf_decode_name(part.strip()))
    for match in _PDF_NAME_RE.finditer(data):
        _add(names, _pdf_decode_name(match.group(1) or match.group(2) or b""))
    return names, EXACT, {}


# ── PSD ───────────────────────────────────────────────────────────────

_PSD_NAME_RE = re.compile(rb"/Name\s*(\((?:[^()\\]|\\.){0,200}\)|/[^\s/\[\]<>()]{1,120})")


def parse_psd(data: bytes) -> tuple[dict, str, dict]:
    names: dict[str, int] = {}
    windows = 0
    pos = 0
    while windows < 512:
        idx = data.find(b"TySh", pos)
        if idx < 0:
            break
        windows += 1
        window = data[idx:idx + 96 * 1024]
        for match in _PSD_NAME_RE.finditer(window):
            token = match.group(1)
            if token.startswith(b"("):
                inner = token[1:-1]
                # 反转义 \( \) \\
                inner = inner.replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
                name = _pdf_decode_name(inner)
            else:
                name = _pdf_decode_name(token[1:])
            _add(names, name)
        pos = idx + 4
    return names, EXACT, {}


# ── zip 系（CDR X4+ / IDML / DOCX / PPTX） ────────────────────────────

def _zip_read(path: str, wanted) -> bytes:
    out = bytearray()
    try:
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir() or not wanted(info.filename):
                    continue
                if info.file_size > MAX_UNZIP_BYTES or len(out) > MAX_UNZIP_BYTES:
                    continue
                try:
                    out.extend(zf.read(info))
                except Exception:
                    continue
    except (zipfile.BadZipFile, OSError):
        return b""
    return bytes(out)


def parse_zip_doc(path: str) -> tuple[dict, str, dict]:
    """IDML / DOCX / PPTX / SVG(zip) —— zip + xml，可精确取。"""
    names: dict[str, int] = {}
    with zipfile.ZipFile(path) as zf:
        entries = [i for i in zf.infolist() if not i.is_dir()]
        for info in entries[:2000]:
            lower = info.filename.lower()
            if not lower.endswith((".xml", ".rels")):
                continue
            if info.file_size > 32 * 1024 * 1024:
                continue
            try:
                text = zf.read(info).decode("utf-8", "replace")
            except Exception:
                continue
            for pattern in (r'AppliedFont\s*=\s*"([^"]{1,80})"',
                            r'w:(?:ascii|hAnsi|eastAsia|cs)\s*=\s*"([^"]{1,80})"',
                            r'typeface\s*=\s*"([^"]{1,80})"',
                            r'font-family\s*[:=]\s*"?([^";}]{1,80})'):
                for match in re.finditer(pattern, text):
                    _add(names, match.group(1))
    return names, EXACT, {}


def parse_svg(path: str) -> tuple[dict, str, dict]:
    names: dict[str, int] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(8 * 1024 * 1024)
    except OSError:
        return names, EXACT, {}
    for pattern in (r'font-family\s*[:=]\s*"?([^";}]+)', r'style\s*=\s*"([^"]*)"'):
        for match in re.finditer(pattern, text, re.I):
            chunk = match.group(1)
            for part in re.split(r"[,;]", chunk):
                part = part.strip().strip("\"'")
                if part.lower().startswith("font-family"):
                    part = part.split(":", 1)[-1].strip().strip("\"'")
                _add(names, part)
    return names, EXACT, {}


# ── CDR：参考开源 libcdr（LibreOffice）的读法，直接从文件里取字体清单 ──
#
# 以前这里只会「解容器 + 抽候选串 + 和字体库比对」，抽不到任何东西（实测 0 条）。
# 看了 libcdr 的 CDRParser 之后发现 CDR 里字体信息是**明文可读**的，有两条路：
#
# 1. CorelDRAW 保存时会把「本文档用到的字体」写进 zip 里的 metadata.xml：
#      <FontsUsed><rdf:Bag><rdf:li>Arial</rdf:li>…</rdf:li></rdf:Bag></FontsUsed>
#    （新格式在 META-INF/metadata.xml 且带 cdrinfo: 前缀，老容器在 metadata/metadata.xml）
# 2. RIFF 记录流（zip 里的 content/riffData.cdr，或老版本非 zip 的裸 RIFF）里有一张
#    「font 表」：libcdr::CDRParser::readFont 读它——u16 id、u16 encoding、14 字节保留、
#    以 0x0000 结尾的 UTF-16LE 字体名（版本 < 1200 为单字节名）。X4 之后的记录流还会被
#    包进 LIST 'cmpr'（zlib 压缩的记录流 + 一段压缩的块长度表），小长度值要查表还原。
#
# 两条路都是 CorelDRAW 自己写进去的原始字体名，不用启动/驱动 CorelDRAW，毫秒级返回。

_CDR_MAX_INFLATE = 48 * 1024 * 1024     # 压缩记录流解压上限（位图列表动辄几百 MB，直接跳过）
_CDR_MAX_RIFF = 96 * 1024 * 1024        # 裸 RIFF 读取上限
_CDR_CMAP_BITMAP_LIST = b"bmpt"


def _xml_fonts_used(text: str) -> list[str]:
    """从 CDR 的 metadata.xml 里取 ``<FontsUsed>`` 清单（兼容带命名空间前缀的写法）。"""
    match = re.search(r"<(?:\w+:)?FontsUsed\b[^>]*>(.*?)</(?:\w+:)?FontsUsed>", text, re.S)
    if not match:
        return []
    items = re.findall(r"<(?:\w+:)?li\b[^>]*>(.*?)</(?:\w+:)?li>", match.group(1), re.S)
    out: list[str] = []
    for item in items:
        value = html.unescape(re.sub(r"<[^>]+>", "", item)).strip()
        if value and value not in out:
            out.append(value)
    return out


def _cdr_zip_meta_fonts(zf: zipfile.ZipFile) -> list[str]:
    """zip 容器里的 metadata.xml（META-INF/ 或 metadata/）→ FontsUsed。"""
    for info in zf.infolist():
        if info.is_dir() or not info.filename.lower().endswith("metadata.xml"):
            continue
        if info.file_size > 8 * 1024 * 1024:
            continue
        try:
            text = zf.read(info).decode("utf-8", "replace")
        except Exception:
            continue
        fonts = _xml_fonts_used(text)
        if fonts:
            return fonts
    return []


def _cdr_version_from_form(form: bytes) -> int:
    """RIFF 表单类型 ``CDRE`` → 版本 1400（libcdr::getCDRVersion 的算法）。"""
    if len(form) < 4:
        return 0
    char = form[3]
    if char == 0x20:
        return 300
    if 0x31 <= char < 0x3A:
        return 100 * (char - 0x30)
    if char >= 0x41:
        return 100 * (char - 0x37)
    return 0


def _inflate_cmpr(payload: bytes):
    """解一个 LIST 'cmpr' 的 zlib 记录流；位图列表或解压超限返回 None。"""
    try:
        dec = zlib.decompressobj()
        head = dec.decompress(payload, 16)
    except zlib.error:
        return None
    # 压缩流开头就是 LIST <len> <type>：位图列表不需要，别白解几百 MB
    if len(head) >= 12 and head[8:12] == _CDR_CMAP_BITMAP_LIST:
        return None
    try:
        out = head + dec.decompress(dec.unconsumed_tail, _CDR_MAX_INFLATE)
        if not dec.eof:
            return None          # 解压超限或流不完整
        out += dec.flush()
    except zlib.error:
        return None
    return out


def _cdr_font_name(buf, start: int, end: int, version: int) -> str:
    if version >= 1200:
        raw = bytearray()
        pos = start
        while pos + 1 < end:
            char = buf[pos] | (buf[pos + 1] << 8)
            if char == 0:
                break
            raw += buf[pos:pos + 2]
            pos += 2
        name = bytes(raw).decode("utf-16-le", "replace")
    else:
        stop = buf.find(b"\x00", start, end)
        chunk = bytes(buf[start:stop if stop >= 0 else end])
        name = ""
        for encoding in ("gbk", "cp1252", "latin-1"):
            try:
                name = chunk.decode(encoding)
                break
            except (UnicodeDecodeError, LookupError):
                continue
    return name.replace("\x00", "").strip()


def _cdr_riff_fonts(data: bytes) -> list[str]:
    """按 libcdr 的读法从 CDR 的 RIFF 记录流里取字体表（'font' 记录）。"""
    if len(data) < 12 or data[:4] != b"RIFF":
        return []
    version = _cdr_version_from_form(data[8:12])
    fonts: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        name = (name or "").strip()
        if name and len(name) <= 120 and name not in seen:
            seen.add(name)
            fonts.append(name)

    def walk(buf, start: int, end: int, blocks, depth: int) -> None:
        nonlocal version
        pos = start
        while pos + 8 <= end:
            fourcc = bytes(buf[pos:pos + 4])
            length = struct.unpack_from("<I", buf, pos + 4)[0]
            if blocks and len(blocks) > length:
                length = blocks[length]
            pos += 8
            if length > end - pos:
                length = end - pos
            if fourcc in (b"RIFF", b"LIST"):
                if length >= 4:
                    list_type = bytes(buf[pos:pos + 4])
                    if list_type == b"cmpr":
                        _walk_cmpr(buf, pos, length, depth)
                    elif depth < 32:
                        walk(buf, pos + 4, pos + length, blocks, depth + 1)
            elif fourcc == b"vrsn" and length >= 2:
                version = struct.unpack_from("<H", buf, pos)[0]
            elif fourcc == b"font" and length >= 4:
                if version >= 500:
                    start_name = pos + 4 + 14
                else:
                    start_name = pos + 2
                if start_name < pos + length:
                    add(_cdr_font_name(buf, start_name, pos + length, version))
            pos += length + (length & 1)

    def _walk_cmpr(buf, pos: int, length: int, depth: int) -> None:
        # pos 指向 'cmpr' 四个字节：
        #   +4 cmprsize, +8..+20 保留(12), +20 'CPng', +24 u16 1, +26 u16 4, +28 压缩数据
        if length < 28 or bytes(buf[pos + 20:pos + 24]) != b"CPng":
            return
        if depth >= 32:
            return
        cmprsize = struct.unpack_from("<I", buf, pos + 4)[0]
        data_end = pos + 28 + cmprsize
        if cmprsize <= 0 or data_end > pos + length:
            return
        inflated = _inflate_cmpr(bytes(buf[pos + 28:data_end]))
        if not inflated:
            return
        blocks: list[int] = []
        rest = bytes(buf[data_end:pos + length])
        if rest:
            try:
                table = zlib.decompress(rest)
            except zlib.error:
                table = b""
            blocks = [struct.unpack_from("<I", table, i)[0]
                      for i in range(0, len(table) // 4 * 4, 4)]
        walk(inflated, 0, len(inflated), blocks, depth + 1)

    walk(data, 12, len(data), [], 0)
    return fonts


def _cdr_riff_blob(path: str) -> bytes:
    """取 CDR 的 RIFF 记录流：zip 容器取 content/riffData.cdr，否则读文件头。"""
    if _is_zip(path):
        try:
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    lower = info.filename.lower()
                    if lower.endswith("riffdata.cdr") and not info.is_dir():
                        if info.file_size > _CDR_MAX_RIFF:
                            return b""
                        return zf.read(info)
        except (zipfile.BadZipFile, OSError, RuntimeError):
            return b""
        return b""
    try:
        with open(path, "rb") as fh:
            return fh.read(_CDR_MAX_RIFF)
    except OSError:
        return b""


def parse_cdr(path: str, library=None) -> tuple[dict, str, dict]:
    """CDR 字体清单：优先读 CorelDRAW 写进文件的 ``<FontsUsed>``，
    其次按 libcdr 的读法解 RIFF 的 ``font`` 记录；都不行才退回旧的候选串字典比对。
    """
    names: dict[str, int] = {}
    source = ""
    if _is_zip(path):
        try:
            with zipfile.ZipFile(path) as zf:
                for family in _cdr_zip_meta_fonts(zf):
                    _add(names, family)
        except (zipfile.BadZipFile, OSError):
            pass
        if names:
            source = "metadata"
    if not names:
        for family in _cdr_riff_fonts(_cdr_riff_blob(path)):
            _add(names, family)
        if names:
            source = "font-table"
    if names:
        return names, EXACT, {"cdrSource": source}
    return _parse_cdr_heuristic(path, library)


def _parse_cdr_heuristic(path: str, library=None) -> tuple[dict, str, dict]:
    """旧办法：解容器 → 抽候选串 → 与字体库比对。拿不到真字体表时的兜底。"""
    names: dict[str, int] = {}
    evidence: dict[str, dict] = {}
    if library is None:
        return names, HEURISTIC, {"note": "no-library"}

    blob = _zip_read(path, lambda n: n.lower().startswith("content/")) if _is_zip(path) else b""
    if not blob:
        try:
            with open(path, "rb") as fh:
                blob = fh.read(MAX_BYTES)
        except OSError:
            return names, HEURISTIC, {}
    if len(blob) > MAX_DECODE:
        blob = blob[:MAX_DECODE]

    known = set(library.families())
    if not known:
        return names, HEURISTIC, {"note": "empty-library"}

    candidates = _cdr_candidates(blob)
    for text, encoding in candidates:
        key = split(text).family_key
        if not key or key not in known:
            continue
        raw = strip_subset(text).strip()
        if raw in names:
            names[raw] += 1
            continue
        names[raw] = 1
        encoded = _safe_encode(raw, encoding)
        offset = blob.find(encoded) if encoded else -1
        evidence[raw] = {
            "container": "cdr",
            "fileOffset": offset,
            "raw": raw,
            "encoding": encoding,
            "dictHit": key,
        }
        if len(names) >= MAX_NAMES:
            break
    return names, HEURISTIC, {"evidence": evidence}


def _safe_encode(text: str, encoding: str) -> bytes:
    try:
        return text.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return b""


_RUN_RE = re.compile(r"[0-9A-Za-z\u00c0-\uffff][0-9A-Za-z\u00c0-\uffff \-_]{2,79}")


def _cdr_candidates(blob: bytes) -> list[tuple[str, str]]:
    """从原始字节里抽候选字体名（三种编码各试一遍）。"""
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for encoding in ("utf-16-le", "gbk", "utf-8"):
        try:
            text = blob.decode(encoding, "ignore")
        except LookupError:
            continue
        for match in _RUN_RE.finditer(text):
            value = match.group(0).strip()
            if len(value) < 3:
                continue
            item = (value, encoding)
            if item in seen:
                continue
            seen.add(item)
            out.append(item)
            if len(out) >= 20000:
                return out
    return out


def _is_zip(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"PK\x03\x04"
    except OSError:
        return False


# ── 入口 ──────────────────────────────────────────────────────────────

def detect_format(path: str) -> str:
    """按魔数优先、扩展名兜底。认不出返回空串。"""
    ext = os.path.splitext(path)[1].lower()
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return ""
    if head[:4] == b"%PDF":
        return "ai" if ext == ".ai" else "pdf"
    if head[:4] == b"8BPS":
        return "psd"
    if head[:4] == b"PK\x03\x04":
        if ext in (".idml", ".docx", ".pptx", ".cdr"):
            return ext.lstrip(".") if ext != ".cdr" else "cdr"
        try:
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
        except (zipfile.BadZipFile, OSError):
            return ""
        if any(n.startswith("content/") for n in names):
            return "cdr"
        if any(n.startswith("word/") for n in names):
            return "docx"
        if any(n.startswith("ppt/") for n in names):
            return "pptx"
        if any(n.lower().endswith(".xml") and n.startswith("META-INF") for n in names):
            return "idml"
        return ""
    if head[:4] == b"RIFF" and head[8:12] in (b"CDR7", b"CDR8", b"CDR9", b"CDRA",
                                              b"CDRB", b"CDRC", b"CDRD", b"CDRE"):
        return "cdr"
    if head[:2] == b"%!":
        return "eps"
    if ext == ".svg":
        return "svg"
    if ext in (".cdr", ".cdt"):
        return "cdr"
    if ext == ".eps":
        return "eps"
    return ""


def _doc_side(raw: str, source: str, confidence: str, count: int) -> DocSide:
    parts = split(raw)
    return DocSide(
        raw=raw,
        family_key=parts.family_key,
        style_key=parts.style_key,
        weight=parts.weight,
        italic=parts.italic,
        width=parts.width,
        usage=(("doc", max(1, count)),),
        source=source,
        confidence=confidence,
    )


def collect_file(path: str, library=None, report: dict | None = None) -> CollectedDoc | None:
    """解析单个文件。任何失败都返回 ``None``（上层当作「这个文件跳过」）。

    ``report`` 只用来统计「为什么跳过」：PDF 里字体全部内嵌时，本来就不需要
    启用任何系统字体，但界面若只说「没有读到字体」，用户会以为解析坏了。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size <= 0 or size > MAX_BYTES:
        return None

    fmt = detect_format(path)
    if not fmt:
        return None

    started = time.perf_counter()
    try:
        if fmt in ("pdf", "ai"):
            with open(path, "rb") as fh:
                data = fh.read(MAX_BYTES)
            names, confidence, flags = parse_pdf(data)
        elif fmt == "eps":
            with open(path, "rb") as fh:
                data = fh.read(MAX_BYTES)
            names, confidence, flags = parse_eps(data)
        elif fmt == "psd":
            with open(path, "rb") as fh:
                data = fh.read(MAX_BYTES)
            names, confidence, flags = parse_psd(data)
        elif fmt == "cdr":
            names, confidence, flags = parse_cdr(path, library)
        elif fmt == "svg":
            names, confidence, flags = parse_svg(path)
        elif fmt in ("idml", "docx", "pptx"):
            names, confidence, flags = parse_zip_doc(path)
        else:
            return None
    except Exception:
        return None

    if time.perf_counter() - started > ABORT_AFTER:
        # 病态文件（几十万对象的 PDF）就别耗着了，但要说清是「超时」不是「没字体」
        if report is not None:
            report["timeout"] = int(report.get("timeout") or 0) + 1
        return None

    truncated = len(names) > MAX_NAMES
    items = list(names.items())[:MAX_NAMES]
    fonts = tuple(_doc_side(raw, f"file:{fmt}", confidence, count) for raw, count in items)
    if not fonts:
        # 字体全部内嵌：这份文档不依赖系统字体，属于「没事可做」而不是「读不出来」
        if report is not None and (flags or {}).get("embedded"):
            report["embedded"] = int(report.get("embedded") or 0) + 1
        return None

    info = DocInfo(
        id=f"file:{fmt}|{os.path.normcase(path)}",
        path=path,
        title=os.path.basename(path),
        app="",
        app_version="",
        source=f"file:{fmt}",
        confidence=confidence,
        captured_at=int(time.time()),
        truncated=truncated,
        fonts_hash="",
    )
    return CollectedDoc(info=info, fonts=fonts)


def collect(paths, library=None, report: dict | None = None) -> list:
    """批量预检。``paths`` 可以是文件或目录（目录只取一层）。"""
    out = []
    for path in paths or ():
        if not path:
            continue
        if os.path.isdir(path):
            try:
                entries = sorted(os.scandir(path), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries[:500]:
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                ext = os.path.splitext(entry.name)[1].lower()
                if ext not in RASTER_EXTS:
                    continue
                doc = collect_file(entry.path, library, report)
                if doc:
                    out.append(doc)
            continue
        doc = collect_file(path, library, report)
        if doc:
            out.append(doc)
    return out


def available() -> bool:
    return True
