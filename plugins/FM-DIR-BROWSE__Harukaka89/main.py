"""FontManager 2.9.3 directory-based font management, Windows."""

import ctypes
from ctypes import wintypes
import http.server
import json
import os
from pathlib import Path
import secrets
import stat
import struct
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request


HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
TITLE = "本地目录浏览器"
MENU = "打开本地目录浏览器"
LOCATE_MENU = "在本地目录浏览器中打开"
EXTENSIONS = {".ttf", ".otf", ".ttc", ".otc"}
INTERNAL = {".fontmanager", "_重复字体"}
SFNT = {b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1"}
MAX_FONT_BYTES = 192 * 1024 * 1024


def emit(kind, **fields):
    sys.stdout.write(json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def debug(error):
    sys.stderr.write(f"{type(error).__name__}: {error}\n")


def path_key(path):
    value = os.path.normcase(os.path.normpath(path))
    if value.startswith("\\\\?\\unc\\"):
        return "\\\\" + value[8:]
    return value.removeprefix("\\\\?\\")


def is_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def scan(root):
    pending = [(root, [])]
    while pending:
        folder, relative = pending.pop()
        files, children = [], []
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda item: (item.name.casefold(), item.name)):
                info = entry.stat(follow_symlinks=False)
                if is_reparse(info):
                    continue
                if stat.S_ISDIR(info.st_mode) and entry.name.casefold() not in INTERNAL:
                    children.append((Path(entry.path), [*relative, entry.name]))
                elif stat.S_ISREG(info.st_mode) and Path(entry.name).suffix.lower() in EXTENSIONS:
                    files.append(Path(entry.path))
        yield relative, files
        pending.extend(reversed(children))


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Host:
    def __init__(self, base, token):
        parsed = urllib.parse.urlsplit(base)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
            or parsed.username or parsed.password or parsed.path.rstrip("/") != "/api/v1"
            or parsed.query or parsed.fragment):
            raise ValueError("FontManager 本地 API 地址无效")
        self.base = base.rstrip("/")
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, route, payload=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(self.base + route, data=data, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json",
        })
        try:
            with self.opener.open(req, timeout=60) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            with error:
                try:
                    body = json.load(error)
                except (ValueError, UnicodeError):
                    body = {}
            message = body.get("error") if isinstance(body, dict) else None
            raise ApiError(error.code, message or f"FontManager HTTP {error.code}") from None

    def fonts(self):
        for attempt in range(2):
            rows, offset, total = [], 0, None
            while total is None or offset < total:
                page = self.request(f"/fonts?limit=1000&offset={offset}")
                items = page["faces"]
                if total is not None and (page["total"] != total or not items):
                    break
                total = page["total"]
                rows.extend(items)
                offset += len(items)
                if not items:
                    break
            if len(rows) == total and len({row["id"] for row in rows}) == total:
                return rows
        raise OSError("FontManager 字体索引正在变化，请稍后重新扫描")

    @staticmethod
    def registered_paths():
        import winreg

        key = r"Software\Microsoft\Windows NT\CurrentVersion\Fonts"
        system_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        paths = set()
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                registry = winreg.OpenKey(hive, key)
            except FileNotFoundError:
                continue
            with registry:
                for index in range(winreg.QueryInfoKey(registry)[1]):
                    _, value, kind = winreg.EnumValue(registry, index)
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and value.strip():
                        path = system_fonts / value if "\\" not in value and "/" not in value else value
                        paths.add(path_key(str(path)))
        return paths

    def set_active(self, paths, active):
        route = "/fonts/activate" if active else "/fonts/deactivate"
        return self.request(route, {"paths": paths})


def index_fonts(loader):
    try:
        index = {}
        for face in loader():
            index.setdefault(path_key(face["path"]), []).append(face)
        return index
    except (OSError, ApiError, ValueError, KeyError, TypeError) as error:
        debug(error)
        return None


