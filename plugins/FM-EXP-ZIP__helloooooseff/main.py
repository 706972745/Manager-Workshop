#!/usr/bin/env python3
"""分组 / 快照导出 ZIP（原生导出）—— FontManager 插件。

选若干「分组」或「快照」，每个来源在根目录下建一个同名文件夹，文件夹里每个字族一个
ZIP：名字与产物都以软件自己的导出接口为准。

    根目录/
    └── VAFA-VC-003 充电头/            ← 来源名（非法字符替换为 _）
        ├── HarmonyOS Sans SC.zip
        ├── D-DIN-PRO.zip
        └── Hiragino Sans GB (2).zip    ← 同名已存在时自动加序号

打包分三条路：
  1. 纯自装字体、文件在同一目录  → POST /export/folder（等同详情面板的「全部导出」）
  2. 纯自装字体、文件散在多个目录 → 每个目录各跑一次 /export/folder，再由插件把几个
     zip 合并成一个（这种情况在本机 4066 个族里只有 14 个）
  3. 含系统字体（C:\\Windows\\Fonts） → /export/folder 打不了系统字体目录，改走
     POST /export/fonts 复制到临时目录，再用标准库 zipfile 打包，结果里标注「插件打包」

只读权限 + export + open:external，不写库内任何数据。
"""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile

import ui

try:  # 中文 Windows 上管道默认是 GBK，主程序按 UTF-8 解析
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(PLUGIN_DIR, "config.json")

API_BASE = ""
API_TOKEN = ""

MENU_EXPORT = "导出分组 / 快照为 ZIP…"
MENU_SETTINGS = "导出设置…"
MENU_OPEN = "打开上次导出目录"
MENU_FAMILY_GROUP = "导出分组/快照族字体"
MENU_COLLECTION = "导出该分组为 ZIP…"
MENU_SNAPSHOT = "导出该快照为 ZIP…"

# 分组 / 快照右键菜单（on = collection / snapshot）。宿主各版本对上下文字段的命名未必一致，
# 这里按常见写法逐个试，拿到哪个用哪个 —— 少一个字段就退回「列出全部来源让你勾」。
COLLECTION_KEYS = ("collection", "collectionName", "collection_name", "group", "groupName", "group_name")
SNAPSHOT_KEYS = ("snapshot", "snapshotName", "snapshot_name")

FACE_LIMIT = 500          # /fonts 单页上限（够一个族用，多的自动翻页）
FAIL_LINES_MAX = 20       # 失败清单在 MessageBox 里最多列这么多条
FALLBACK_DIR_NAME = "FontManager 导出"

DEFAULTS = {
    "exportDir": "",
    "includeSystem": False,   # 系统字体每台 Windows 都有，默认不打
    "openAfter": True,
    "lastExportRoot": "",
}

ILLEGAL_CHARS = '<>:"/\\|?*'

FONT_EXTS = {".ttf", ".otf", ".ttc", ".otc", ".woff", ".woff2", ".pfb", ".pfm", ".dfont"}

SEND_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()


# --------------------------------------------------------------------------- 协议

def send(obj):
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with SEND_LOCK:
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except Exception:
            pass


def log(message):
    send({"type": "log", "message": str(message)})


def toast(message):
    send({"type": "toast", "message": str(message)})


def progress(text, percent=None, running=True):
    msg = {"type": "progress", "text": str(text), "running": bool(running)}
    if percent is not None:
        msg["percent"] = max(0, min(100, int(percent)))
    send(msg)


# --------------------------------------------------------------------------- 配置

def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(patch):
    """写配置：只落「与默认值不同」的键，改回默认值就把键删掉。

    过滤统一走 prune_patch()，所以「打开设置什么都不改就点保存」不会写出任何东西；
    配置里一个键都不剩时连 config.json 一起清掉，不留空文件。
    """
    keep = prune_patch(patch)
    cfg = load_config()
    for key in patch:
        if key in keep:
            cfg[key] = keep[key]
        else:
            # 改回默认 = 把键删掉，否则旧值会一直压着默认值
            cfg.pop(key, None)
    if not cfg:
        if os.path.exists(CONFIG_PATH):
            try:
                os.remove(CONFIG_PATH)
            except Exception as e:
                log(f"清理空配置失败：{e}")
        return True
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        log(f"保存配置失败：{e}")
        return False


def setting(key):
    cfg = load_config()
    if key in cfg:
        return cfg[key]
    return DEFAULTS.get(key)


def include_system():
    return bool(setting("includeSystem"))


def open_after():
    return bool(setting("openAfter"))


def expand_path(text):
    return os.path.normpath(os.path.expandvars(os.path.expanduser(str(text).strip())))


def default_export_dir():
    """内置默认导出根目录（不看 config.json、也不看环境变量）。

    exportDir 的默认值不是空串，而是「我的文档\\FontManager 导出」，所以「跟默认一样就不写」
    这类判断必须拿这个函数去比，不能拿 DEFAULTS["exportDir"] 的空串去比。
    """
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, "Documents", FALLBACK_DIR_NAME)


