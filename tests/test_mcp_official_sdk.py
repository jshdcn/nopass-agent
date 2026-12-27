"""用官方MCP Python SDK服务端验证本客户端2026-07-28互通。

需要测试环境已安装`mcp`（仅开发/测试依赖，不进入deb运行时）；
未安装时直接跳过并返回0。
"""
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

try:
    import mcp  # noqa: F401
    from mcp.server import MCPServer  # noqa: F401
except ImportError:
    print("SKIP: 当前Python未安装支持2026-07-28的官方mcp v2 SDK")
    sys.exit(0)

import mcp_client as MC

SERVER = os.path.join(HERE, "official_mcp_server.py")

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


def wait_port(port, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def check_client(client, label):
    client.connect()
    check(f"{label} discover服务端",
          client.protocol_version == MC.PROTOCOL_VERSION and
          client.server_info.get("name") == "official-nopass-test",
          (client.server_info, client.capabilities))
    tools = client.list_tools()
    names = sorted(t.name for t in tools)
    check(f"{label} tools/list", names == ["add", "echo"], names)
    check(f"{label} tools/call echo",
          client.call_tool("echo", {"text": "哈喽"}) == "official:哈喽")
    check(f"{label} tools/call add",
          client.call_tool("add", {"a": 2, "b": 3}) == "5")


print("== 官方SDK stdio ==")
client = MC.MCPClient({
    "type": "stdio", "command": sys.executable,
    "args": [SERVER, "stdio"],
}, timeout=15)
try:
    check_client(client, "stdio")
finally:
    client.close()

print("== 官方SDK streamable-http ==")
port = free_port()
proc = subprocess.Popen(
    [sys.executable, SERVER, "streamable-http", str(port)],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
try:
    check("HTTP服务启动", wait_port(port), port)
    if wait_port(port):
        client = MC.MCPClient({
            "type": "streamable-http",
            "url": f"http://127.0.0.1:{port}/mcp",
        }, timeout=15)
        try:
            check_client(client, "http")
        finally:
            client.close()
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

print(f"\n通过 {ok} 项，失败 {len(bad)} 项")
if bad:
    for item in bad:
        print("FAIL:", item)
    sys.exit(1)