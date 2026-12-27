#!/usr/bin/env python3
"""官方MCP Python SDK测试服务，仅在测试环境装了mcp时使用。"""
import sys

from mcp.server import MCPServer

mcp = MCPServer("official-nopass-test", version="1.0.0")


@mcp.tool()
def echo(text: str) -> str:
    """把输入文本加前缀返回。"""
    return "official:" + text


@mcp.tool()
def add(a: int, b: int) -> int:
    """返回两个整数之和。"""
    return a + b


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    if mode == "streamable-http":
        port = int(sys.argv[2]) if len(sys.argv) > 2 else 8000
        mcp.run(
            transport="streamable-http",
            host="127.0.0.1",
            port=port,
            streamable_http_path="/mcp",
        )
    else:
        mcp.run(transport="stdio")