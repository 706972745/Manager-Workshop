"""结果面板与设置页共用的本地回环服务。

一个插件进程只开一个端口，两套页面（结果 / 设置）挂在同一个服务上：
结果页和设置页可以同时开着，token 也只需要管一份。

安全边界**只在这里实现一次**（审的时候只看这个文件）：
- 只绑 ``127.0.0.1``，端口由系统分配，不对外可达；
- 每个进程一个随机 token，放在 URL 里，POST 也必须带（挡同机其它程序乱调）；
- 校验 ``Host`` 头必须是本机该端口（挡 DNS rebinding）；
- 请求体限长，JSON 解析失败一律 400，不带任何异常细节出去；
- 页面用 GET 拿，动作走 POST，各自查表，未注册的路径一律 404。

这里的地址由 :mod:`ui.window` 用系统浏览器开成**独立窗口**（运行时没有 tkinter）。
只有浏览器全部起不来时才退回 ``open-url`` 应用内窗口。
"""

from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from proto import log

MAX_BODY = 256 * 1024

# 服务状态：server 为 None 表示还没起过
STATE: dict = {"server": None, "port": 0, "token": "", "base": ""}
PAGES: dict[str, object] = {}
ROUTES: dict[str, object] = {}
_LOCK = threading.Lock()

BASE_CSS = """
:root{--green:#1F7A34;--yellow:#8A6D00;--red:#B22B2B;--line:#E3E6EA;
      --ink:#1B1F24;--dim:#667085;--bg:#FFFFFF;--soft:#F6F7F9;--blue:#2563EB;}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;font:14px/1.55 "Microsoft YaHei UI","Segoe UI",sans-serif;
     color:var(--ink);background:var(--bg);display:flex;flex-direction:column}
header{flex:0 0 auto;padding:14px 18px 10px;border-bottom:1px solid var(--line)}
h1{margin:0 0 4px;font-size:17px}
.meta{margin:0;color:var(--dim);font-size:12px}
main{flex:1 1 auto;min-height:0;overflow-y:auto;overscroll-behavior:contain}
footer{flex:0 0 auto;position:relative;background:var(--bg);border-top:1px solid var(--line);
       padding:8px 14px;display:flex;gap:6px;align-items:center;flex-wrap:nowrap}
footer button{white-space:nowrap;flex:0 0 auto}
#hint{position:absolute;left:50%;bottom:100%;transform:translateX(-50%);margin-bottom:8px;
      max-width:92%;width:max-content;padding:6px 12px;border-radius:6px;
      background:var(--ink);color:#fff;font-size:12px;line-height:1.5;
      box-shadow:0 2px 10px rgba(0,0,0,.18);display:none;z-index:5}
#hint:not(:empty){display:block}
#hint.bad{background:var(--red);color:#fff}
#hint.good{background:var(--green);color:#fff}
button{font:inherit;font-size:13px;padding:6px 12px;border:1px solid var(--line);
       background:var(--bg);border-radius:6px;cursor:pointer;color:var(--ink)}
button:hover{background:var(--soft)}
button:disabled{opacity:.45;cursor:not-allowed}
button.primary{background:var(--blue);border-color:var(--blue);color:#fff}
button.primary:hover{background:#1D4ED8}
.empty{padding:40px 20px;text-align:center;color:var(--dim)}
"""


def page(path: str, fn) -> None:
    """注册 GET 页面：``fn() -> str``。"""
    PAGES[path] = fn


def route(path: str, fn) -> None:
    """注册 POST 动作：``fn(body: dict) -> dict``。"""
    ROUTES[path] = fn


class _Handler(BaseHTTPRequestHandler):
    server_version = "FMSniff"
    sys_version = ""

    # 默认实现会往 stderr 写访问日志，主程序会当错误收走
    def log_message(self, fmt, *args):  # noqa: A003
        return

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        port = STATE.get("port")
        return host in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _token_ok(self) -> bool:
        query = parse_qs(urlparse(self.path).query)
        token = STATE.get("token") or ""
        given = (query.get("k") or [""])[0]
        return bool(token) and bool(given) and secrets.compare_digest(given, token)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: dict, code: int = 200) -> None:
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _deny(self) -> None:
        self._send(403, b'{"ok":false,"error":"forbidden"}', "application/json; charset=utf-8")

    def do_GET(self):  # noqa: N802
        if not self._host_ok() or not self._token_ok():
            self._deny()
            return
        path = urlparse(self.path).path or "/"
        render = PAGES.get(path)
        if render is None:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        try:
            body = render()
        except Exception as exc:          # 页面渲染失败也不能把服务带崩
            log(f"页面渲染失败 {path}：{type(exc).__name__}: {exc}")
            self._send(500, b"<p>render failed</p>", "text/html; charset=utf-8")
            return
        self._send(200, str(body).encode("utf-8"), "text/html; charset=utf-8")

    def do_POST(self):  # noqa: N802
        if not self._host_ok() or not self._token_ok():
            self._deny()
            return
        path = urlparse(self.path).path.rstrip("/") or "/"
        action = ROUTES.get(path)
        if action is None:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._json({"ok": False, "error": "bad length"}, 400)
            return
        if length > MAX_BODY:
            self._json({"ok": False, "error": "too large"}, 413)
            return
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            self._json({"ok": False, "error": "bad json"}, 400)
            return
        try:
            payload = action(body)
        except Exception as exc:
            log(f"动作失败 {path}：{type(exc).__name__}: {exc}")
            self._json({"ok": False, "error": str(exc) or type(exc).__name__})
            return
        self._json(payload if isinstance(payload, dict) else {"ok": True})


def ensure() -> str:
    """确保服务在跑，返回 ``http://127.0.0.1:端口``（不带 token）。"""
    with _LOCK:
        if STATE.get("server") is not None:
            return str(STATE.get("base") or "")
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        port = int(server.server_address[1])
        STATE.update(server=server, port=port, token=secrets.token_urlsafe(18),
                     base=f"http://127.0.0.1:{port}")
        threading.Thread(target=server.serve_forever, name="web-pages", daemon=True).start()
        return STATE["base"]


def url_for(path: str = "/") -> str:
    base = ensure()
    return f"{base}{path}?k={STATE.get('token') or ''}"


def shutdown() -> None:
    """只给测试和退出用：关掉端口，状态归零。"""
    server = STATE.get("server")
    STATE.update(server=None, port=0, token="", base="")
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