def decorate(file, path, index):
    matches = [] if index is None else index.get(path_key(str(path)), [])
    matches = sorted(matches, key=lambda face: face["faceIndex"])
    file["faces"] = [{key: face[key] for key in ("faceIndex", "family", "style")} for face in matches]
    file["hostPath"] = matches[0]["path"] if matches else None
    file["manageable"] = bool(matches) and any(
        face.get("deactivatable") and face.get("source") != "system" for face in matches
    )
    states = {bool(face.get("active")) for face in matches}
    file["state"] = (
        "unknown" if index is None else "unindexed" if not matches else
        "mixed" if len(states) > 1 else "active" if True in states else "inactive"
    )


def build_tree(root, loader):
    rows = list(scan(root))
    index = index_fonts(loader)
    directories, count, unmatched = [], 0, 0
    prefix = secrets.token_hex(8)
    for relative, paths in rows:
        files = []
        for path in paths:
            count += 1
            file = {"id": f"{prefix}-{count}", "name": path.name}
            decorate(file, path, index)
            unmatched += file["state"] == "unindexed"
            files.append(file)
        directories.append({"path": relative, "files": files})
    return {"root": str(root), "directories": directories, "files": count,
            "unindexed": None if index is None else unmatched, "indexAvailable": index is not None}


def choose_directory():
    class BrowseInfo(ctypes.Structure):
        _fields_ = [
            ("owner", wintypes.HWND), ("root", ctypes.c_void_p),
            ("display", wintypes.LPWSTR), ("title", wintypes.LPCWSTR),
            ("flags", wintypes.UINT), ("callback", ctypes.c_void_p),
            ("data", wintypes.LPARAM), ("image", ctypes.c_int),
        ]

    ole = ctypes.OleDLL("ole32")
    shell = ctypes.WinDLL("shell32")
    user = ctypes.WinDLL("user32")
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    owner = user.GetForegroundWindow()
    pid = wintypes.DWORD()
    if owner:
        user.GetWindowThreadProcessId(owner, ctypes.byref(pid))
    if pid.value != os.getppid():
        owner = None
    ole.OleInitialize.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    shell.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BrowseInfo)]
    shell.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell.SHGetPathFromIDListEx.argtypes = [
        ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
    ]
    shell.SHGetPathFromIDListEx.restype = wintypes.BOOL
    display = ctypes.create_unicode_buffer(260)
    result = ctypes.create_unicode_buffer(32768)
    info = BrowseInfo(owner, None, ctypes.cast(display, wintypes.LPWSTR),
                      "选择字体目录", 0x0001 | 0x0010 | 0x0040, None, 0, 0)
    ole.OleInitialize(None)
    try:
        item = shell.SHBrowseForFolderW(ctypes.byref(info))
        if not item:
            return None
        try:
            if not shell.SHGetPathFromIDListEx(item, result, len(result), 0):
                raise OSError("无法读取所选文件夹的路径")
            return Path(result.value).resolve(strict=True)
        finally:
            ole.CoTaskMemFree(item)
    finally:
        ole.OleUninitialize()


def read_at(stream, offset, length, size):
    if offset < 0 or length < 0 or offset + length > size:
        raise ValueError("字体表超出文件范围")
    stream.seek(offset)
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("字体文件读取不完整")
    return data


def font_layout(stream, size):
    header = read_at(stream, 0, 4, size)
    if header == b"ttcf":
        version, count = struct.unpack(">II", read_at(stream, 4, 8, size))
        if version not in (0x00010000, 0x00020000) or not 1 <= count <= 4096:
            raise ValueError("不支持此字体集合格式")
        return struct.unpack(f">{count}I", read_at(stream, 12, 4 * count, size))
    if header not in SFNT:
        raise ValueError("无法识别此字体格式")
    return None


def face_count(path):
    with path.open("rb") as stream:
        return len(font_layout(stream, os.fstat(stream.fileno()).st_size) or (0,))


def checksum(data):
    return sum(word for (word,) in struct.iter_unpack(">I", data)) & 0xFFFFFFFF


