"""宿主统一 HTTP 入站：监听端口、按路径路由、调用连接器验签、立即 ACK。

宿主只负责 HTTP 层与路由；具体平台的验签、解密、URL challenge、报文归一化
全部交给各渠道连接器进程完成。当前分支保留四个渠道各自的长连接/回调进程，
宿主通过本机 HTTP 把原始请求转给对应连接器，连接器在本地完成 ACK 与事件处理。
"""
import base64
import http.client
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import logx
import webhook_adapter

MAX_BODY = 2 * 1024 * 1024
ENV_PATH = "/etc/nopass-agent/env"
log = logging.getLogger("nopass.receive")

DEFAULT_ROUTES = {
    "/lark": "feishu",
    "/dingtalk": "dingtalk",
    "/wecom": "wecom",
    "/wechat": "wechat-service",
}

# 连接器脚本 -> 上游监听环境变量。脚本存在才视为该连接器包已安装。
UPSTREAM_CONFIG = {
    "feishu": {
        "script": "feishu_ws_server.py",
        "mode_env": "FEISHU_MODE",
        "host_env": "FEISHU_WEBHOOK_HOST",
        "port_env": "FEISHU_WEBHOOK_PORT",
        "default_port": 9001,
    },
    "dingtalk": {
        "script": "dingtalk_stream_server.py",
        "mode_env": "DINGTALK_MODE",
        "host_env": "DINGTALK_WEBHOOK_HOST",
        "port_env": "DINGTALK_WEBHOOK_PORT",
        "default_port": 9003,
    },
    "wecom": {
        "script": "wecom_aibot_server.py",
        "mode_env": "WECOM_MODE",
        "host_env": "WECOM_WEBHOOK_HOST",
        "port_env": "WECOM_WEBHOOK_PORT",
        "default_port": 9004,
    },
    "wechat-service": {
        "script": "wechat_service_server.py",
        "mode_env": "",
        "host_env": "WECHAT_SERVICE_LISTEN_HOST",
        "port_env": "WECHAT_SERVICE_LISTEN_PORT",
        "default_port": 9002,
    },
}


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
            logx.log_event(
                "service_config", component="receive", result="skipped", reason="connector_missing", path=normalized, level="warning",
                message=f"跳过未安装连接器的入站路由 path={normalized} connector={connector}")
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
        token = logx.bind_headers(self.headers)
        try:
            self._handle_impl()
        finally:
            logx.reset_trace(token)

    def _handle_impl(self):
        parsed = urlparse(self.path)
        path = normalize_path(parsed.path or "/")
        method = self.command.upper()
        incoming_trace = logx.trace_id_from_headers(self.headers)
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
        if method == "POST" and not incoming_trace:
            logx.log_event(
                "inbound_received", channel=connector, method=method,
                path=path, body_bytes=len(raw),
            )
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
            logx.log_event(
                "error", channel=connector, stage="verify_inbound",
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            logx.log_event(
                "inbound_verify", channel=connector, stage="verify", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                message=f"连接器验签失败 connector={connector}: {exc}")
            self._write(500, "connector error")
            return
        headers = {str(k): v for k, v in (result.get("headers") or {}).items()}
        try:
            if result.get("body_b64"):
                body = base64.b64decode(result["body_b64"])
            else:
                body = result.get("body") or ""
        except Exception as exc:
            logx.log_event(
                "error", channel=connector, stage="response_body",
                error_type=logx.error_type(exc), error=logx.safe_error(exc),
            )
            logx.log_event(
                "inbound_verify", channel=connector, stage="response", result="failed", error_type=logx.error_type(exc), error=logx.safe_error(exc), level="error",
                message=f"连接器响应体非法 connector={connector}: {exc}")
            self._write(500, "connector error")
            return
        try:
            self._write(result.get("status", 200), body, headers)
            self.wfile.flush()
        except OSError:
            pass
        for event in result.get("events") or []:
            event_kind = ""
            chat_id_fp = ""
            bot_id_fp = ""
            if isinstance(event, dict):
                event_kind = str(event.get("kind") or "")
                chat_id_fp = logx.fp(event.get("chat_id") or "")
                bot_id_fp = logx.fp(event.get("bot_id") or "")
            try:
                self.server.dispatcher(connector, event)
            except Exception as exc:
                logx.log_event(
                    "error", channel=connector, stage="dispatch",
                    error_type=logx.error_type(exc), error=logx.safe_error(exc),
                )
                logx.log_event(
                    "dispatch_result", channel=connector, event_kind=event_kind,
                    result="invalid_event", reason="dispatch_error",
                    chat_id_fp=chat_id_fp, bot_id_fp=bot_id_fp,
                )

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


def parse_routes(raw=None):
    raw = (raw if raw is not None else os.environ.get("CONNECTOR_ROUTES", "")).strip()
    if not raw:
        return dict(DEFAULT_ROUTES)
    routes = {}
    for item in raw.replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            path, connector = item.split("=", 1)
        elif ":" in item:
            path, connector = item.rsplit(":", 1)
        else:
            continue
        path = path.strip()
        connector = connector.strip()
        if path and connector:
            if not path.startswith("/") and connector.startswith("/"):
                path, connector = connector, path
            if not path.startswith("/"):
                path = "/" + path
            routes[path] = connector
    return routes or dict(DEFAULT_ROUTES)


def _env(key, default=""):
    value = (os.environ.get(key) or "").strip()
    if value:
        return value
    try:
        from dotenv import dotenv_values
        return (dotenv_values(ENV_PATH).get(key) or default).strip()
    except Exception:
        return default


def _mode_enabled(raw, http_values, both_values):
    """传输模式由运维在 env 显式声明；代码不预设默认值，未声明视为未启用回调。"""
    value = (raw or "").strip().lower()
    return value in http_values or value in both_values


def connector_http_enabled(connector):
    spec = UPSTREAM_CONFIG.get(connector)
    if not spec:
        return False
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          spec["script"])
    if not os.path.isfile(script):
        return False
    mode_env = spec["mode_env"]
    if not mode_env:
        return True
    raw = _env(mode_env, "")
    return _mode_enabled(
        raw,
        {"webhook", "callback", "http", "回调"},
        {"both", "dual", "双模式"},
    )


