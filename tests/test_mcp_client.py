"""MCP Client2026-07-28离线回归：stdio、Streamable HTTP、工具定义与插件注入。"""
import base64
import http.server
import json
import os
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
INSTALLED = "/opt/nopass-agent"
if os.path.isfile(os.path.join(INSTALLED, "mcp_client.py")):
    SRC = INSTALLED
else:
    SRC = os.path.join(os.path.dirname(HERE), "src")
if not os.path.isdir(SRC):
    SRC = HERE
sys.path.insert(0, SRC)

if "config" not in sys.modules:
    _stub = types.ModuleType("config")
    _stub.load_config = lambda: {}
    _stub.load_profile_config = lambda *_a, **_k: {}
    _stub.profile_allows_shell = lambda cfg: False
    sys.modules["config"] = _stub

import agent_plugins as AP
import mcp_client as MC
import tool_registry as TR

ok = 0
bad = []


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  PASS  {name}")
    else:
        bad.append(name)
        print(f"  FAIL  {name}  {detail}")


STDIO_SERVER = r'''
import json, os, sys, time
PROTO = "2026-07-28"

def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()

def reply(mid, result):
    send({"jsonrpc": "2.0", "id": mid, "result": result})

def error(mid, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    send({"jsonrpc": "2.0", "id": mid, "error": err})

def schema():
    return {"type": "object", "properties": {"text": {"type": "string"}}}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    log_path = os.environ.get("MCP_TEST_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg, ensure_ascii=False) + "\n")
    mid = msg.get("id")
    if mid is None:
        continue
    method = msg.get("method")
    params = msg.get("params") or {}
    meta = params.get("_meta") or {}
    if method == "initialize":
        error(mid, -32601, "initialize is not supported in 2026-07-28")
        continue
    if meta.get("io.modelcontextprotocol/protocolVersion") != PROTO:
        error(mid, -32602, "missing protocolVersion _meta")
        continue
    if not isinstance(meta.get("io.modelcontextprotocol/clientCapabilities"), dict):
        error(mid, -32602, "missing clientCapabilities _meta")
        continue
    if method == "server/discover":
        reply(mid, {
            "resultType": "complete",
            "supportedVersions": [PROTO],
            "capabilities": {"tools": {}},
            "_meta": {"io.modelcontextprotocol/serverInfo": {
                "name": "fake-stdio", "version": "1.0.0"}},
            "instructions": "fake stdio server",
        })
    elif method == "tools/list":
        if not params.get("cursor"):
            reply(mid, {
                "resultType": "complete",
                "tools": [
                    {"name": "echo", "description": "echo", "inputSchema": schema()},
                    {"name": "broken", "description": "missing schema"},
                    {"name": "fail", "description": "fail",
                     "inputSchema": {"type": "object"}},
                    {"name": "structured", "description": "structured",
                     "inputSchema": {"type": "object"}},
                    {"name": "need_input", "description": "need input",
                     "inputSchema": {"type": "object"}},
                    {"name": "slow", "description": "slow",
                     "inputSchema": {"type": "object"}},
                ],
                "nextCursor": "page2",
            })
        elif params.get("cursor") == "page2":
            reply(mid, {
                "resultType": "complete",
                "tools": [{"name": "page2_tool", "description": "page2",
                           "inputSchema": {"type": "object"}}],
            })
        else:
            error(mid, -32602, "bad cursor")
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            # 刻意省略resultType，验证客户端按complete兼容
            reply(mid, {"content": [{"type": "text",
                                     "text": "echo:" + str(args.get("text", ""))}]})
        elif name == "fail":
            reply(mid, {"resultType": "complete",
                        "content": [{"type": "text", "text": "boom"}],
                        "isError": True})
        elif name == "structured":
            reply(mid, {"resultType": "complete",
                        "content": [], "structuredContent": {"ok": 1}})
        elif name == "need_input":
            reply(mid, {"resultType": "input_required",
                        "inputRequests": {}})
        elif name == "slow":
            time.sleep(1.5)
            reply(mid, {"resultType": "complete",
                        "content": [{"type": "text", "text": "late"}]})
        elif name == "page2_tool":
            reply(mid, {"resultType": "complete",
                        "content": [{"type": "text", "text": "page2-ok"}]})
        else:
            error(mid, -32602, "unknown tool")
    else:
        error(mid, -32601, "method not found")
'''


