"""连接器插件的最小 MCP 服务端与持久化令牌缓存。

连接器插件是“按 Agent Plugins 打包、由 NoPass 宿主直接调用的 MCP Server”：
只暴露 verify_inbound / send 两个工具，不注册给模型。宿主每次调用临时拉起
stdio 子进程，调用结束即关闭，因此令牌缓存必须落盘，不能只放进程内存。
"""
import contextlib
import fcntl
import json
import os
import sys
import time
import traceback

PROTOCOL_VERSION = "2026-07-28"
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"


class ConnectorServer:
    """基于 stdio JSON-RPC 的最小 MCP 2026-07-28 服务端。"""

    def __init__(self, name, version="1.0.0"):
        self.name = name
        self.version = version
        self.tools = {}

    def tool(self, name, description="", input_schema=None):
        def decorator(func):
            self.tools[name] = {
                "name": name,
                "description": description or "",
                "inputSchema": input_schema or {"type": "object"},
                "handler": func,
            }
            return func
        return decorator

    def _tool_list(self):
        return [
            {
                "name": item["name"],
                "description": item["description"],
                "inputSchema": item["inputSchema"],
            }
            for item in self.tools.values()
        ]

    def _call(self, name, arguments):
        item = self.tools.get(name)
        if item is None:
            raise ValueError(f"未知工具：{name}")
        args = arguments if isinstance(arguments, dict) else {}
        return item["handler"](args)

    def _ok(self, result):
        return {
            "resultType": "complete",
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result, ensure_ascii=False),
                }
            ],
            "structuredContent": result,
            "isError": False,
        }

    def _error(self, message):
        return {
            "resultType": "complete",
            "content": [{"type": "text", "text": str(message)}],
            "isError": True,
        }

    def _handle(self, message):
        method = message.get("method")
        msg_id = message.get("id")
        params = message.get("params") or {}
        if method == "server/discover":
            result = {
                "resultType": "complete",
                "supportedVersions": [PROTOCOL_VERSION],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self.name, "version": self.version},
                "_meta": {
                    SERVER_INFO_META: {"name": self.name, "version": self.version}
                },
            }
        elif method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": self.name, "version": self.version},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"resultType": "complete", "tools": self._tool_list()}
        elif method == "tools/call":
            try:
                value = self._call(params.get("name"), params.get("arguments"))
                result = self._ok(value)
            except Exception as exc:
                result = self._error(str(exc))
        else:
            if msg_id is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        if msg_id is None:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def run(self):
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            try:
                response = self._handle(message)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                if message.get("id") is None:
                    continue
                response = {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {"code": -32603, "message": "Internal error"},
                }
            if response is not None:
                sys.stdout.write(
                    json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                    + "\n"
                )
                sys.stdout.flush()


class TokenCache:
    """落盘令牌缓存；文件锁包住“检查+刷新”，避免多进程同时刷新。"""

    def __init__(self, filename="token_cache.json"):
        data_dir = os.environ.get("PLUGIN_DATA") or "."
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, filename)
        self.lock_path = self.path + ".lock"

    @contextlib.contextmanager
    def _locked(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.lock_path, "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data):
        tmp = f"{self.path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def get(self, key, fetch, margin=120):
        """返回有效令牌；不有效时在锁内调用 fetch() -> (token, ttl_seconds)。"""
        now = time.time()
        with self._locked():
            data = self._load()
            item = data.get(key)
            if isinstance(item, dict):
                token = item.get("token") or ""
                expires_at = float(item.get("expires_at") or 0)
                if token and now < expires_at:
                    return token
            token, ttl = fetch()
            if not token:
                raise RuntimeError("获取令牌返回空值")
            expires_at = now + max(float(ttl or 0) - float(margin), 60.0)
            data[key] = {"token": token, "expires_at": expires_at}
            self._save(data)
            return token

    def invalidate(self, key):
        with self._locked():
            data = self._load()
            if key in data:
                data.pop(key, None)
                self._save(data)