def legacy_format4(table):
    length = struct.unpack_from(">H", table, 2)[0]
    twice = struct.unpack_from(">H", table, 6)[0]
    table = table[:length]
    segments = twice // 2
    if not segments or twice % 2 or 16 + 8 * segments > len(table):
        raise ValueError("旧式字体的字符映射表无效")
    def word(at):
        return struct.unpack_from(">H", table, at)[0]
    previous = -1
    for i in range(segments):
        end = word(14 + i * 2)
        start = word(16 + twice + i * 2)
        delta = word(16 + 2 * twice + i * 2)
        range_at = 16 + 3 * twice + i * 2
        if start > end or start <= previous:
            raise ValueError("旧式字体的字符映射区间无效")
        previous = end
        displacement = word(range_at)
        for code in range(start, min(end + 1, 0xFFFF)):
            if displacement:
                glyph = word(range_at + displacement + 2 * (code - start))
                if not glyph:
                    continue
            else:
                glyph = code
            yield code, (glyph + delta) & 0xFFFF


def unicode_cmap(data):
    """Provide a Unicode cmap for legacy Japanese or Mac Roman collection faces."""
    count = struct.unpack_from(">H", data, 2)[0]
    records = list(struct.iter_unpack(">HHI", data[4:4 + 8 * count]))
    if any((platform == 0 or (platform == 3 and encoding in (0, 1, 10)))
           and struct.unpack_from(">H", data, offset)[0] in (4, 12, 13)
           for platform, encoding, offset in records):
        return data
    mapping = {}
    for platform, encoding, offset in sorted(records, reverse=True):
        fmt = struct.unpack_from(">H", data, offset)[0]
        if (platform, encoding, fmt) == (3, 2, 4):
            pairs, codec = legacy_format4(data[offset:]), "cp932"
        elif (platform, encoding, fmt) == (1, 0, 0):
            pairs, codec = enumerate(data[offset + 6:offset + 262]), "mac_roman"
        else:
            continue
        for code, glyph in pairs:
            if not glyph:
                continue
            try:
                character = code.to_bytes(1 if code <= 255 else 2, "big").decode(codec)
            except UnicodeDecodeError:
                continue
            if len(character) == 1:
                mapping.setdefault(ord(character), glyph)
    if not mapping:
        return data
    groups = []
    for code, glyph in sorted(mapping.items()):
        if groups and code == groups[-1][1] + 1 and glyph == groups[-1][2] + code - groups[-1][0]:
            groups[-1][1] = code
        else:
            groups.append([code, code, glyph])
    return (struct.pack(">HHHHIHHIII", 0, 1, 3, 10, 12, 12, 0, 16 + 12 * len(groups), 0, len(groups))
            + b"".join(struct.pack(">III", *group) for group in groups))


def preview_font(path, face_index, repair=False):
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > MAX_FONT_BYTES:
            raise ValueError("文件超过 192 MiB 预览上限")
        offsets = font_layout(stream, size)
        if not 0 <= face_index < (len(offsets) if offsets else 1):
            raise ValueError("字体字面序号无效")
        if offsets is None and not repair:
            return read_at(stream, 0, size, size)
        start = offsets[face_index] if offsets is not None else 0
        flavor, count = struct.unpack(">4sH", read_at(stream, start, 6, size))
        if flavor not in SFNT or not 1 <= count <= 4095:
            raise ValueError("字体集合中的单面目录无效")
        records = list(struct.iter_unpack(">4sIII", read_at(stream, start + 12, 16 * count, size)))
        records = sorted(record for record in records if record[0] != b"DSIG" and record[3])
        if not records or len({record[0] for record in records}) != len(records):
            raise ValueError("字体集合的表目录无效")
        count = len(records)
        exponent = count.bit_length() - 1
        search_range = 16 << exponent
        output = bytearray(struct.pack(">4sHHHH", flavor, count, search_range,
                                       exponent, 16 * count - search_range))
        output.extend(bytes(16 * count))
        head_offset = None
        for row, (tag, _, offset, length) in enumerate(records):
            if len(output) + length > MAX_FONT_BYTES:
                raise ValueError("提取的字体字面超过预览上限")
            data = bytearray(read_at(stream, offset, length, size))
            if tag == b"cmap":
                data = bytearray(unicode_cmap(data))
            if tag == b"post" and repair:
                # The specimen does not use glyph names, which can be malformed in legacy fonts.
                data = bytearray(data[:32].ljust(32, b"\0"))
                data[:4] = b"\0\x03\0\0"
            length = len(data)
            padded = (length + 3) & ~3
            if len(output) + padded > MAX_FONT_BYTES:
                raise ValueError("提取的字体字面超过预览上限")
            if tag == b"head":
                if length < 12:
                    raise ValueError("字体 head 表无效")
                data[8:12] = bytes(4)
                head_offset = len(output)
            data.extend(bytes(padded - length))
            struct.pack_into(">4sIII", output, 12 + row * 16, tag, checksum(data), len(output), length)
            output.extend(data)
        if head_offset is not None:
            struct.pack_into(">I", output, head_offset + 8, (0xB1B0AFBA - checksum(output)) & 0xFFFFFFFF)
        return output


