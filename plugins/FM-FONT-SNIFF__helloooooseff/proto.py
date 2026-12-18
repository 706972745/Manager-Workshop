"""stdout 协议层：往主程序写的每一行 JSON 都必须经过这里。

主程序按 ``stdout`` 逐行解析，任何裸 ``print`` 都会让这一行变成坏消息，
所以业务代码一律用 ``log() / toast() / progress() / emit()``，禁止直接 print。
"""

from __future__ import annotations

import json
import sys
import threading

_LOCK = threading.Lock()


def _write(obj: dict) -> None:
    line = json.dumps(obj, ensure_ascii=False)
    with _LOCK:
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:  # 主程序已经关掉了管道，再写也没意义
            pass


def emit(msg_type: str, **fields) -> None:
    """发送一条协议消息。"""
    payload = {"type": msg_type}
    payload.update(fields)
    _write(payload)


def log(message: str) -> None:
    """进 activation.log，前缀由主程序加。"""
    _write({"type": "log", "message": str(message)})


def toast(message: str) -> None:
    """右下角弹一条提示。过长会被主程序截断，所以调用方要自己压缩到一行。"""
    _write({"type": "toast", "message": str(message)})


def progress(text: str, percent: int | None = None, running: bool = True) -> None:
    body = {"type": "progress", "text": str(text), "running": bool(running)}
    if percent is not None:
        body["percent"] = max(0, min(100, int(percent)))
    _write(body)