def _upstream_port(spec):
    raw = _env(spec["port_env"], str(spec["default_port"]))
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"{spec['port_env']} 不是合法端口：{raw}")
    if not 1 <= port <= 65535:
        raise ValueError(f"{spec['port_env']} 端口超出范围：{port}")
    return port


def build_upstreams():
    """按已安装且开启 HTTP 入站的连接器生成 本机地址 映射。"""
    upstreams = {}
    for connector, spec in UPSTREAM_CONFIG.items():
        if not connector_http_enabled(connector):
            continue
        host = _env(spec["host_env"], "127.0.0.1") or "127.0.0.1"
        upstreams[connector] = (host, _upstream_port(spec))
    return upstreams


def build_targets():
    """按渠道 MODE 决定接手方式，返回 (本机转发地址, 进程内接手渠道集合)。

    - MODE=webhook 且验签模块已安装：进程内接手，不占用本机端口；
    - MODE=both 或长连接：仍转发给常驻连接器进程；
    - 没有 MODE 语义的渠道（微信服务号）：保持转发，行为不变。
    """
    upstreams = {}
    inline = set()
    for connector, spec in UPSTREAM_CONFIG.items():
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              spec["script"])
        if not os.path.isfile(script):
            continue
        if webhook_adapter.inline_enabled(connector):
            inline.add(connector)
            continue
        if not connector_http_enabled(connector):
            continue
        host = _env(spec["host_env"], "127.0.0.1") or "127.0.0.1"
        upstreams[connector] = (host, _upstream_port(spec))
    return upstreams, inline


