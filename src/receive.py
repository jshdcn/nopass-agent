"""宿主统一 HTTP 入站：监听端口、按路径路由、调用连接器验签、立即 ACK。

宿主只负责 HTTP 层与路由；具体平台的验签、解密、URL challenge、报文归一化
全部通过连接器插件的 verify_inbound 完成。验签结果里的 events 交给宿主
dispatcher 入队异步处理，因此本模块不碰模型、不做 profile 判定。
"""
import base64
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_BODY = 2 * 1024 * 1024
log = logging.getLogger("nopass.receive")


def normalize_path(path):
    """路由路径统一成无尾部斜杠的形式；根路径保留 /。"""
    value = "/" + str(path or "").strip().lstrip("/").rstrip("/")
    return value or "/"


def filter_routes(routes, manager):
    """只保留已安装连接器对应的路由。

    未安装连接器的路径不注册、请求返回 404，避免回调一直打到宿主再报 500
    导致平台无限重试。连接器装卸后重启宿主生效。
    """
    check_installed = hasattr(manager, "names")
    names = set()
    if check_installed:
        try:
            names = set(manager.names())
        except Exception:
            check_installed = False
    active = {}
    for path, connector in (routes or {}).items():
        normalized = normalize_path(path)
        if check_installed and connector not in names:
            log.warning("跳过未安装连接器的入站路由 path=%s connector=%s",
                        normalized, connector)
            continue
        active[normalized] = connector
    return active


class ReceiveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, manager, dispatcher, routes):
        super().__init__(address, ReceiveHandler)
        self.manager = manager
        self.dispatcher = dispatcher
        self.routes = {
            normalize_path(path): connector
            for path, connector in (routes or {}).items()
        }


class ReceiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "nopass-agent/1.0"

    def log_message(self, fmt, *args):
        pass

    def _write(self, status, body=b"", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        headers = headers or {}
        self.send_response(int(status))
        has_type = any(key.lower() == "content-type" for key in headers)
        if not has_type:
            self.send_header("Content-Type", "text/plain; charset=utf-8")
        for key, value in headers.items():
            if isinstance(value, (list, tuple)):
                for item in value:
                    self.send_header(str(key), str(item))
            else:
                self.send_header(str(key), str(value))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command.upper() != "HEAD":
            self.wfile.write(body)

    def _handle(self):
        parsed = urlparse(self.path)
        path = normalize_path(parsed.path or "/")
        method = self.command.upper()
        if path == "/health":
            if method not in ("GET", "HEAD"):
                self._write(405, "method not allowed")
                return
            self._write(200, "ok")
            return
        connector = self.server.routes.get(path)
        if not connector:
            self._write(404, "not found")
            return
        manager = self.server.manager
        if hasattr(manager, "names"):
            try:
                if connector not in set(manager.names()):
                    self._write(404, "not found")
                    return
            except Exception:
                pass
        raw = b""
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                self.close_connection = True
                self._write(400, "bad content-length")
                return
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                self._write(413, "payload too large")
                return
            raw = self.rfile.read(length) if length else b""
        elif method not in ("GET", "POST"):
            self._write(405, "method not allowed")
            return
        request = {
            "method": method,
            "path": path,
            "query": parse_qs(parsed.query, keep_blank_values=True),
            "headers": {str(key).lower(): value for key, value in self.headers.items()},
            "body_b64": base64.b64encode(raw).decode("ascii"),
        }
        try:
            result = manager.verify_inbound(connector, request)
        except Exception as exc:
            log.error("连接器验签失败 connector=%s: %s", connector, exc)
            self._write(500, "connector error")
            return
        headers = {str(k): v for k, v in (result.get("headers") or {}).items()}
        try:
            if result.get("body_b64"):
                body = base64.b64decode(result["body_b64"])
            else:
                body = result.get("body") or ""
        except Exception as exc:
            log.error("连接器响应体非法 connector=%s: %s", connector, exc)
            self._write(500, "connector error")
            return
        try:
            self._write(result.get("status", 200), body, headers)
            self.wfile.flush()
        except OSError:
            pass
        for event in result.get("events") or []:
            try:
                self.server.dispatcher(connector, event)
            except Exception as exc:
                log.error("事件入队失败 connector=%s: %s", connector, exc)

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def do_PATCH(self):
        self._handle()


def make_server(address, manager, dispatcher, routes):
    return ReceiveHTTPServer(address, manager, dispatcher, routes)