def test_stdio():
    print("== stdio ==")
    tmp = tempfile.mkdtemp(prefix="mcp-stdio-")
    script = os.path.join(tmp, "server.py")
    log_path = os.path.join(tmp, "requests.jsonl")
    with open(script, "w", encoding="utf-8") as fh:
        fh.write(STDIO_SERVER)
    client = MC.MCPClient({
        "type": "stdio", "command": sys.executable, "args": [script],
        "env": {"MCP_TEST_LOG": log_path},
    }, timeout=5)
    try:
        client.connect()
        check("discover记录服务信息",
              client.server_info.get("name") == "fake-stdio"
              and "tools" in client.capabilities)
        tools = client.list_tools()
        names = [t.name for t in tools]
        check("分页与坏定义隔离",
              names == ["echo", "fail", "structured", "need_input", "slow",
                        "page2_tool"], names)
        check("记录坏工具问题",
              any("broken" in item for item in client.issues), client.issues)
        check("普通调用", client.call_tool("echo", {"text": "hi"}) == "echo:hi")
        check("isError转文本",
              client.call_tool("fail").startswith("MCP工具执行失败："))
        check("structuredContent回退",
              client.call_tool("structured") == '{"ok": 1}')
        try:
            client.call_tool("need_input")
            check("input_required明确报错", False)
        except MC.MCPToolError as exc:
            check("input_required明确报错", "交互输入" in str(exc), str(exc))
        client.timeout = 0.2
        try:
            client.call_tool("slow")
            check("超时抛MCPTimeoutError", False)
        except MC.MCPTimeoutError:
            check("超时抛MCPTimeoutError", True)
        client.timeout = 5
        records = []
        with open(log_path, "r", encoding="utf-8") as fh:
            for line in fh:
                records.append(json.loads(line))
        methods = [r.get("method") for r in records]
        check("未发送旧版initialize", "initialize" not in methods, methods)
        requests = [r for r in records if r.get("id") is not None]
        check("每个请求都带协议_meta", all(
            (r.get("params") or {}).get("_meta", {}).get(
                "io.modelcontextprotocol/protocolVersion") == MC.PROTOCOL_VERSION
            for r in requests))
        check("每个请求都带clientInfo和capabilities", all(
            isinstance((r.get("params") or {}).get("_meta", {}).get(
                "io.modelcontextprotocol/clientInfo"), dict) and
            isinstance((r.get("params") or {}).get("_meta", {}).get(
                "io.modelcontextprotocol/clientCapabilities"), dict)
            for r in requests))
    finally:
        client.close()


HTTP_STATE = {
    "records": [],
    "mismatch_calls": 0,
    "list_calls": 0,
}


class HTTPHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, events):
        payload = "".join(
            f"data: {json.dumps(obj, ensure_ascii=False)}\n\n" for obj in events
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        msg = json.loads(raw.decode("utf-8"))
        headers = {k.lower(): v for k, v in self.headers.items()}
        HTTP_STATE["records"].append({"msg": msg, "headers": headers})
        method = msg.get("method")
        params = msg.get("params") or {}
        mid = msg.get("id")
        if mid is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if headers.get("mcp-protocol-version") != MC.PROTOCOL_VERSION:
            self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32020, "message": "MCP-Protocol-Version mismatch"}})
            return
        if headers.get("mcp-method") != method:
            self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32020, "message": "Mcp-Method mismatch"}})
            return
        if "application/json" not in headers.get("accept", "") or \
                "text/event-stream" not in headers.get("accept", ""):
            self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32020, "message": "Accept header invalid"}})
            return
        if headers.get("mcp-session-id"):
            self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32020, "message": "session should not be sent"}})
            return
        if method == "server/discover":
            self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "resultType": "complete",
                "supportedVersions": [MC.PROTOCOL_VERSION],
                "capabilities": {"tools": {}},
                "_meta": {"io.modelcontextprotocol/serverInfo": {
                    "name": "fake-http", "version": "1.0.0"}},
            }})
            return
        if method == "tools/list":
            HTTP_STATE["list_calls"] += 1
            self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "resultType": "complete",
                "tools": [
                    {
                        "name": "region_tool",
                        "description": "region tool",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "region": {"type": "string",
                                           "x-mcp-header": "Region"},
                                "count": {"type": "integer",
                                          "x-mcp-header": "Count"},
                            },
                        },
                    },
                    {
                        "name": "sse_tool",
                        "description": "sse tool",
                        "inputSchema": {"type": "object"},
                    },
                    {
                        "name": "paid",
                        "description": "paid",
                        "inputSchema": {"type": "object"},
                    },
                    {
                        "name": "mismatch",
                        "description": "mismatch",
                        "inputSchema": {"type": "object"},
                    },
                    {
                        "name": "bad_header_type",
                        "description": "bad",
                        "inputSchema": {"type": "object", "properties": {
                            "n": {"type": "number", "x-mcp-header": "N"}}},
                    },
                    {
                        "name": "bad_header_nested",
                        "description": "bad",
                        "inputSchema": {"type": "object", "properties": {
                            "items": {"type": "array", "items": {
                                "type": "object", "properties": {
                                    "x": {"type": "string",
                                          "x-mcp-header": "X"}}}}}},
                    },
                ],
            }})
            return
        if method != "tools/call":
            self._json(200, {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32601, "message": "method not found"}})
            return
        if headers.get("mcp-name") != params.get("name"):
            self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32020, "message": "Mcp-Name mismatch"}})
            return
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "region_tool":
            region = args.get("region")
            header = headers.get("mcp-param-region")
            count_header = headers.get("mcp-param-count")
            expected = MC.encode_mcp_header_value(str(region))
            if header != expected or (args.get("count") is not None and
                                      count_header != str(args["count"])):
                self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32020, "message": "Mcp-Param mismatch"}})
                return
            self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "resultType": "complete",
                "content": [{"type": "text",
                             "text": f"region:{region}|header:{header}|count:{count_header}"}],
            }})
            return
        if name == "sse_tool":
            self._sse([
                {"jsonrpc": "2.0", "method": "notifications/progress",
                 "params": {"progress": 1}},
                {"jsonrpc": "2.0", "id": mid, "result": {
                    "resultType": "complete",
                    "content": [{"type": "text", "text": "sse-ok"}]}},
            ])
            return
        if name == "paid":
            self._json(402, {"error": "payment required"})
            return
        if name == "mismatch":
            HTTP_STATE["mismatch_calls"] += 1
            if HTTP_STATE["mismatch_calls"] == 1:
                self._json(400, {"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32020, "message": "need refresh"}})
            else:
                self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                    "resultType": "complete",
                    "content": [{"type": "text", "text": "retry-ok"}]}})
            return
        self._json(200, {"jsonrpc": "2.0", "id": mid, "error": {
            "code": -32602, "message": "unknown tool"}})


