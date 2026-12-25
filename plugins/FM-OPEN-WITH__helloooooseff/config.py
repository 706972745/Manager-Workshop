# -*- coding: utf-8 -*-
"""插件自己的配置：`apps` —— 用哪些软件来打开字体文件。

存在插件目录下的 `config.json`，形状是 `{"apps": [{"name": "…", "exe": "C:\\…\\x.exe"}]}`。

两条硬规则：

1. **读不出来就当空列表**。缺文件 / 坏 JSON / 写了别的形状，一律退回默认，
   绝不让插件因为配置崩掉 —— 崩掉的后果是「右键菜单点了没反应」，一句能查的话都没有。
2. **写失败要抛**。`save()` 让 `OSError` 往上抛，面板才能如实告诉用户「没保存成功」，
   不能装作保存好了。

规范化（去重 / 截断 / 补名字）全部集中在 `normalize_apps()`，读和写都过一遍，
所以磁盘上永远只有规规矩矩的 `apps` 列表。
"""

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

# 最多保存几个软件。面板一次扫描出来的软件可能上百个，全塞进菜单是不现实的：
# 右键「插件 ›」里一行一项，超过一屏就没人看得下去。15 是能忍的上限。
MAX_APPS = 15
# 显示名上限（字符数）。菜单标题是「用 <name> 打开」，name 太长会把菜单撑爆。
MAX_NAME_LEN = 20


def _clean_exe(value):
    """把 exe 路径整理成规范形态（去引号、展开环境变量、转绝对路径）。"""
    raw = str(value or "").strip().strip('"').strip()
    if not raw:
        return ""
    raw = os.path.expandvars(os.path.expanduser(raw))
    try:
        if os.name == "nt" or os.path.isabs(raw):
            return os.path.abspath(raw)
        return os.path.normpath(raw)
    except (OSError, ValueError):
        # 路径里有非法字符时（Windows 下某些字符会触发 ValueError）原样留着，
        # 让面板 / launcher 那一步再报「找不到这个文件」。
        return raw


def _stem(exe):
    """从 exe 路径取一个默认显示名（去掉目录与后缀）。"""
    name = os.path.splitext(os.path.basename(str(exe or "")))[0].strip()
    return name or "软件"


def _unique_name(base, taken):
    """在 taken（小写名集合）里给 base 找一个不冲突的名字，必要时截断再加「 (2)」。"""
    name = str(base or "").strip()[:MAX_NAME_LEN].strip() or "软件"
    if name.lower() not in taken:
        taken.add(name.lower())
        return name
    for n in range(2, 1000):
        suffix = " (%d)" % n
        head = name
        if len(head) + len(suffix) > MAX_NAME_LEN:
            head = head[: max(1, MAX_NAME_LEN - len(suffix))].rstrip()
        cand = (head + suffix).strip()
        if cand.lower() not in taken:
            taken.add(cand.lower())
            return cand
    # 理论上到不了这里（999 个同名）；兜住返回原名，别让调用方拿到 None。
    return name


def normalize_apps(raw_apps):
    """把任意输入整理成合法的 apps 列表。

    - 接受 `[...]` 或 `{"apps": [...]}`，其余一律当空；
    - 每项必须是带 `exe` 的对象，exe 为空 / **后缀不是 `.exe`**（大小写不敏感，
      按去空白去引号后的绝对路径判断）/ 重复（按 normcase 比较）的都丢掉；
    - `name` 缺省取 exe 的基名，重名追加「 (2)」，统一限长 20；
    - 最多 MAX_APPS 条。

    后缀那条与 README（配置位置一节）的承诺一致，也和面板 `/api/inspect-exe`
    的校验同一口径：手改 config.json 塞进一个 `.bat` / `.lnk` / 没有后缀的文件，
    读出来就当没配 —— 启动目标只可能是 `.exe`。
    """
    if isinstance(raw_apps, dict):
        raw_apps = raw_apps.get("apps")
    if not isinstance(raw_apps, list):
        return []

    out = []
    seen_exe = set()
    taken_names = set()
    for item in raw_apps:
        if not isinstance(item, dict):
            continue
        exe = _clean_exe(item.get("exe"))
        if not exe:
            continue
        if not exe.lower().endswith(".exe"):
            continue
        key = os.path.normcase(exe)
        if key in seen_exe:
            continue
        seen_exe.add(key)
        base = str(item.get("name") or "").strip() or _stem(exe)
        out.append({"name": _unique_name(base, taken_names), "exe": exe})
        if len(out) >= MAX_APPS:
            break
    return out


def load():
    """读整份配置，永远返回 `{"apps": [...]}`（带默认值，不抛异常）。"""
    data = None
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        # 文件不存在 / 不是 JSON / 读不动：全部当没有配置
        data = None
    raw = data.get("apps") if isinstance(data, dict) else None
    return {"apps": normalize_apps(raw)}


def list_apps():
    """只取 apps 列表（`load()["apps"]` 的便捷写法）。"""
    return load()["apps"]


def save(apps):
    """把 apps 规范化后原子写入 config.json，返回落盘后的列表。

    写失败抛 `OSError` —— 这一处必须往上抛：面板要告诉用户「没保存成功」，
    不能装作保存成功了。
    """
    normalized = normalize_apps(apps)
    data = {"apps": normalized}
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    # 先写临时文件再替换：写到一半断电也不会留下半个 JSON
    os.replace(tmp, CONFIG_PATH)
    return normalized
