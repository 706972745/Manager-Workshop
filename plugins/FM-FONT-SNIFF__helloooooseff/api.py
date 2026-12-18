"""本地 API 客户端。只用标准库，所有调用都有超时。

主程序的错误正文是 ``{"error": "人话"}``，必须把它抠出来重新抛，
上层才能直接把主程序的原话 toast 给用户（而不是一句 "HTTP 403"）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_DEFAULT = 15
TIMEOUT_WRITE = 90


class ApiError(Exception):
    """一次失败的 API 调用。``status == 0`` 表示超时/连接失败。"""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message or ""
        self.body = body or ""

    @property
    def is_timeout(self) -> bool:
        return self.status == 0

    @property
    def is_forbidden(self) -> bool:
        return self.status == 403

    @property
    def is_unauthorized(self) -> bool:
        return self.status == 401

    def __str__(self) -> str:  # pragma: no cover - 仅调试用
        return f"ApiError({self.status}): {self.message}"


_base = ""
_token = ""


def set_api(base: str, token: str) -> None:
    """由 init 消息调用一次。"""
    global _base, _token
    _base = (base or "").rstrip("/")
    _token = token or ""


def configured() -> bool:
    return bool(_base and _token)


def api_base() -> str:
    return _base


def _request(method: str, route: str, body: dict | None, timeout: float) -> dict:
    if not configured():
        raise ApiError(0, "尚未收到 init 消息（apiBase / apiToken 为空）")
    url = _base + route
    data = None
    headers = {"Authorization": f"Bearer {_token}", "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:
            pass
        text = raw.decode("utf-8", "replace")
        message = text
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("error"):
                message = str(parsed["error"])
        except Exception:
            pass
        raise ApiError(exc.code, message, text) from None
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise ApiError(0, f"超时（{timeout:g}s）", "") from None
        raise ApiError(0, f"连不上主程序：{reason}", "") from None
    except TimeoutError:
        raise ApiError(0, f"超时（{timeout:g}s）", "") from None
    except OSError as exc:
        # SSLError / 连接被重置 / 代理拦截都落在这里；
        # 不包成 ApiError 的话上层只会记一句 "自检异常：[SSL] unknown error"
        raise ApiError(0, f"网络异常：{exc}", "") from None

    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"raw": raw.decode("utf-8", "replace")}
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def get(route: str, timeout: float = TIMEOUT_DEFAULT, **params) -> dict:
    if params:
        clean = {k: v for k, v in params.items() if v is not None}
        if clean:
            route = route + ("&" if "?" in route else "?") + urllib.parse.urlencode(clean)
    return _request("GET", route, None, timeout)


def post(route: str, body: dict | None = None, timeout: float = TIMEOUT_WRITE) -> dict:
    return _request("POST", route, body if body is not None else {}, timeout)


# ── 常用端点的薄封装（上层不用记路径） ────────────────────────────────

def health(timeout: float = 8) -> dict:
    return get("/health", timeout=timeout)


def routes(timeout: float = 10) -> dict:
    return get("/routes", timeout=timeout)


def fonts(limit: int = 2000, offset: int = 0, family: str | None = None,
          timeout: float = 30) -> dict:
    return get("/fonts", timeout=timeout, limit=limit, offset=offset, family=family)


def activate(paths: list, timeout: float = TIMEOUT_WRITE) -> dict:
    return post("/fonts/activate", {"paths": list(paths)}, timeout=timeout)


def deactivate(paths: list, timeout: float = TIMEOUT_WRITE) -> dict:
    return post("/fonts/deactivate", {"paths": list(paths)}, timeout=timeout)


def apps_active(timeout: float = 6) -> dict:
    return get("/apps/active", timeout=timeout)


def probe_gate(timeout: float = 8) -> str:
    """探测「重大操作」总开关是否打开。返回 ``open`` / ``blocked`` / ``unknown``。

    只看 ``/health.permissions`` 是不够的：token 带 ``write:fonts`` 时自检会报
    「权限正常」，可主程序还有一道独立的「允许危险操作」总开关，没开照样 403。
    实测就是这么回事——自检 ok，一点确认就被拦。

    探测方式很安全：中间件**先查闸、再解析 body**，所以拿空 ``paths`` 打一次
    激活接口不会启用任何字体，只看它给 403 还是别的：

    - 403 → 闸关着（用户点确认必然失败）
    - 400 / 422 / 200 → 闸开着，只是参数没通过校验
    """
    try:
        post("/fonts/activate", {"paths": []}, timeout=timeout)
    except ApiError as exc:
        if exc.is_forbidden:
            return "blocked"
        if exc.status in (0, 401):
            return "unknown"
        return "open"
    return "open"
