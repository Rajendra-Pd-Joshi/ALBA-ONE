"""FastMCP server for `deployment_status` (Step 7 factory; tools from TOOL_CATALOG)."""

from __future__ import annotations

from alba_one.mcp_servers.base import run_mcp_server_cli
from alba_one.mcp_servers.factory import create_mcp_server

mcp = create_mcp_server("deployment_status")

if __name__ == "__main__":
    raise SystemExit(run_mcp_server_cli(mcp, default_port=8113))