def saved_root():
    try:
        root = json.loads(CONFIG.read_text(encoding="utf-8")).get("root")
        return Path(root) if isinstance(root, str) and Path(root).is_absolute() else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError) as error:
        debug(error)
        return None


def save_root(root):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=CONFIG.parent,
                                         prefix=".folder-", delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump({"root": str(root)}, temp, ensure_ascii=False)
        temp_path.replace(CONFIG)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()


class Browser:
    def __init__(self, host):
        self.host = host
        self.loader = host if callable(host) else host.fonts
        self.registered_paths = getattr(host, "registered_paths", None)
        self.lock = threading.Lock()
        self.root = self.saved_root = saved_root()
        self.result = None
        self.files = {}
        self.worker = None
        self.busy = False
        self.message = ""
        self.version = 0
        self.location = None
        self.choices = {}
        self.queued_family = None

    def refresh(self, root, *, remember=True, loader=None):
        data = build_tree(root, loader if loader is not None else self.loader)
        files = {f["id"]: (root.joinpath(*directory["path"], f["name"]), f)
                 for directory in data["directories"] for f in directory["files"]}
        if remember and root != self.saved_root:
            save_root(root)
            self.saved_root = root
        with self.lock:
            self.location = None
            self.choices = {}
            self.result, self.files, self.root = data, files, root
            self.version += 1
            self.message = "" if data["indexAvailable"] else "暂时无法读取 FontManager 索引。仍可预览字体。"

    def sync_registration(self):
        # Native 2.9.3 activation changes the registry without updating GET /fonts.
        if self.registered_paths is None or not self.result or not self.result["indexAvailable"]:
            return None
        try:
            registered = self.registered_paths()
        except OSError:
            return None
        changed = False
        for _, file in self.files.values():
            if file["manageable"]:
                state = "active" if path_key(file["hostPath"]) in registered else "inactive"
                if file["state"] != state:
                    file["state"] = state
                    changed = True
        return changed

    def snapshot(self, version):
        with self.lock:
            if not self.busy and self.sync_registration():
                self.version += 1
            result = None
            if version != self.version and self.result:
                data = self.result
                result = {**data, "directories": [
                    {"path": row["path"], "files": [
                        {k: v for k, v in f.items() if k != "hostPath"} for f in row["files"]
                    ]} for row in data["directories"]
                ]}
            return {"result": result, "version": self.version, "busy": self.busy,
                    "message": self.message, "canRefresh": self.root is not None,
                    "location": self.location}

    def locate(self, family):
        if not isinstance(family, str) or not family.strip():
            raise ValueError("右键菜单未提供字族名")
        with self.lock:
            self.location = None
            self.choices = {}
        rows = self.loader()
        candidates = {}
        for face in rows:
            if face["family"].strip().casefold() != family.strip().casefold():
                continue
            path = Path(face["path"])
            if not path.is_absolute() or path.suffix.lower() not in EXTENSIONS:
                continue
            try:
                info = path.lstat()
                if is_reparse(info) or not stat.S_ISREG(info.st_mode):
                    continue
                real = path.resolve(strict=True)
                if path_key(str(real)) != path_key(str(path)):
                    continue
            except OSError:
                continue
            folder = real.parent
            candidates.setdefault(path_key(str(folder)), folder)
        if not candidates:
            raise ValueError(f"找不到「{family}」对应的可用字体文件")

        root = self.root
        in_tree = {key: folder for key, folder in candidates.items()
                   if root is not None and folder.is_relative_to(root)}
        if in_tree:
            candidates = in_tree
        if len(candidates) == 1:
            self.show_folder(next(iter(candidates.values())), loader=lambda: rows)
            return

        choices = {secrets.token_urlsafe(12): candidates[key] for key in sorted(candidates)}
        with self.lock:
            self.choices = choices
            self.version += 1
            self.location = {"revision": self.version, "family": family, "choices": [
                {"id": key, "path": str(folder)} for key, folder in choices.items()
            ]}

    def show_folder(self, folder, loader=None):
        key = path_key(str(folder))
        if not folder.is_dir() or path_key(str(folder.resolve(strict=True))) != key:
            raise ValueError(f"字体文件夹已变更：{folder}")
        root = self.root
        if root is None or not folder.is_relative_to(root):
            root = folder

        def find():
            if self.root == root and self.result is not None:
                return next((row["path"] for row in self.result["directories"]
                             if path_key(str(root.joinpath(*row["path"]))) == key), None)

        relative = find()
        if relative is None:
            self.refresh(root, remember=False, loader=loader)
            relative = find()
        if relative is None:
            raise ValueError(f"无法在目录树中定位文件夹：{folder}")
        with self.lock:
            self.choices = {}
            self.version += 1
            self.location = {"revision": self.version, "folder": relative}

    def file(self, file_id):
        with self.lock:
            item = self.files.get(file_id)
        if item is None:
            raise ValueError("此文件已不在当前扫描结果中")
        path, file = item
        info = path.lstat()
        if (is_reparse(info) or not stat.S_ISREG(info.st_mode)
            or path_key(str(path.resolve(strict=True))) != path_key(str(path))):
            raise ValueError("此文件路径已变更，请重新扫描")
        return path, file

    def update_active(self, ids, active):
        if not ids:
            raise ValueError("请选择要操作的字体文件")
        items = [self.file(file_id) for file_id in dict.fromkeys(ids)]
        if len({path.parent for path, _ in items}) != 1:
            raise ValueError("请在同一目录下选择字体")
        if any(not f["manageable"] for _, f in items):
            raise ValueError("所选文件含未索引或不可启停的字体")
        failure = ""
        try:
            report = self.host.set_active([f["hostPath"] for _, f in items], active)
            if report.get("skippedSystem"):
                failure = f"宿主跳过 {report['skippedSystem']} 个系统字体"
        except (ApiError, OSError, ValueError) as error:
            debug(error)
            failure = str(error)
            if isinstance(error, ApiError) and error.status == 403:
                failure += "。请核对「本地 API」的重大操作权限及正式字体库路径。"
        index = index_fonts(self.loader)
        expected = "active" if active else "inactive"
        with self.lock:
            if index is not None:
                for path, file in self.files.values():
                    decorate(file, path, index)
                self.result["indexAvailable"] = True
                self.result["unindexed"] = sum(f["state"] == "unindexed"
                                               for _, f in self.files.values())
            registry_read = self.sync_registration() is not None
            self.version += 1
            confirmed = sum(f["state"] == expected for _, f in items)
            verb = "启用" if active else "停用"
            summary = (f"已确认{verb} {confirmed}/{len(items)} 个文件"
                       if index is not None or registry_read
                       else f"已提交{verb}请求，暂时无法确认实际状态")
            self.message = f"{summary}。{failure}" if failure else summary

    def run(self, action, ids=()):
        try:
            if action == "choose":
                root = choose_directory()
                if root is not None:
                    self.refresh(root)
            elif action == "refresh":
                if self.root is not None:
                    self.refresh(self.root, remember=False)
            elif action == "locate":
                self.locate(ids)
            elif action == "jump":
                choice = self.choices.get(ids[0]) if len(ids) == 1 else None
                if choice is None:
                    raise ValueError("定位结果已更新，请重新选择文件夹")
                self.show_folder(choice)
            else:
                self.update_active(ids, action == "activate")
        except (OSError, ValueError, ApiError, KeyError) as error:
            debug(error)
            with self.lock:
                self.message = str(error)
        finally:
            with self.lock:
                if self.queued_family is None:
                    self.busy = False
                else:
                    family, self.queued_family = self.queued_family, None
                    self.start_locked("locate", family)

    def start_locked(self, action, value):
        self.busy, self.message = True, ""
        self.worker = threading.Thread(target=self.run, args=(action, value), daemon=True)
        self.worker.start()

    def start(self, action, ids=()):
        with self.lock:
            if self.busy:
                if action == "locate":
                    self.queued_family = ids
                    return True
                return False
            self.start_locked(action, ids)
            return True


