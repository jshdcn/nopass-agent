"""MCP Client（协议版本2026-07-28）。

本模块按2026-07-28版的stateless模型实现：
  - 不再发送initialize/initialized，不保存session
  - 每个请求在params._meta里携带protocolVersion、clientInfo、clientCapabilities
  - 先调用server/discover确认服务端支持2026-07-28及工具能力
  - 支持stdio与streamable-http两种传输，sse属于旧版兼容，不在本版实现
  - tools/list支持分页、工具定义校验、x-mcp-header参数透传
  - tools/call支持JSON与SSE响应、isError、超时、402与协议错误
  - 插件MCP工具可注入ToolRegistry，函数名做服务前缀消歧

运行时不支持旧版initialize握手，也不实现input_required（MRTR）。
"""
import base64
import hashlib
import json
import logging
import queue
import re
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from agent_plugins import expanded_mcp_server

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2026-07-28"
CLIENT_INFO = {"name": "nopass-agent", "version": "0.2.0"}
CLIENT_CAPABILITIES = {}

MCP_META_VERSION = "io.modelcontextprotocol/protocolVersion"
MCP_META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
MCP_META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
MCP_META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

# JSON-RPC错误码（2026-07-28）
ERR_HEADER_MISMATCH = -32020
ERR_MISSING_CLIENT_CAPABILITY = -32021
ERR_UNSUPPORTED_PROTOCOL_VERSION = -32022

_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_SAFE_HEADER_CHARS = frozenset(
    [chr(i) for i in range(0x21, 0x7F)] + [" ", "\t"])
_BASE64_SENTINEL_PREFIX = "=?base64?"
_BASE64_SENTINEL_SUFFIX = "?="
_INT_SAFE_MIN = -(2 ** 53) + 1
_INT_SAFE_MAX = 2 ** 53 - 1
_MAX_LIST_PAGES = 100


class MCPError(Exception):
    """MCP客户端异常基类。"""


class MCPTransportError(MCPError):
    """传输层错误：进程、网络、报文格式异常。"""


class MCPTimeoutError(MCPTransportError):
    """请求超时。"""