def same_path(left, right):
    """忽略大小写 / 冗余分隔符地比两个路径。"""
    try:
        return (os.path.normcase(os.path.normpath(str(left)))
                == os.path.normcase(os.path.normpath(str(right))))
    except Exception:
        return str(left) == str(right)


def config_defaults():
    """有效默认值表（exportDir 用真实默认目录而不是空串）。"""
    values = dict(DEFAULTS)
    values["exportDir"] = default_export_dir()
    return values


def prune_patch(patch):
    """只留下与默认值不同的键 —— README 承诺「只写与默认值不同的键」。

    settings 保存、导出对话框记忆、lastExportRoot 三个写入点都走这里，别各写一份判断。
    注意 exportDir 是**偏好**（空串或等于默认目录都算默认，剪掉），
    lastExportRoot 是**事实记录**（上次实际导到了哪），只要不是空串就必须写下来：
    哪怕它正好等于当前默认目录，将来默认目录一改，它还得指向真正导出过的那个地方。
    """
    defaults = config_defaults()
    keep = {}
    for key, value in patch.items():
        if key == "exportDir":
            text = str(value or "").strip()
            if not text or same_path(text, default_export_dir()):
                continue
        elif key == "lastExportRoot":
            if not str(value or "").strip():
                continue
        elif isinstance(value, bool) or isinstance(defaults.get(key), bool):
            if bool(value) == bool(defaults.get(key)):
                continue
        elif value == defaults.get(key):
            continue
        keep[key] = value
    return keep


def export_dir():
    """默认导出根目录：环境变量 > config.json > 我的文档下的固定名字。"""
    env = os.environ.get("FM_EXP_ZIP_DIR", "").strip()
    if env:
        return expand_path(env)
    custom = str(setting("exportDir") or "").strip()
    if custom:
        return expand_path(custom)
    return default_export_dir()


def last_export_root():
    value = str(setting("lastExportRoot") or "").strip()
    return expand_path(value) if value else export_dir()


# --------------------------------------------------------------------------- API

def api(method, path, body=None, timeout=180):
    """返回 (status, json|None)，不抛异常 —— 失败信息交给调用方组织文案。"""
    url = API_BASE.rstrip("/") + path
    data = None
    headers = {"Authorization": "Bearer " + API_TOKEN}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except Exception:
            parsed = {"raw": raw[:300]}
        return e.code, parsed
    except Exception as e:
        return 0, {"error": str(e)}


def api_error_text(status, data):
    if status == 0:
        return f"连不上本地 API（{data.get('error') if isinstance(data, dict) else data}）"
    if status == 401:
        return "令牌无效（401）"
    if status == 403:
        return "权限不足（403）—— 检查插件 permissions"
    detail = ""
    if isinstance(data, dict):
        detail = str(data.get("error") or data.get("message") or data.get("raw") or "")[:160]
    return f"HTTP {status} {detail}".strip()


# --------------------------------------------------------------------------- 命名

def safe_name(name, fallback="未命名"):
    """把来源名 / 字族名变成合法文件夹名 / 文件名。

    非法字符替换为 _，去掉首尾空白与结尾的点（Windows 不允许以点或空格结尾）。
    """
    text = str(name or "").strip()
    for ch in ILLEGAL_CHARS:
        text = text.replace(ch, "_")
    text = text.replace("\r", " ").replace("\n", " ").strip()
    text = text.rstrip(" .")
    if not text:
        text = fallback
    # 保留设备名会让 Windows 直接拒绝建文件
    reserved = {"CON", "PRN", "AUX", "NUL"}
    reserved.update({f"COM{i}" for i in range(1, 10)})
    reserved.update({f"LPT{i}" for i in range(1, 10)})
    if text.upper() in reserved:
        text = text + "_"
    return text


def unique_zip_path(folder, base):
    """同名 ZIP 已存在时追加 (2)、(3)…，绝不覆盖。"""
    candidate = os.path.join(folder, base + ".zip")
    index = 2
    while os.path.exists(candidate) and index < 1000:
        candidate = os.path.join(folder, f"{base} ({index}).zip")
        index += 1
    return candidate


# --------------------------------------------------------------------------- 字体数据

def face_path(face):
    """字体的真实文件路径：优先 path 字段，退化为 id.split('#')[0]。"""
    path = str(face.get("path") or "").strip()
    if not path:
        path = str(face.get("id") or "").split("#")[0].strip()
    return path


