"""Preserve the stdio entry point and register all MCP tools."""

from cmipget.mcp import tools as tools
from cmipget.mcp.server import mcp as mcp
from cmipget.mcp.server import run_mcp_server as run_mcp_server

if __name__ == "__main__":
    run_mcp_server()