class LocalConnectorManager:
    """把统一入口收到的原始请求原样转给本机连接器进程。"""

    def __init__(self, upstreams):
        self.upstreams = dict(upstreams or {})

    def names(self):
        return list(self.upstreams.keys())

    def verify_inbound(self, connector, request):
        host, port = self.upstreams[connector]
        method = str(request.get("method") or "GET").upper()
        path = str(request.get("path") or "/")
        query = request.get("query") or {}
        qs = urlencode(query, doseq=True)
        target = path + (("?" + qs) if qs else "")
        body = base64.b64decode(request.get("body_b64") or "")
        headers = {}
        for key, value in (request.get("headers") or {}).items():
            lower = str(key).lower()
            if lower in {"host", "connection", "proxy-connection",
                         "transfer-encoding", "content-length", "upgrade",
                         "keep-alive", "te", "trailer",
                         logx.TRACE_HEADER.lower()}:
                continue
            headers[str(key)] = str(value)
        headers["Host"] = f"{host}:{port}"
        trace_id = str(request.get("trace_id") or logx.current_trace_id() or "").strip()
        if trace_id:
            headers[logx.TRACE_HEADER] = trace_id
        if method == "POST":
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(host, port, timeout=60)
        try:
            conn.request(method, target, body=body if method == "POST" else None,
                         headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {}
            for key, value in resp.getheaders():
                lower = key.lower()
                if lower in {"server", "date", "content-length",
                             "transfer-encoding", "connection"}:
                    continue
                resp_headers[key] = value
            return {
                "status": resp.status,
                "headers": resp_headers,
                "body_b64": base64.b64encode(data).decode("ascii"),
                "events": [],
            }
        finally:
            conn.close()


class HybridManager:
    """按渠道分流：MODE=webhook 走宿主进程内适配，其余仍转发给常驻连接器进程。

    inline 渠道的验签与事件处理都在本进程完成，连接器不需要常驻；
    转发渠道保持 0.3.0 行为，把原始请求原样交给本机连接器端口。
    """

    def __init__(self, upstreams, inline=None):
        self.forwarder = LocalConnectorManager(upstreams)
        self.inline = set(inline or ())

    def names(self):
        return sorted(set(self.forwarder.names()) | self.inline)

    def target_of(self, connector):
        return "inline" if connector in self.inline else "forward"

    def verify_inbound(self, connector, request):
        if connector in self.inline:
            return webhook_adapter.verify(connector, request)
        return self.forwarder.verify_inbound(connector, request)

    def dispatch(self, connector, event):
        if connector in self.inline:
            webhook_adapter.dispatch(connector, event)


def main():
    try:
        from dotenv import load_dotenv
        load_dotenv(ENV_PATH)
    except Exception:
        pass
    logx.setup()
    host = (os.getenv("NOPASS_RECEIVE_HOST", "127.0.0.1").strip()
            or "127.0.0.1")
    try:
        port = int(os.getenv("NOPASS_RECEIVE_PORT", "9000") or "9000")
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        logx.log_event("service_config", component="receive", result="invalid", reason="port_invalid", level="error",
                       message="NOPASS_RECEIVE_PORT 不是合法端口。")
        return 1
    try:
        upstreams, inline = build_targets()
    except ValueError as exc:
        logx.log_event("service_config", component="receive", result="invalid", reason="upstream_config_invalid", level="error",
                       message=str(exc))
        return 1
    manager = HybridManager(upstreams, inline)
    routes = filter_routes(parse_routes(), manager)
    server = make_server((host, port), manager, manager.dispatch, routes)
    logx.log_event("service_lifecycle", component="receive", transport="http", state="started",
                   message=f"统一 HTTP 入站启动 {host}:{port} routes={routes} "
                           f"inline={sorted(inline)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())