def test_http():
    print("== streamable-http ==")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HTTPHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    client = MC.MCPClient({"type": "streamable-http", "url": url}, timeout=5)
    try:
        client.connect()
        check("HTTP discover成功",
              client.server_info.get("name") == "fake-http")
        tools = client.list_tools()
        names = [t.name for t in tools]
        check("HTTP工具列表过滤非法x-mcp-header",
              names == ["region_tool", "sse_tool", "paid", "mismatch"], names)
        check("HTTP坏工具记入issues",
              any("bad_header_type" in x for x in client.issues) and
              any("bad_header_nested" in x for x in client.issues), client.issues)
        text = client.call_tool("region_tool",
                                {"region": "北京", "count": 3})
        encoded = "=?base64?" + base64.b64encode("北京".encode()).decode() + "?="
        check("x-mcp-header参数透传与Base64编码",
              "region:北京" in text and f"header:{encoded}" in text and
              "count:3" in text, text)
        check("SSE响应解析", client.call_tool("sse_tool") == "sse-ok")
        try:
            client.call_tool("paid")
            check("HTTP 402转MCPPaymentRequired", False)
        except MC.MCPPaymentRequired as exc:
            check("HTTP 402转MCPPaymentRequired",
                  "402" in str(exc) and "付费" in str(exc), str(exc))
        before = HTTP_STATE["list_calls"]
        check("HeaderMismatch刷新工具列表并重试",
              client.call_tool("mismatch") == "retry-ok"
              and HTTP_STATE["list_calls"] == before + 1,
              (HTTP_STATE["list_calls"], before))
        check("未发送session头", all(
            "mcp-session-id" not in r["headers"]
            for r in HTTP_STATE["records"]))
        check("HTTP每个请求都有标准头", all(
            r["headers"].get("mcp-protocol-version") == MC.PROTOCOL_VERSION and
            r["headers"].get("mcp-method") == r["msg"].get("method")
            for r in HTTP_STATE["records"]))
        check("Mcp-Name头正确",
              any(r["headers"].get("mcp-name") == "region_tool"
                  for r in HTTP_STATE["records"]))
    finally:
        client.close()
        server.shutdown()
        server.server_close()


def test_helpers_and_plugin_bridge():
    print("== 辅助与插件注入 ==")
    check("Base64哨兵值本身也会编码",
          MC.encode_mcp_header_value("=?base64?x?=").startswith("=?base64?"))
    check("前后空白触发Base64",
          MC.encode_mcp_header_value(" x ").startswith("=?base64?"))
    check("普通ASCII原样保留", MC.encode_mcp_header_value("us-west1") == "us-west1")
    bad_schema = {"type": "object", "properties": {
        "x": {"type": "string", "x-mcp-header": "Bad Name"}}}
    try:
        MC.validate_tool_definition(
            {"name": "x", "inputSchema": bad_schema}, validate_headers=True)
        check("非法x-mcp-header名称被拒绝", False)
    except MC.MCPToolDefinitionError:
        check("非法x-mcp-header名称被拒绝", True)

    tmp = tempfile.mkdtemp(prefix="mcp-plugin-")
    server_script = os.path.join(tmp, "server.py")
    with open(server_script, "w", encoding="utf-8") as fh:
        fh.write(STDIO_SERVER)
    plugin_dir = os.path.join(tmp, "plugins", "demo-plugin")
    os.makedirs(plugin_dir)
    with open(os.path.join(plugin_dir, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump({"$schema": AP.PLUGIN_SCHEMA, "name": "demo-plugin",
                   "version": "1.0.0"}, fh)
    with open(os.path.join(plugin_dir, "mcp.json"), "w", encoding="utf-8") as fh:
        json.dump({"$schema": AP.MCP_SCHEMA, "mcpServers": {
            "stdio-test": {"type": "stdio", "command": "python3",
                           "args": [server_script]},
            "sse-test": {"type": "sse", "url": "http://127.0.0.1:1/sse"},
        }}, fh)
    plugin = AP.load_plugin(plugin_dir, data_root=os.path.join(tmp, "data"))
    registry = TR.ToolRegistry()
    bridge = MC.MCPBridge(registry=registry)
    try:
        bridge.register_plugin(plugin, timeout=5)
        names = registry.names()
        echo_name = next((n for n in names if n.endswith("__echo")), "")
        check("插件stdio工具注入注册表", bool(echo_name), names)
        check("sse配置被明确跳过",
              any("sse" in issue for issue in bridge.issues), bridge.issues)
        if echo_name:
            ok_call, text = registry.call(echo_name, {"text": "plugin"})
            check("注册表调用MCP工具", ok_call and text == "echo:plugin", text)
    finally:
        bridge.close()
    check("bridge关闭后卸载自己的工具", registry.names() == [], registry.names())


test_stdio()
test_http()
test_helpers_and_plugin_bridge()

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    for item in bad:
        print("FAIL:", item)
    sys.exit(1)