def family_faces(family):
    """GET /fonts?family=<族名> 分页拿全该族字面。返回 (faces, error)。"""
    faces = []
    offset = 0
    while True:
        query = (f"/fonts?limit={FACE_LIMIT}&offset={offset}"
                 f"&family={urllib.parse.quote(str(family))}")
        status, data = api("GET", query)
        if status != 200 or not isinstance(data, dict):
            return [], api_error_text(status, data)
        batch = data.get("faces") or []
        faces.extend(batch)
        offset += len(batch)
        total = data.get("total")
        if not batch or not total or offset >= int(total):
            break
    if not faces:
        return [], ""
    # family 参数可能是模糊匹配：能精确对上就只留精确的，一个都对不上就整批留下
    exact = [f for f in faces if str(f.get("family") or "").strip() == str(family).strip()]
    return (exact or faces), ""


def unique_paths(faces):
    """按 face 顺序去重路径（可变字体一个文件多个 faceIndex 只算一次）。"""
    out = []
    seen = set()
    for face in faces:
        path = face_path(face)
        if not path:
            continue
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def system_roots():
    roots = []
    windir = os.environ.get("SystemRoot") or r"C:\Windows"
    roots.append(os.path.normcase(os.path.join(windir, "Fonts")))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(os.path.normcase(os.path.join(local, "Microsoft", "Windows", "Fonts")))
    return roots


def is_system_path(path):
    """是否落在系统字体目录（%WINDIR%\\Fonts 或 %LOCALAPPDATA%\\Microsoft\\Windows\\Fonts）。"""
    try:
        norm = os.path.normcase(os.path.abspath(path))
    except Exception:
        norm = os.path.normcase(str(path))
    for root in system_roots():
        if norm == root or norm.startswith(root + os.sep):
            return True
    return False


def norm_style(text):
    """样式归一：忽略大小写、空格、连字符、下划线。"""
    return re.sub(r"[\s\-_]+", "", str(text or "")).lower()


def match_style_faces(faces, styles):
    """按 style 精确匹配（归一后比较）挑出快照里点名的那些字面。"""
    wanted = {norm_style(s) for s in (styles or []) if str(s or "").strip()}
    if not wanted:
        return []
    return [f for f in faces if norm_style(f.get("style")) in wanted]


# --------------------------------------------------------------------------- 来源

def source_label(source, mark=""):
    return f"［{source['kind']}］{source['name']} · {len(source['families'])} 族{mark}"


def source_requests(source):
    """来源 → 每个字族的导出请求（快照带上要限定的字重列表）。"""
    styles_map = source.get("styles") or {}
    requests = []
    for family in source["families"]:
        requests.append({"family": family, "styles": styles_map.get(family) or []})
    return requests


def load_sources():
    """拉分组 + 快照，拼成来源列表。返回 (sources, error)。"""
    sources = []

    status, data = api("GET", "/collections")
    if status != 200 or not isinstance(data, dict):
        return [], f"读分组失败：{api_error_text(status, data)}"
    collections = data.get("collections") or {}
    if isinstance(collections, dict):
        for name in collections:
            families = [str(x).strip() for x in (collections.get(name) or []) if str(x).strip()]
            if not families:
                continue
            seen = set()
            unique = []
            for fam in families:
                if fam in seen:
                    continue
                seen.add(fam)
                unique.append(fam)
            sources.append({"kind": "分组", "name": str(name), "families": unique, "styles": {}})

    status, data = api("GET", "/snapshots")
    if status != 200 or not isinstance(data, dict):
        return sources, f"读快照失败：{api_error_text(status, data)}"
    snapshots = data.get("snapshots") or []
    for snap in snapshots:
        if not isinstance(snap, dict):
            continue
        grouped = {}
        order = []
        for entry in (snap.get("entries") or []):
            if not isinstance(entry, dict):
                continue
            family = str(entry.get("family") or "").strip()
            if not family:
                continue
            if family not in grouped:
                grouped[family] = []
                order.append(family)
            style = str(entry.get("style") or "").strip()
            if style and style not in grouped[family]:
                grouped[family].append(style)
        if not order:
            continue
        sources.append({
            "kind": "快照",
            "name": str(snap.get("name") or "快照"),
            "families": order,
            "styles": grouped,
        })

    return sources, ""


# --------------------------------------------------------------------------- 导出

def archive_by_host(font_path, dest, files):
    """走 /export/folder（等同「全部导出」）。返回 (ok, 文件数或错误文案)。

    实测：`familyPaths` 并不会真的收窄——接口总是把字族所在文件夹里的本族文件 + 该目录
    的授权书全打进去。所以快照的字重限定在这里无效，收窄由 filter_zip_subset() 在打完之后做。
    仍然照传 familyPaths：将来接口真的支持了，结果也一样。
    """
    status, data = api("POST", "/export/folder", {
        "fontPath": font_path,
        "dest": dest,
        "familyPaths": list(files),
    }, timeout=600)
    if status != 200:
        return False, api_error_text(status, data)
    report = (data or {}).get("report") if isinstance(data, dict) else None
    if not isinstance(report, dict):
        return False, "导出接口没有返回 report"
    return True, int(report.get("files") or len(files))