class MCPProtocolError(MCPError):
    """JSON-RPC协议错误。"""

    def __init__(self, code, message, data=None, http_status=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.http_status = http_status

    def __str__(self):
        text = f"MCP错误 {self.code}：{self.message}"
        if self.code == ERR_UNSUPPORTED_PROTOCOL_VERSION and isinstance(
                self.data, dict):
            supported = self.data.get("supported")
            if isinstance(supported, list) and supported:
                text += f"（服务端支持版本：{', '.join(map(str, supported))}）"
        return text


class MCPUnsupported(MCPError):
    """服务端不支持本客户端实现的协议版本或传输。"""


class MCPPaymentRequired(MCPError):
    """HTTP 402：服务要求付费。"""


class MCPToolError(MCPError):
    """工具调用失败或工具定义无效。"""


class MCPToolDefinitionError(MCPToolError):
    """单条tools/list工具定义无效。"""


@dataclass(frozen=True)
class HeaderParam:
    path: tuple
    name: str
    value_type: str


@dataclass
class MCPTool:
    name: str
    description: str
    input_schema: dict
    raw: dict
    headers: list = field(default_factory=list)


def _meta():
    return {
        MCP_META_VERSION: PROTOCOL_VERSION,
        MCP_META_CLIENT_INFO: dict(CLIENT_INFO),
        MCP_META_CLIENT_CAPS: dict(CLIENT_CAPABILITIES),
    }


def encode_mcp_header_value(value):
    """按规范把值编码成安全的HTTP头值；必要时使用Base64哨兵格式。"""
    if not isinstance(value, str):
        value = str(value)
    needs_base64 = False
    if value.startswith(_BASE64_SENTINEL_PREFIX) and value.endswith(
            _BASE64_SENTINEL_SUFFIX):
        needs_base64 = True
    if value != value.strip():
        needs_base64 = True
    if any(ch not in _SAFE_HEADER_CHARS for ch in value):
        needs_base64 = True
    if not needs_base64:
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"{_BASE64_SENTINEL_PREFIX}{encoded}{_BASE64_SENTINEL_SUFFIX}"


def _set_header(headers, name, value):
    """大小写不敏感地设置HTTP头，避免配置里已有同名头造成重复。"""
    lower = name.lower()
    for key in [k for k in headers if k.lower() == lower]:
        del headers[key]
    headers[name] = value


def _protocol_error_from_response(obj, http_status=None):
    error = obj.get("error")
    if not isinstance(error, dict):
        return MCPTransportError("JSON-RPC响应缺少error对象")
    code = error.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        code = -32603
    message = error.get("message")
    if not isinstance(message, str):
        message = str(message or "未知错误")
    return MCPProtocolError(code, message, error.get("data"), http_status)


def _check_response(message, request_id):
    if not isinstance(message, dict):
        raise MCPTransportError("MCP响应必须是JSON对象")
    if message.get("jsonrpc") != "2.0":
        raise MCPTransportError("MCP响应的jsonrpc字段不是2.0")
    if message.get("id") != request_id:
        raise MCPTransportError(
            f"MCP响应id不匹配：期望{request_id!r}，收到{message.get('id')!r}")
    if "error" in message:
        raise _protocol_error_from_response(message)
    result = message.get("result")
    if not isinstance(result, dict):
        raise MCPTransportError("MCP响应缺少result对象")
    result_type = result.get("resultType", "complete")
    if result_type not in ("complete", "input_required"):
        raise MCPTransportError(f"无法识别的MCP resultType：{result_type!r}")
    return result


def _validate_schema_headers(schema):
    """校验inputSchema里的x-mcp-header并返回HeaderParam列表。"""
    headers = []
    seen = set()
    errors = []

    def walk(node, path, reachable):
        if not isinstance(node, dict):
            return
        if "x-mcp-header" in node:
            header_name = node.get("x-mcp-header")
            if not reachable or not path:
                errors.append("x-mcp-header只能标注在经properties静态可达的属性上")
            elif not isinstance(header_name, str) or not header_name:
                errors.append("x-mcp-header必须是非空字符串")
            elif not _HEADER_NAME_RE.fullmatch(header_name):
                errors.append(f"x-mcp-header不是合法HTTP字段名：{header_name!r}")
            else:
                if header_name.lower() in seen:
                    errors.append(f"x-mcp-header大小写不敏感重复：{header_name}")
                seen.add(header_name.lower())
                value_type = node.get("type")
                if value_type not in ("string", "integer", "boolean"):
                    errors.append(
                        f"x-mcp-header只能用于string/integer/boolean，当前为{value_type!r}")
                else:
                    headers.append(HeaderParam(path, header_name, value_type))
        props = node.get("properties")
        if isinstance(props, dict):
            for key, value in props.items():
                walk(value, path + (str(key),), reachable)
        for key, value in node.items():
            if key == "properties":
                continue
            if isinstance(value, dict):
                walk(value, path, False)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        walk(item, path, False)

    walk(schema, (), True)
    if errors:
        raise MCPToolDefinitionError("；".join(errors))
    return headers


def validate_tool_definition(tool, validate_headers=False):
    """校验单条MCP工具定义；失败抛MCPToolDefinitionError。"""
    if not isinstance(tool, dict):
        raise MCPToolDefinitionError("工具定义必须是对象")
    name = tool.get("name")
    if not isinstance(name, str) or not name:
        raise MCPToolDefinitionError("工具name必须是非空字符串")
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        raise MCPToolDefinitionError(f"工具{name}的inputSchema必须是JSON Schema对象")
    description = tool.get("description", "")
    if description is None:
        description = ""
    if not isinstance(description, str):
        raise MCPToolDefinitionError(f"工具{name}的description必须是字符串")
    headers = []
    if validate_headers:
        headers = _validate_schema_headers(schema)
    return MCPTool(
        name=name,
        description=description,
        input_schema=dict(schema),
        raw=dict(tool),
        headers=headers,
    )


def _extract_path(arguments, path):
    current = arguments
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return None, False
        current = current[key]
    return current, True


def _header_value(value, value_type, param):
    if value_type == "boolean":
        if not isinstance(value, bool):
            raise MCPToolError(
                f"参数{'.'.join(param.path)}应为boolean，实际为{type(value).__name__}")
        return "true" if value else "false"
    if value_type == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            raise MCPToolError(
                f"参数{'.'.join(param.path)}应为integer，实际为{type(value).__name__}")
        if value < _INT_SAFE_MIN or value > _INT_SAFE_MAX:
            raise MCPToolError(
                f"参数{'.'.join(param.path)}超出安全整数范围")
        return str(value)
    if not isinstance(value, str):
        raise MCPToolError(
            f"参数{'.'.join(param.path)}应为string，实际为{type(value).__name__}")
    return value


def _build_header_params(tool, arguments):
    headers = {}
    for param in tool.headers:
        value, present = _extract_path(arguments, param.path)
        if not present or value is None:
            continue
        raw = _header_value(value, param.value_type, param)
        headers[f"Mcp-Param-{param.name}"] = raw
    return headers


class StdioTransport:
    """stdio传输：换行分隔JSON-RPC，客户端拉起并管理子进程。"""
    kind = "stdio"

    def __init__(self, command, args=None, env=None, cwd=None):
        self.command = command
        self.args = list(args or [])
        self.env = env
        self.cwd = cwd
        self._proc = None
        self._reader = None
        self._reader_proc = None
        self._pending = {}
        self._eof_error = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._closed = False
        self._start()

    def _start(self):
        try:
            self._proc = subprocess.Popen(
                [self.command] + self.args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.cwd,
                env=self.env,
                bufsize=0,
            )
        except OSError as exc:
            self._proc = None
            raise MCPTransportError(f"启动MCP stdio服务失败：{exc}")
        self._eof_error = None
        self._reader_proc = self._proc
        self._reader = threading.Thread(
            target=self._reader_loop, args=(self._proc,),
            name="mcp-stdio-reader", daemon=True)
        self._reader.start()

    def _reader_loop(self, proc):
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    logger.warning("忽略MCP stdio服务输出的非法JSON行：%.200s", line)
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and ("result" in message or "error" in message):
                    with self._state_lock:
                        target = self._pending.get(message.get("id"))
                    if target is not None:
                        try:
                            target.put_nowait(message)
                        except queue.Full:
                            pass
                # 通知和被禁止的server->client请求在此忽略
        except Exception as exc:
            logger.debug("MCP stdio读取线程异常：%s", exc)
            error = f"MCP stdio服务读取失败：{exc}"
        else:
            error = "MCP stdio服务已关闭输出"
        with self._state_lock:
            if self._reader_proc is not proc:
                return
            self._eof_error = error
            pending = list(self._pending.items())
            self._pending.clear()
        for _, target in pending:
            try:
                target.put_nowait({"__mcp_error__": error})
            except queue.Full:
                pass

    def _write(self, message):
        data = (json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                + "\n").encode("utf-8")
        with self._write_lock:
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                raise MCPTransportError("MCP stdio服务进程未运行")
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise MCPTransportError(f"写入MCP stdio服务失败：{exc}")

    def request(self, message, timeout, extra_headers=None):
        with self._state_lock:
            if self._closed:
                raise MCPTransportError("MCP stdio传输已关闭")
            proc = self._proc
            if proc is None or proc.poll() is not None:
                self.close()
                self._closed = False
                self._start()
            request_id = message.get("id")
            waiter = queue.Queue(maxsize=1)
            self._pending[request_id] = waiter
        try:
            self._write(message)
            try:
                response = waiter.get(timeout=timeout)
            except queue.Empty:
                with self._state_lock:
                    self._pending.pop(request_id, None)
                self.notify({
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": request_id, "reason": "timeout"},
                })
                raise MCPTimeoutError(f"MCP请求超时：{message.get('method')}")
        except Exception:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise
        if isinstance(response, dict) and response.get("__mcp_error__"):
            raise MCPTransportError(response["__mcp_error__"])
        return response

    def notify(self, message):
        try:
            self._write(message)
        except MCPTransportError:
            logger.debug("MCP stdio通知发送失败")

    def restart(self):
        with self._state_lock:
            if self._closed:
                raise MCPTransportError("MCP stdio传输已关闭")
            self.close()
            self._closed = False
            self._start()

    def close(self):
        with self._state_lock:
            self._closed = True
            proc = self._proc
            self._proc = None
            self._reader_proc = None
            pending = list(self._pending.values())
            self._pending.clear()
            self._eof_error = "MCP stdio传输已关闭"
        for waiter in pending:
            try:
                waiter.put_nowait({"__mcp_error__": "MCP stdio传输已关闭"})
            except queue.Full:
                pass
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
            except OSError:
                pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except OSError:
            pass


class StreamableHTTPTransport:
    """Streamable HTTP传输：每个请求独立POST，响应可为JSON或请求级SSE。"""
    kind = "streamable-http"

    def __init__(self, url, headers=None, protocol_version=PROTOCOL_VERSION):
        self.url = url
        self.headers = dict(headers or {})
        self.protocol_version = protocol_version

    def _headers(self, message, extra_headers=None):
        headers = dict(self.headers)
        method = message.get("method")
        params = message.get("params") or {}
        _set_header(headers, "Content-Type", "application/json")
        _set_header(headers, "Accept", "application/json, text/event-stream")
        _set_header(headers, "MCP-Protocol-Version", self.protocol_version)
        _set_header(headers, "Mcp-Method", str(method or ""))
        name = params.get("name") if isinstance(params, dict) else None
        if name is None and isinstance(params, dict):
            name = params.get("uri")
        if name is not None:
            _set_header(headers, "Mcp-Name",
                        encode_mcp_header_value(str(name)))
        for key, value in (extra_headers or {}).items():
            _set_header(headers, key,
                        encode_mcp_header_value(str(value)))
        return headers

    def _post(self, message, timeout, extra_headers=None):
        body = json.dumps(message, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=body,
            headers=self._headers(message, extra_headers),
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=timeout)

    def _parse_sse(self, response, request_id):
        data_lines = []
        found = None

        def dispatch():
            nonlocal found
            if not data_lines or found is not None:
                data_lines.clear()
                return
            raw = "\n".join(data_lines)
            data_lines.clear()
            try:
                message = json.loads(raw)
            except ValueError:
                logger.warning("忽略MCP SSE里的非法JSON事件：%.200s", raw)
                return
            if not isinstance(message, dict):
                return
            if message.get("id") == request_id and (
                    "result" in message or "error" in message):
                found = message

        for raw_line in response:
            line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                dispatch()
                if found is not None:
                    return found
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            # event/id/retry等字段对本客户端无用
        dispatch()
        if found is None:
            raise MCPTransportError("MCP SSE流已结束但未收到对应响应")
        return found

    def request(self, message, timeout, extra_headers=None):
        request_id = message.get("id")
        try:
            response = self._post(message, timeout, extra_headers)
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw_body = exc.read().decode("utf-8", "replace")
            except Exception:
                raw_body = ""
            if status == 402:
                raise MCPPaymentRequired(
                    "MCP服务返回402：需要付费，当前账户无法调用")
            parsed = None
            if raw_body:
                try:
                    parsed = json.loads(raw_body)
                except ValueError:
                    parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                raise _protocol_error_from_response(parsed, http_status=status)
            detail = raw_body.strip().replace("\n", " ")[:300]
            raise MCPTransportError(
                f"MCP HTTP请求失败：HTTP {status}" +
                (f"：{detail}" if detail else ""))
        except MCPError:
            raise
        except TimeoutError:
            raise MCPTimeoutError(f"MCP请求超时：{message.get('method')}")
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise MCPTimeoutError(f"MCP请求超时：{message.get('method')}")
            raise MCPTransportError(f"MCP HTTP连接失败：{exc}")
        except OSError as exc:
            raise MCPTransportError(f"MCP HTTP请求失败：{exc}")

        try:
            content_type = (response.headers.get_content_type() or "").lower()
            if content_type == "application/json":
                raw = response.read()
                try:
                    parsed = json.loads(raw.decode("utf-8", "replace"))
                except ValueError as exc:
                    raise MCPTransportError(f"MCP响应不是合法JSON：{exc}")
                if not isinstance(parsed, dict):
                    raise MCPTransportError("MCP JSON响应必须是对象")
                return parsed
            if content_type == "text/event-stream":
                return self._parse_sse(response, request_id)
            raw = response.read(300)
            raise MCPTransportError(
                f"MCP响应Content-Type不受支持：{content_type!r} {raw!r}")
        finally:
            response.close()

    def notify(self, message):
        timeout = 10
        try:
            with self._post(message, timeout) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            raise MCPTransportError(f"MCP HTTP通知失败：HTTP {exc.code}")
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise MCPTransportError(f"MCP HTTP通知失败：{exc}")

    def close(self):
        return None


class MCPClient:
    """单个MCP服务端连接；一个实例对应一个server配置。"""

    def __init__(self, config, server_name="mcp", timeout=25,
                 protocol_version=PROTOCOL_VERSION, transport=None):
        self.config = dict(config or {})
        self.server_name = server_name
        self.timeout = timeout
        self.protocol_version = protocol_version
        self._request_id = 0
        self._lock = threading.RLock()
        self.connected = False
        self.capabilities = {}
        self.server_info = {}
        self.instructions = ""
        self.tools = {}
        self.issues = []

        if transport is not None:
            self.transport = transport
        else:
            transport_type = self.config.get("type")
            if transport_type == "stdio":
                command = self.config.get("command")
                if not isinstance(command, str) or not command:
                    raise MCPUnsupported("MCP stdio配置缺少command")
                from agent_plugins import plugin_subprocess_env
                import os
                env = None
                root = self.config.get("plugin_root")
                data_dir = self.config.get("plugin_data")
                if root is not None and data_dir is not None:
                    env = plugin_subprocess_env(
                        root, data_dir, self.config.get("env"))
                elif isinstance(self.config.get("env"), dict):
                    env = dict(os.environ)
                    env.update({str(k): str(v) for k, v in self.config["env"].items()})
                self.transport = StdioTransport(
                    command, self.config.get("args"),
                    env=env, cwd=self.config.get("cwd"))
            elif transport_type == "streamable-http":
                url = self.config.get("url")
                if not isinstance(url, str) or not url:
                    raise MCPUnsupported("MCP streamable-http配置缺少url")
                self.transport = StreamableHTTPTransport(
                    url, self.config.get("headers"),
                    protocol_version=protocol_version)
            else:
                raise MCPUnsupported(
                    f"MCP传输类型不受2026-07-28客户端支持：{transport_type!r}")

    def _next_id(self):
        with self._lock:
            self._request_id += 1
            return self._request_id

    def _request(self, method, params=None, timeout=None, extra_headers=None):
        request_id = self._next_id()
        body_params = dict(params or {})
        body_params["_meta"] = _meta()
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": body_params,
        }
        with self._lock:
            response = self.transport.request(
                message, self.timeout if timeout is None else timeout,
                extra_headers=extra_headers)
        return _check_response(response, request_id)

    def connect(self):
        """调用server/discover确认现代协议版本与能力，不走initialize握手。"""
        result = self._request("server/discover")
        if result.get("resultType", "complete") != "complete":
            raise MCPTransportError("server/discover返回了非complete结果")
        supported = result.get("supportedVersions")
        if not isinstance(supported, list):
            supported = []
        if self.protocol_version not in supported:
            raise MCPUnsupported(
                f"MCP服务端不支持协议{self.protocol_version}："
                f"{self.server_name}，supportedVersions={supported}")
        capabilities = result.get("capabilities")
        self.capabilities = capabilities if isinstance(capabilities, dict) else {}
        meta = result.get("_meta")
        if isinstance(meta, dict):
            info = meta.get(MCP_META_SERVER_INFO)
            if isinstance(info, dict):
                self.server_info = dict(info)
        instructions = result.get("instructions")
        self.instructions = instructions if isinstance(instructions, str) else ""
        self.connected = True
        return self

    def list_tools(self, timeout=None):
        """分页拉取tools/list，按传输校验工具定义并隔离坏定义。"""
        if not self.connected:
            self.connect()
        if "tools" not in self.capabilities:
            self.tools = {}
            return []
        raw_tools = []
        cursor = None
        seen_cursors = set()
        for _ in range(_MAX_LIST_PAGES):
            params = {}
            if cursor:
                params["cursor"] = cursor
            result = self._request("tools/list", params, timeout=timeout)
            if result.get("resultType", "complete") != "complete":
                raise MCPTransportError("tools/list返回了非complete结果")
            page = result.get("tools")
            if not isinstance(page, list):
                raise MCPTransportError("tools/list响应的tools必须是数组")
            raw_tools.extend(page)
            next_cursor = result.get("nextCursor")
            if not next_cursor:
                break
            if not isinstance(next_cursor, str):
                raise MCPTransportError("tools/list的nextCursor必须是字符串")
            if next_cursor in seen_cursors:
                raise MCPTransportError("tools/list分页出现重复cursor")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise MCPTransportError("tools/list分页超过上限")

        validate_headers = self.transport.kind == "streamable-http"
        tools = {}
        self.issues = []
        for raw in raw_tools:
            try:
                tool = validate_tool_definition(
                    raw, validate_headers=validate_headers)
            except MCPToolDefinitionError as exc:
                name = ""
                if isinstance(raw, dict):
                    name = str(raw.get("name") or "")
                msg = f"{self.server_name}跳过无效工具{name or '<未知>'}：{exc}"
                logger.warning(msg)
                self.issues.append(msg)
                continue
            if tool.name in tools:
                msg = f"{self.server_name}跳过重复工具名：{tool.name}"
                logger.warning(msg)
                self.issues.append(msg)
                continue
            tools[tool.name] = tool
        self.tools = tools
        return list(tools.values())

    def call_tool(self, name, arguments=None, timeout=None):
        """调用一个MCP工具并转成可回喂模型的文本。"""
        if not self.connected:
            self.connect()
        if name not in self.tools:
            if not self.tools:
                self.list_tools(timeout=timeout)
            if name not in self.tools:
                raise MCPToolError(f"MCP工具不存在：{self.server_name}/{name}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise MCPToolError("MCP工具arguments必须是对象")

        def send(tool):
            extra = None
            if self.transport.kind == "streamable-http":
                extra = _build_header_params(tool, arguments)
            result = self._request(
                "tools/call",
                {"name": name, "arguments": arguments},
                timeout=timeout,
                extra_headers=extra,
            )
            return _format_tool_result(result)

        tool = self.tools[name]
        try:
            return send(tool)
        except MCPProtocolError as exc:
            if exc.code == ERR_HEADER_MISMATCH and (
                    self.transport.kind == "streamable-http"):
                # 规范要求HeaderMismatch后刷新tools/list再重试一次
                self.list_tools(timeout=timeout)
                if name not in self.tools:
                    raise MCPToolError(f"MCP工具已不存在：{self.server_name}/{name}")
                return send(self.tools[name])
            raise

    def call_tool_raw(self, name, arguments=None, timeout=None):
        """调用MCP工具并返回结构化结果；供宿主内部连接器直接使用。"""
        if not self.connected:
            self.connect()
        if name not in self.tools:
            if not self.tools:
                self.list_tools(timeout=timeout)
            if name not in self.tools:
                raise MCPToolError(f"MCP工具不存在：{self.server_name}/{name}")
        arguments = {} if arguments is None else arguments
        if not isinstance(arguments, dict):
            raise MCPToolError("MCP工具arguments必须是对象")
        result = self._request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        if result.get("resultType", "complete") != "complete":
            raise MCPTransportError(
                f"无法识别的MCP resultType：{result.get('resultType')!r}")
        if result.get("isError"):
            text = ""
            content = result.get("content")
            if isinstance(content, list):
                text = "\n".join(_format_content_item(item) for item in content)
            raise MCPToolError(text or f"MCP工具执行失败：{name}")
        if "structuredContent" in result:
            return result["structuredContent"]
        content = result.get("content")
        if isinstance(content, list) and len(content) == 1:
            item = content[0]
            if isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text") or "")
                try:
                    return json.loads(text)
                except ValueError:
                    return {"text": text}
        return {"text": _format_tool_result(result)}

    def close(self):
        try:
            self.transport.close()
        finally:
            self.connected = False

    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _format_content_item(item):
    if not isinstance(item, dict):
        return json.dumps(item, ensure_ascii=False)
    kind = item.get("type")
    if kind == "text":
        text = item.get("text")
        return text if isinstance(text, str) else ""
    if kind == "image":
        data = item.get("data")
        size = len(data) * 3 // 4 if isinstance(data, str) else 0
        return f"[image: {item.get('mimeType') or '未知类型'} base64约{size}字节]"
    if kind == "audio":
        data = item.get("data")
        size = len(data) * 3 // 4 if isinstance(data, str) else 0
        return f"[audio: {item.get('mimeType') or '未知类型'} base64约{size}字节]"
    if kind == "resource_link":
        name = item.get("name") or item.get("uri") or "资源"
        desc = item.get("description")
        return f"[resource_link: {name} {item.get('uri') or ''}" + (
            f"：{desc}" if desc else "") + "]"
    if kind == "resource":
        resource = item.get("resource")
        if isinstance(resource, dict):
            if isinstance(resource.get("text"), str):
                return resource["text"]
            return f"[resource: {resource.get('uri') or ''} " \
                   f"{resource.get('mimeType') or ''}]"
        return "[resource]"
    return json.dumps(item, ensure_ascii=False)


def _format_tool_result(result):
    result_type = result.get("resultType", "complete")
    if result_type == "input_required":
        raise MCPToolError(
            "MCP工具要求交互输入（input_required），当前客户端未实现多轮输入")
    if result_type != "complete":
        raise MCPTransportError(f"无法识别的MCP resultType：{result_type!r}")
    pieces = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            pieces.append(_format_content_item(item))
    if not pieces and "structuredContent" in result:
        pieces.append(json.dumps(result["structuredContent"],
                                 ensure_ascii=False))
    text = "\n".join(pieces).strip()
    if result.get("isError"):
        return "MCP工具执行失败：" + (("\n" + text) if text else "（无错误详情）")
    return text or "（空结果）"


def _sanitize_function_part(value):
    text = re.sub(r"[^A-Za-z0-9_-]", "_", str(value or ""))
    text = text.strip("_")
    return text or "tool"


def _make_function_name(plugin_name, server_name, tool_name, used):
    raw = f"{_sanitize_function_part(plugin_name)}__" \
          f"{_sanitize_function_part(server_name)}__" \
          f"{_sanitize_function_part(tool_name)}"
    if len(raw) > 64:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        raw = raw[:55].rstrip("_") + "_" + digest
    candidate = raw
    index = 2
    while candidate in used:
        suffix = f"_{index}"
        candidate = raw[:64 - len(suffix)] + suffix
        index += 1
    used.add(candidate)
    return candidate


def _openai_spec(function_name, tool):
    schema = tool.input_schema
    if not isinstance(schema, dict):
        schema = {"type": "object"}
    return {
        "type": "function",
        "function": {
            "name": function_name,
            "description": tool.description or "",
            "parameters": schema,
        },
    }


class MCPBridge:
    """把插件里的MCP服务接入ToolRegistry，并统一管理连接生命周期。"""

    def __init__(self, registry=None, timeout=25):
        self.registry = registry
        self.timeout = timeout
        self.clients = []
        self.sources = []
        self.issues = []
        self.function_tools = {}

    def register_plugin(self, plugin, registry=None, timeout=None):
        registry = registry or self.registry
        if registry is None:
            from tool_registry import default_registry
            registry = default_registry()
            self.registry = registry
        timeout = self.timeout if timeout is None else timeout
        used = set(registry.names())
        for server_name, server_cfg in sorted(plugin.mcp_servers.items()):
            transport_type = server_cfg.get("type")
            if transport_type == "sse":
                self.issues.append(
                    f"{plugin.name}/{server_name}：sse传输属于旧版兼容，"
                    "2026-07-28客户端未实现，已跳过")
                continue
            client = None
            try:
                expanded = expanded_mcp_server(
                    server_cfg, plugin.root, plugin.data_dir)
                expanded["plugin_root"] = plugin.root
                expanded["plugin_data"] = plugin.data_dir
                client = MCPClient(
                    expanded,
                    server_name=f"{plugin.name}.{server_name}",
                    timeout=timeout,
                )
                client.connect()
                tools = client.list_tools(timeout=timeout)
                source = f"mcp:{plugin.name}/{server_name}"
                registered = []
                for tool in tools:
                    function_name = _make_function_name(
                        plugin.name, server_name, tool.name, used)
                    spec = _openai_spec(function_name, tool)
                    handler = self._make_handler(client, tool.name)
                    try:
                        registry.register(spec, handler=handler, source=source)
                    except Exception as exc:
                        self.issues.append(
                            f"{plugin.name}/{server_name}/{tool.name}"
                            f"注册失败：{exc}")
                        used.discard(function_name)
                        continue
                    registered.append(function_name)
                    self.function_tools[function_name] = {
                        "plugin": plugin.name,
                        "server": server_name,
                        "tool": tool.name,
                    }
                self.clients.append(client)
                self.sources.append(source)
                self.issues.extend(client.issues)
                client = None  # 已交由self.clients管理
            except Exception as exc:
                self.issues.append(
                    f"{plugin.name}/{server_name}连接失败：{exc}")
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
        return self

    def register_plugins(self, plugins, registry=None, timeout=None):
        for plugin in (plugins.values() if isinstance(plugins, dict)
                       else plugins):
            self.register_plugin(plugin, registry=registry, timeout=timeout)
        return self

    @staticmethod
    def _make_handler(client, tool_name):
        def handler(args, ctx):
            try:
                return client.call_tool(tool_name, args or {})
            except MCPPaymentRequired:
                return "MCP工具返回402：该功能需要付费，当前无法使用，请改用免费方案。"
        return handler

    def close(self):
        for source in self.sources:
            if self.registry is not None:
                try:
                    self.registry.unregister_source(source)
                except Exception:
                    pass
        for client in self.clients:
            try:
                client.close()
            except Exception:
                pass
        self.clients = []
        self.sources = []
        self.function_tools = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False