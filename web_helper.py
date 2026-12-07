"""Loopback HTTP interface for the native Tuya helper."""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

from lamp import Lamp, PanelError


ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
POST_ROUTES = {
    "/api/connect", "/api/disconnect", "/api/key", "/api/forget", "/api/send", "/api/close-panel",
}


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True


def build_handler(runtime):
    class Handler(BaseHTTPRequestHandler):
        timeout = 8

        def log_message(self, *_):
            pass

        def reply(self, status, content_type, body):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; "
                             "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

        def json_reply(self, status, value):
            self.reply(status, "application/json; charset=utf-8", json.dumps(value, ensure_ascii=False).encode("utf-8"))

        def valid_host(self):
            return self.headers.get("Host") == runtime.authority

        def authorized(self):
            origin = self.headers.get("Origin")
            expected = ("Bearer " + runtime.token).encode("ascii")
            supplied = self.headers.get("Authorization", "").encode("latin-1")
            return (self.valid_host() and origin in (None, runtime.origin)
                    and secrets.compare_digest(supplied, expected))

        def do_GET(self):
            if not self.valid_host():
                self.json_reply(403, {"error": "Доступ к локальной панели отклонён."})
                return
            if self.path == "/api/status":
                self.run_api()
                return
            target = ASSETS.get(self.path)
            if target is None:
                self.json_reply(404, {"error": "Страница не найдена."})
                return
            filename, content_type = target
            try:
                data = (ROOT / "assets" / filename).read_bytes()
            except OSError:
                self.json_reply(404, {"error": "Файл панели не найден."})
                return
            self.reply(200, content_type, data)

        def do_POST(self):
            self.run_api()

        def read_body(self):
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                raise ValueError
            raw_size = self.headers.get("Content-Length", "")
            if not raw_size.isascii() or not raw_size.isdecimal() or len(raw_size) > 3:
                raise ValueError
            length = int(raw_size)
            if not 2 <= length <= 512:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
            return body

        def run_api(self):
            try:
                body = self.read_body() if self.command == "POST" else {}
            except (ValueError, UnicodeError, TimeoutError, ConnectionError):
                self.json_reply(400, {"error": "Неверные данные запроса."})
                return
            if not self.authorized():
                self.json_reply(403, {"error": "Откройте панель из окна Python-помощника."})
                return
            if self.command == "POST" and self.path not in POST_ROUTES:
                self.json_reply(404, {"error": "Неизвестное действие панели."})
                return
            if runtime.stopping:
                self.json_reply(503, {"error": "Помощник завершает работу."})
                return
            future = asyncio.run_coroutine_threadsafe(runtime.dispatch(self.path, body), runtime.loop)
            try:
                snapshot = future.result(timeout=22)
            except PanelError as error:
                self.json_reply(409, {"error": str(error)})
            except TimeoutError:
                self.json_reply(504, {"error": "ASUS не ответил вовремя."})
            except Exception:
                self.json_reply(503, {"error": "Не удалось выполнить операцию с ASUS. Проверьте подключение адаптера."})
            else:
                self.json_reply(200, snapshot)

    return Handler


class Runtime:
    def __init__(self, state_path, radio=None):
        self.lamp = Lamp(state_path, radio)
        self.token = secrets.token_hex(32)
        self.stopping = False
        self.loop = asyncio.new_event_loop()
        try:
            self.http = LocalServer(("127.0.0.1", 0), build_handler(self))
        except OSError:
            self.loop.close()
            raise
        self.authority = f"127.0.0.1:{self.http.server_port}"
        self.origin = "http://" + self.authority
        self.loop_thread = threading.Thread(target=self.loop.run_forever, name="tuya-loop")
        self.http_thread = threading.Thread(target=self.http.serve_forever, name="tuya-http")

    @property
    def bootstrap_url(self):
        fragment = urlencode({"port": self.http.server_port, "token": self.token})
        return (ROOT / "bootstrap.html").as_uri() + "#" + fragment

    def start(self):
        self.loop_thread.start()
        self.http_thread.start()

    async def dispatch(self, path, body):
        lamp = self.lamp
        if path == "/api/connect":
            await lamp.connect(body.get("seed"))
        elif path == "/api/disconnect":
            await lamp.disconnect()
        elif path == "/api/key":
            await lamp.unlock(body.pop("key", None))
        elif path == "/api/forget":
            await lamp.forget()
        elif path == "/api/send":
            lamp.enqueue(body.get("kind"), body.get("percent"))
        elif path == "/api/close-panel":
            await lamp.close_panel()
        return lamp.status()

    def close(self):
        self.stopping = True
        self.http.shutdown()
        self.http.server_close()
        self.http_thread.join()
        try:
            asyncio.run_coroutine_threadsafe(self.lamp.shutdown(), self.loop).result(timeout=18)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.loop_thread.join()
            self.loop.close()
