"""Offline example for the Agent Hub MCP stdio client."""

from mcp.server.fastmcp import FastMCP

server = FastMCP("local-math")


@server.tool()
def add(a: int, b: int) -> str:
    """Add two integers."""
    return str(a + b)


if __name__ == "__main__":
    server.run(transport="stdio")
