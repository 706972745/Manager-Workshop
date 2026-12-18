"""界面文案。包名用 ``locales``（复数）而不是 ``locale``，避免和标准库同名冲突。"""

from __future__ import annotations

import json
import os

_DIR = os.path.dirname(os.path.abspath(__file__))
LOCALES = ("zh-CN", "en")
FALLBACK = "zh-CN"

_tables: dict[str, dict] = {}
_current: str = FALLBACK


def _table(name: str) -> dict:
    if name in _tables:
        return _tables[name]
    path = os.path.join(_DIR, f"{name}.json")
    data = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = {}
    _tables[name] = data if isinstance(data, dict) else {}
    return _tables[name]


def _system_locale() -> str:
    """``auto`` 的解析顺序。

    Windows 上**先看系统 UI 语言**再看环境变量：``LANG`` 是 Unix 习惯，
    Windows 程序（包括主程序）都不看它，可用户机器上只要装过 Git Bash 之类
    就可能带着 ``LANG=en_US.UTF-8``，那会让中文系统里弹出英文提示。
    """
    if os.name == "nt":
        try:
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return "zh-CN" if (lang_id & 0x3FF) == 0x04 else "en"
        except Exception:
            pass
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(key) or ""
        if value.lower().startswith("zh"):
            return "zh-CN"
        if value.lower().startswith("en"):
            return "en"
    return FALLBACK


def set_locale(value: str | None) -> str:
    """``auto`` / ``zh-CN`` / ``en``。返回最终生效的语言。"""
    global _current
    if not value or value == "auto":
        _current = _system_locale()
    elif value in LOCALES:
        _current = value
    else:
        _current = FALLBACK
    if _current not in LOCALES:
        _current = FALLBACK
    return _current


def current() -> str:
    return _current


def t(key: str, **kwargs) -> str:
    """取文案。找不到就退回中文，再找不到返回键名（便于发现漏翻）。"""
    text = _table(_current).get(key)
    if text is None:
        text = _table(FALLBACK).get(key)
    if text is None:
        text = key
    if kwargs:
        try:
            text = str(text).format(**kwargs)
        except (KeyError, IndexError, ValueError):
            pass
    return str(text)


def keys(name: str = FALLBACK) -> set:
    return set(_table(name).keys())