def filter_zip_subset(zip_path, wanted_paths):
    """把整族 zip 收窄成「只要这些文件的字面 + 授权书/说明」。

    因为 /export/folder 不收窄 familyPaths，快照的字重限定只能在产物上做：字体条目按
    文件名白名单保留，非字体条目（OFL.txt / 授权说明 等）一律留下，与「全部导出」一致。
    返回保留的字体条目数；0 表示一条都没对上。
    """
    wanted = {os.path.basename(p).lower() for p in wanted_paths if p}
    temp_path = zip_path + ".subset.tmp"
    kept = 0
    try:
        with zipfile.ZipFile(zip_path) as src:
            with zipfile.ZipFile(temp_path, "w", zipfile.ZIP_DEFLATED) as out:
                for info in src.infolist():
                    if info.is_dir():
                        continue
                    base = os.path.basename(info.filename).lower()
                    ext = os.path.splitext(base)[1]
                    if ext in FONT_EXTS:
                        if base not in wanted:
                            continue
                        kept += 1
                    out.writestr(info, src.read(info.filename))
        os.replace(temp_path, zip_path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass
    return kept


def archive_by_plugin(files, dest):
    """含系统字体时：/export/fonts 复制到临时目录，再由 zipfile 打包。

    返回 (ok, 文件数或错误文案)。
    """
    tmp = tempfile.mkdtemp(prefix="fm-exp-zip-")
    try:
        stage = os.path.join(tmp, "fonts")
        os.makedirs(stage, exist_ok=True)
        status, data = api("POST", "/export/fonts", {"paths": list(files), "destDir": stage},
                           timeout=600)
        if status != 200:
            return False, api_error_text(status, data)
        names = sorted(n for n in os.listdir(stage) if os.path.isfile(os.path.join(stage, n)))
        if not names:
            return False, "导出接口没有产出文件"
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zh:
            for name in names:
                zh.write(os.path.join(stage, name), arcname=name)
        return True, len(names)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def archive_multi_dir(files, dirs, dest):
    """文件散在多个目录：每个目录各打一次，再把几个 zip 合并成一个。

    返回 (ok, 文件数或错误文案)。
    """
    tmp = tempfile.mkdtemp(prefix="fm-exp-zip-")
    try:
        parts = []
        for index, folder in enumerate(dirs):
            subset = [p for p in files if os.path.dirname(p) == folder]
            if not subset:
                continue
            part = os.path.join(tmp, f"part{index}.zip")
            ok, info = archive_by_host(subset[0], part, subset)
            if not ok:
                return False, f"目录「{os.path.basename(folder)}」导出失败：{info}"
            if not os.path.exists(part):
                return False, f"目录「{os.path.basename(folder)}」没有产出 zip"
            parts.append(part)
        if not parts:
            return False, "没有可打包的文件"
        count = 0
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as out:
            for part in parts:
                with zipfile.ZipFile(part) as zh:
                    for info in zh.infolist():
                        if info.is_dir():
                            continue
                        out.writestr(info, zh.read(info.filename))
                        count += 1
        return True, count
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def export_family(request, target_dir, with_system):
    """导出一个字族。返回 dict：status = exported / skipped / failed。

    {"status","family","zip","files","mode","notes","reason"}
    """
    family = request["family"]
    result = {"status": "failed", "family": family, "zip": "", "files": 0,
              "mode": "", "notes": [], "reason": ""}

    faces, error = family_faces(family)
    if error:
        result["reason"] = f"取字体失败：{error}"
        return result

    paths = unique_paths(faces)
    if not paths:
        result["reason"] = "字体库里找不到这个字族的文件"
        return result

    # 快照：按字重收窄；一个都对不上时不静默缩水，按整族导出并标注
    subset = False
    if request.get("styles"):
        matched = unique_paths(match_style_faces(faces, request["styles"]))
        if matched:
            paths = matched
            subset = True
            result["notes"].append(f"按快照字重收窄到 {len(paths)} 个文件")
        else:
            result["notes"].append("字重未匹配，导出整族")

    system_files = [p for p in paths if is_system_path(p)]
    if system_files and not with_system:
        paths = [p for p in paths if not is_system_path(p)]
        if not paths:
            result["status"] = "skipped"
            result["reason"] = "全部是系统字体"
            return result

    base = safe_name(family)
    dest = unique_zip_path(target_dir, base)
    dirs = sorted({os.path.dirname(p) for p in paths})
    has_system = any(is_system_path(p) for p in paths)

    if has_system:
        ok, info = archive_by_plugin(paths, dest)
        mode = "插件打包（含系统字体）"
    elif len(dirs) <= 1:
        ok, info = archive_by_host(paths[0], dest, paths)
        mode = "宿主导出"
    else:
        ok, info = archive_multi_dir(paths, dirs, dest)
        mode = f"宿主导出（{len(dirs)} 个目录合并）"

    if not ok:
        # 失败时别留下半成品 zip
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except Exception:
            pass
        result["reason"] = str(info)
        return result

    # 快照字重限定：/export/folder 打的是整族，产物上再收窄（授权书等非字体条目保留）
    if subset:
        kept = 0
        reason = "快照里点名的字重在本机文件里一个都没对上"
        try:
            kept = filter_zip_subset(dest, paths)
        except Exception as e:
            # 收窄失败要和普通失败路径一样收干净：别把未筛的整族 zip 留在盘上
            reason = f"按字重收窄失败：{e}"
            log(f"收窄失败：{dest}（{e}）")
        if kept <= 0:
            try:
                if os.path.exists(dest):
                    os.remove(dest)
            except Exception:
                pass
            result["reason"] = reason
            return result
        info = kept
        try:
            # 报「zip 里几个条目」而不是只报字体数，和宿主导出那边的 files 口径一致
            with zipfile.ZipFile(dest) as zh:
                info = len([name for name in zh.namelist() if not name.endswith("/")])
        except Exception:
            info = kept
        result["notes"].append("已按字重收窄")

    result["status"] = "exported"
    result["zip"] = dest
    result["files"] = int(info)
    result["mode"] = mode
    return result


def export_sources(sources, root, with_system):
    """把选中的来源全部导出。返回汇总 dict（不含提示框 / 打开目录）。"""
    total = sum(len(source["families"]) for source in sources)
    done = 0
    summary = {"root": root, "exported": [], "skipped": [], "failed": [], "total": total}
    started = time.time()

    # 分组和快照可以同名（本机就有两个「BOOMPAL亚马逊A+，副图」）。同名时给后一个补上
    # 来源类型，免得两个来源的 zip 混进同一个文件夹、还互相加 (2) 序号。
    folder_names = []
    taken = {}
    for source in sources:
        base = safe_name(source["name"])
        key = base.casefold()
        if key in taken:
            base = safe_name(f"{source['name']}（{source['kind']}）")
            key = base.casefold()
            suffix = 2
            while key in taken:
                base = safe_name(f"{source['name']}（{source['kind']} {suffix}）")
                key = base.casefold()
                suffix += 1
        taken[key] = True
        folder_names.append(base)

    for source, folder_name in zip(sources, folder_names):
        target_dir = os.path.join(root, folder_name)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except Exception as e:
            for family in source["families"]:
                done += 1
                summary["failed"].append((family, f"建目录失败：{e}"))
                progress(f"{done}/{total} {family} → 失败", int(done * 100 / max(1, total)), True)
            log(f"建目录失败：{target_dir}（{e}）")
            continue

        log(f"开始导出［{source['kind']}］{source['name']} → {target_dir}（{len(source['families'])} 族）")
        exported_here = 0
        for request in source_requests(source):
            try:
                outcome = export_family(request, target_dir, with_system)
            except Exception:
                outcome = {"status": "failed", "family": request["family"],
                           "reason": "异常：" + traceback.format_exc(limit=2).replace("\n", " | ")[:200],
                           "notes": [], "zip": "", "files": 0, "mode": ""}
            done += 1
            percent = int(done * 100 / max(1, total))
            family = outcome["family"]
            if outcome["status"] == "exported":
                exported_here += 1
                summary["exported"].append(outcome)
                note = ("；" + "；".join(outcome["notes"])) if outcome.get("notes") else ""
                progress(f"{done}/{total} {family} → 已导出{note}", percent, True)
                log(f"导出 {family}：{outcome['files']} 个文件 → {outcome['zip']}（{outcome['mode']}）")
            elif outcome["status"] == "skipped":
                summary["skipped"].append((family, outcome.get("reason") or "已跳过"))
                progress(f"{done}/{total} {family} → 跳过（{outcome.get('reason') or '已跳过'}）",
                         percent, True)
                log(f"跳过 {family}：{outcome.get('reason')}")
            else:
                summary["failed"].append((family, outcome.get("reason") or "未知原因"))
                progress(f"{done}/{total} {family} → 失败", percent, True)
                log(f"失败 {family}：{outcome.get('reason')}")

        # 整个来源一个 zip 都没产出（例如全是系统字体而没勾包含）：别留下空文件夹。
        # 目录非空（里面有以前导出的东西）时 rmdir 会抛 OSError，静默忽略就好。
        if exported_here == 0:
            try:
                os.rmdir(target_dir)
                log(f"这个来源没有产出，已删掉空目录：{target_dir}")
            except OSError:
                pass

    summary["seconds"] = round(time.time() - started, 1)
    progress("完成", 100, False)
    return summary


def summary_text(summary):
    parts = [f"已导出 {len(summary['exported'])} 个字族"]
    plugin_made = sum(1 for item in summary["exported"] if item.get("mode", "").startswith("插件"))
    if plugin_made:
        parts.append(f"其中 {plugin_made} 个由插件打包（含系统字体）")
    if summary["skipped"]:
        reasons = {reason for _, reason in summary["skipped"]}
        detail = "、".join(sorted(reasons)) if reasons else "已跳过"
        parts.append(f"{len(summary['skipped'])} 个跳过（{detail}）")
    if summary["failed"]:
        parts.append(f"{len(summary['failed'])} 个失败")
    return " / ".join(parts)


def failure_text(summary):
    lines = [f"以下字族没能导出（共 {len(summary['failed'])} 个）：", ""]
    for family, reason in summary["failed"][:FAIL_LINES_MAX]:
        lines.append(f"· {family}：{reason}")
    if len(summary["failed"]) > FAIL_LINES_MAX:
        lines.append(f"…还有 {len(summary['failed']) - FAIL_LINES_MAX} 个，详见 activation.log")
    return "\n".join(lines)


def finish_export(summary):
    """收尾：toast 汇总 +（有失败时）原生 MessageBox +（可选）打开目录。"""
    if summary["total"] == 0:
        toast("没有可导出的字族")
        return summary
    text = summary_text(summary)
    toast(f"{text} → {summary['root']}")
    log(f"导出结束：{text}；用时 {summary.get('seconds')} 秒；根目录 {summary['root']}")
    if summary["failed"]:
        ui.message(failure_text(summary), "导出未全部完成", "warning")
    if open_after():
        open_path(summary["root"])
    return summary


# --------------------------------------------------------------------------- 界面流程

def open_path(path):
    """打开一个目录。

    先按插件规范走 POST /system/open；但实测这个接口只肯打开「数据根或字体库」里的路径，
    导出根目录一般在我的文档下，会被 403 拒绝，这时用本机 shell 兜底（等同资源管理器）。
    """
    if not path:
        return False
    if not os.path.isdir(path):
        ui.message(f"目录不存在：\n{path}", "打不开目录", "warning")
        return False
    status, data = api("POST", "/system/open", {"path": path}, timeout=60)
    if status == 200:
        return True
    log(f"/system/open 打不开（{api_error_text(status, data)}），改用本机 shell")
    try:
        os.startfile(path)  # noqa: S606 —— Windows 专用，打开资源管理器
        return True
    except Exception as e:
        ui.message(f"打不开目录：\n{path}\n\n{e}", "打不开目录", "warning")
        return False


def pick_sources(sources, preselect=None, subtitle="勾选要导出的来源，每个来源在根目录下建一个文件夹",
                 mark_ids=()):
    """原生多选列表：勾来源 + 改目录 + 决定要不要系统字体。取消返回 None。

    preselect 传**来源对象本身**而不是名字：分组和快照可以同名，按名字预勾会把同名的
    另一个也勾上（实测踩过：本想导 1 个分组，结果连带 159 族的同名快照一起导了）。

    mark_ids 里的来源会在标签后面加「· 含此字族」（按 id(source) 认，同样为避开同名）。
    """
    items = [{"text": source_label(source, " · 含此字族" if id(source) in mark_ids else ""),
              "checked": source is preselect}
             for source in sources]
    picked = ui.pick(
        MENU_EXPORT,
        subtitle,
        items,
        note="每个来源一个文件夹，每个字族一个 ZIP；同名 ZIP 自动加 (2)、(3)，不会覆盖。",
        ok_text="导出",
        all_text="全选 / 全不选",
        dir_path=export_dir(),
        dir_label="导出到",
        option_text="包含系统字体（不打系统字体包会小很多）",
        option_checked=include_system(),
    )
    if not picked:
        return None
    chosen = [sources[i] for i in picked["selected"] if 0 <= i < len(sources)]
    if not chosen:
        # panel.ps1 已经弹过原生提示框了，这里只记日志
        log("用户没有勾选任何来源")
        return None
    root = picked["dir"] or export_dir()
    with_system = bool(picked["option"])
    # 记住这次勾的「包含系统字体」和选的目录。与默认值相同的键由 prune_patch 过滤，
    # 所以「本来就是默认」的情况下不会往 config.json 里写噪音。
    save_config({"includeSystem": with_system, "exportDir": root})
    return chosen, root, with_system


def source_from_payload(payload):
    """从 context-menu 的 payload 里摸出「用户右键的是哪个分组 / 快照」。

    返回 (kind, name)；摸不到就返回 ("", "")，调用方退回通用流程。
    宿主给上下文的方式可能有好几种（字符串、{name:...} 对象、kind+name 平铺），都试一遍。
    """
    if not isinstance(payload, dict):
        return "", ""

    def pick(keys, kind):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return kind, value.strip()
            if isinstance(value, dict):
                for sub in ("name", "title", "id"):
                    inner = value.get(sub)
                    if isinstance(inner, str) and inner.strip():
                        return kind, inner.strip()
        return "", ""

    kind, name = pick(COLLECTION_KEYS, "分组")
    if name:
        return kind, name
    kind, name = pick(SNAPSHOT_KEYS, "快照")
    if name:
        return kind, name

    # 兜底形态：{ kind: "collection" | "snapshot", name: "…" }
    # （宿主若改成 {source, name} 的形态，这里要补一个 payload.get("source")）
    hint = str(payload.get("kind") or payload.get("target") or "").strip().lower()
    plain = str(payload.get("name") or payload.get("title") or "").strip()
    if plain and hint in ("collection", "group", "分组"):
        return "分组", plain
    if plain and hint in ("snapshot", "快照"):
        return "快照", plain
    return "", ""


def _export_picked(picked):
    """对话框结果 → 真导出 → 记上次目录 → 收尾提示。三个入口共用的尾巴。"""
    if not picked:
        return None
    chosen, root, with_system = picked
    summary = export_sources(chosen, root, with_system)
    save_config({"lastExportRoot": root})
    return finish_export(summary)


def do_one_source(kind, name, family=""):
    """分组 / 快照右键：直接把这个来源预勾上，进同一个导出对话框。"""
    sources, error = load_sources()
    if not sources:
        ui.message(error or "没有可导出的分组或快照。", f"导出{kind}", "warning")
        return None

    target = next((s for s in sources if s["kind"] == kind and s["name"] == name), None)
    if target is None:
        # 名字对但类型不对（例如宿主只给了名字）：放宽一次，别让用户白点
        target = next((s for s in sources if s["name"] == name), None)
    if target is None:
        ui.message(f"没找到{kind}「{name}」，可能已经被改名或删除，请刷新后再试。",
                   f"导出{kind}", "warning")
        return None

    log(f"{kind}右键：{name}（{len(target['families'])} 族）")
    subtitle = f"「{name}」已勾选，可以再勾上别的来源"
    if family and family in target["families"]:
        subtitle = f"「{name}」已勾选（当前字族 {family} 在里面）"
    return _export_picked(pick_sources(sources, preselect=target, subtitle=subtitle))


def do_export_all():
    sources, error = load_sources()
    if not sources:
        ui.message(error or "没有可导出的分组或快照。", MENU_EXPORT, "warning")
        return None
    if error:
        # 例如快照读失败但分组读到了：继续用分组，但记一笔
        log(error)
    log(f"来源：分组 {sum(1 for s in sources if s['kind'] == '分组')} 个，"
        f"快照 {sum(1 for s in sources if s['kind'] == '快照')} 个")
    picked = pick_sources(sources)
    return _export_picked(picked)


def do_family_group(family):
    """字族右键：找出它所在的分组 / 快照，直接进导出对话框。

    2026-12-02 用户反馈：「后面已经有选择的了，这个窗口不需要了吧」—— 原来命中多个来源时
    先弹一个「挑一个来源」的单选窗口，跟下一步的勾选列表功能重复，还多一次点击。
    现在不开那个窗口：含这个字族的来源排到最前并标「· 含此字族」，预勾其中最窄的那个
    （族数最少 = 收窄最精确，通常正是用户当前打开的那个快照），其余来源照常列出可改勾。
    """
    family = (family or "").strip()
    if not family:
        ui.message("没拿到字族名，请对着具体字族再右键一次。", MENU_FAMILY_GROUP, "warning")
        return None
    sources, error = load_sources()
    if not sources:
        ui.message(error or "没有可导出的分组或快照。", MENU_FAMILY_GROUP, "warning")
        return None

    hit_idx = [i for i, s in enumerate(sources) if family in s["families"]]
    if not hit_idx:
        ui.message(f"「{family}」不在任何分组或快照里。", MENU_FAMILY_GROUP, "warning")
        return None

    # 最窄的排第一：族数少 = 用户最可能想要的那个
    hit_idx.sort(key=lambda i: (len(sources[i]["families"]), i))
    chosen = sources[hit_idx[0]]
    hit_ids = {id(sources[i]) for i in hit_idx}
    hit_set = set(hit_idx)
    ordered = [sources[i] for i in hit_idx] + [s for i, s in enumerate(sources) if i not in hit_set]

    if len(hit_idx) == 1:
        subtitle = f"「{family}」只在{chosen['kind']}「{chosen['name']}」里，已勾选，可以再勾上别的来源"
    else:
        subtitle = (f"「{family}」在 {len(hit_idx)} 个来源里，已勾上最窄的「{chosen['name']}」"
                    f"（{len(chosen['families'])} 族），可以改勾别的")
    log(f"「{family}」命中 {len(hit_idx)} 个来源，预勾 {chosen['kind']}「{chosen['name']}」")

    picked = pick_sources(ordered, preselect=chosen, subtitle=subtitle, mark_ids=hit_ids)
    if not picked:
        return None
    chosen, root, with_system = picked
    summary = export_sources(chosen, root, with_system)
    save_config({"lastExportRoot": root})
    return finish_export(summary)


def open_settings():
    values = ui.settings(
        "分组 / 快照导出 ZIP（原生导出）· 设置",
        [
            {"key": "exportDir", "label": "默认导出目录（根目录，来源会在它下面各建一个文件夹）",
             "type": "text", "value": export_dir(), "browse": True},
            {"key": "includeSystem", "label": "包含系统字体（默认不打，包会小很多）",
             "type": "bool", "value": include_system()},
            {"key": "openAfter", "label": "导完打开所在目录",
             "type": "bool", "value": open_after()},
        ],
        note="设置保存在插件目录的 config.json 里，改完立即生效。",
    )
    if not values:
        log("用户取消了设置")
        return None
    patch = {}
    if "exportDir" in values:
        patch["exportDir"] = str(values.get("exportDir") or "").strip()
    for key in ("includeSystem", "openAfter"):
        if key in values:
            patch[key] = bool(values[key])
    changed = prune_patch(patch)
    # 即便一个值都没改也要走 save_config：它会把「改回默认」的键从 config.json 里删掉，
    # 全空时连文件一起清掉；所以这里既能"不写噪音"，也能"真的恢复默认"。
    if save_config(patch):
        if changed:
            log(f"设置已保存：{json.dumps(changed, ensure_ascii=False)}")
            toast(f"设置已保存 · 导出目录：{export_dir()}")
        else:
            log("设置全部等于默认值，config.json 里对应的键已清掉")
            toast("设置均为默认值，config.json 里没有多余配置")
    return None


def open_export_folder():
    root = last_export_root()
    if not os.path.isdir(root):
        ui.message(f"还没有导出过，或目录已被删除：\n{root}", MENU_OPEN, "warning")
        return None
    if open_path(root):
        toast(f"已打开 {root}")
    return None


# --------------------------------------------------------------------------- 入口

def dispatch(menu, family, payload=None):
    menu = (menu or "").strip()
    payload = payload if isinstance(payload, dict) else {}
    kind, name = source_from_payload(payload)
    log(f"收到菜单「{menu}」" + (f"（字族 {family}）" if family else "")
        + (f"（{kind} {name}）" if name else ""))
    if name:
        # 分组 / 快照右键：payload 里带着具体来源，优先按它走
        return do_one_source(kind, name, family)
    if "族字体" in menu or "所在分组" in menu:
        return do_family_group(family)
    if menu.startswith("导出设置") or menu.startswith("设置"):
        return open_settings()
    if menu.startswith("打开上次导出") or menu.startswith("打开导出"):
        return open_export_folder()
    if menu.startswith("导出分组") or menu.startswith("导出快照") or menu.startswith("导出"):
        return do_export_all()
    log(f"未识别的菜单项：{menu}")
    return None


def run_job(fn, *args):
    """每个入口都在线程里跑：对话框开着时 stdin 还能继续收消息。"""
    if not JOB_LOCK.acquire(blocking=False):
        toast("上一个导出还没结束，请稍候")
        return

    def worker():
        try:
            fn(*args)
        except Exception:
            log("任务异常：" + traceback.format_exc(limit=4).replace("\n", " | "))
            toast("导出出错，详见 activation.log")
            progress("失败：导出出错", 0, False)
        finally:
            # 先放锁再收尾：产物已经落盘，用户立刻点下一个入口不该被拦
            JOB_LOCK.release()

    threading.Thread(target=worker, daemon=True).start()


def plugin_version():
    try:
        with open(os.path.join(PLUGIN_DIR, "plugin.json"), encoding="utf-8") as fh:
            return json.load(fh).get("version") or "?"
    except Exception:
        return "?"


def main():
    global API_BASE, API_TOKEN
    log(f"分组 / 快照导出 ZIP v{plugin_version()} 已就绪"
        f"（设置 → 插件 → 本插件那一行右键）")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            log(f"看不懂的消息：{line[:120]}")
            continue

        kind = msg.get("type")
        if kind == "init":
            API_BASE = (msg.get("apiBase") or "").rstrip("/")
            API_TOKEN = msg.get("apiToken") or ""
            log(f"已握手：apiLevel={msg.get('apiLevel')} apiBase={API_BASE}")
            log(f"导出根目录：{export_dir()}（包含系统字体：{'是' if include_system() else '否'}）")
            status, health = api("GET", "/health")
            if status == 200 and isinstance(health, dict):
                log(f"令牌「{health.get('tokenName')}」权限：{health.get('permissions')}")
            else:
                log(f"健康检查失败：{api_error_text(status, health)}")
        elif kind == "invoke":
            payload = msg.get("payload") or {}
            hook = msg.get("hook") or ""
            if hook == "settings":
                run_job(open_settings)
            elif hook == "context-menu":
                family = ""
                if (payload.get("source") or "") != "plugin-row":
                    family = payload.get("family") or ""
                run_job(dispatch, payload.get("menu"), family, payload)
            else:
                log(f"未处理的钩子：{hook}")
        else:
            log(f"未知消息类型：{kind}")


if __name__ == "__main__":
    main()