class Panel(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, browser):
        self.browser = browser
        self.prefix = "/" + secrets.token_urlsafe(24) + "/"
        self.nonce = secrets.token_urlsafe(18)
        self.html = (HERE / "panel.html").read_bytes().replace(b"__NONCE__", self.nonce.encode("ascii"))
        super().__init__(("127.0.0.1", 0), Handler)
        self.authority = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.authority
        self.url = self.origin + self.prefix


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def reply(self, status, data, kind="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        nonce = self.server.nonce
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                         "connect-src 'self'; font-src blob:; base-uri 'none'; form-action 'none'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def data(self, status, **value):
        self.reply(status, json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def route(self):
        target = urllib.parse.urlsplit(self.path)
        if (self.headers.get("Host") != self.server.authority
            or not target.path.startswith(self.server.prefix)
            or target.scheme or target.netloc):
            return None, {}
        return target.path[len(self.server.prefix):], urllib.parse.parse_qs(target.query)

    def do_GET(self):
        route, query = self.route()
        app = self.server.browser
        try:
            if route == "":
                self.reply(200, self.server.html, "text/html; charset=utf-8")
            elif route == "state":
                self.data(200, **app.snapshot(int(query.get("version", ["-1"])[0])))
            elif route in {"preview", "faces"}:
                path, _ = app.file(query.get("id", [""])[0])
                if route == "faces":
                    self.data(200, count=face_count(path))
                else:
                    font = preview_font(path, int(query.get("index", ["0"])[0]),
                                        query.get("repair") == ["1"])
                    self.reply(200, font, "font/otf" if font[:4] == b"OTTO" else "font/ttf")
            else:
                self.data(404, error="找不到这个面板地址")
        except (OSError, ValueError, struct.error) as error:
            self.data(400, error=str(error))

    def do_POST(self):
        route, _ = self.route()
        if route != "action" or self.headers.get("Origin") != self.server.origin:
            self.data(403, error="请求来源无效")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 256 * 1024 or self.headers.get_content_type() != "application/json":
                raise ValueError()
            request = json.loads(self.rfile.read(length))
            action, ids = request["action"], request.get("ids", [])
            if (action not in {"choose", "refresh", "activate", "deactivate", "jump"}
                or not isinstance(ids, list) or not all(isinstance(item, str) for item in ids)):
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError):
            self.data(400, error="操作参数无效")
            return
        if self.server.browser.start(action, ids):
            self.data(202, ok=True)
        else:
            self.data(409, error="请等当前操作完成")


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    app = None
    panel = None
    try:
        for line in sys.stdin:
            try:
                message = json.loads(line)
                if message.get("type") == "init" and app is None:
                    app = Browser(Host(message["apiBase"], message["apiToken"]))
                    emit("log", message=f"{TITLE}已就绪")
                elif message.get("type") == "invoke" and app is not None:
                    hook = message.get("hook")
                    payload = message.get("payload") or {}
                    menu = payload.get("menu")
                    if hook != "settings" and (hook != "context-menu" or menu not in (MENU, LOCATE_MENU)):
                        continue
                    if panel is None:
                        panel = Panel(app)
                        threading.Thread(target=panel.serve_forever, daemon=True).start()
                    if hook == "context-menu" and menu == LOCATE_MENU:
                        app.start("locate", payload.get("family"))
                    elif app.root is not None:
                        app.start("refresh")
                    emit("open-url", url=panel.url, title=TITLE)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                debug(error)
                emit("toast", message="无法打开本地目录浏览器，请查看插件日志。")
    finally:
        if panel:
            panel.shutdown()
            panel.server_close()


if __name__ == "__main__":
    main()
