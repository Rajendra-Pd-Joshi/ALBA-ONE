"""FastMCP server factory (Step 7): one factory for all 22 servers.

Registers exactly the tools in ``guardrails.tool_layer.TOOL_CATALOG``
for the server (43 tools across 22 servers), each taking a ``payload``
object. Callers (MCP transport client) inject ``payload["_auth"]`` with
bearer token + tenant/user/role + approval context; it is stripped
before the handler runs and the tenant is cross-checked against the
tool arguments. Every call goes through ``MCPServerAuditRuntime``
(bearer verify, Layer-5 guardrail in+out, timeout, DB audit).
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from alba_one.guardrails.tool_layer import TOOL_CATALOG
from alba_one.mcp_servers.base import load_mcp_registry
from alba_one.mcp_servers.handlers import get_server_runtime, invoke_mcp_tool


def catalog_tools_for(server_name: str) -> list[str]:
    return [tool for (server, tool) in TOOL_CATALOG if server == server_name]


def create_mcp_server(server_name: str) -> FastMCP:
    registry = load_mcp_registry()
    entry = registry[server_name]
    mcp = FastMCP(
        f"alba-{server_name.replace('_', '-')}",
        instructions=entry.purpose_en,
        host="127.0.0.1",
        port=entry.port,
    )
    get_server_runtime(server_name)  # warm audit runtime

    for tool_name in catalog_tools_for(server_name):
        spec = TOOL_CATALOG[(server_name, tool_name)]

        def _make_tool(name: str = tool_name) -> Any:
            async def _tool(payload: dict[str, Any]) -> dict[str, Any]:
                args = dict(payload or {})
                auth = dict(args.pop("_auth", {}) or {})
                tenant_id = str(auth.get("tenant_id") or args.get("tenant_id") or "")
                if args.get("tenant_id") and tenant_id and str(args["tenant_id"]) != tenant_id:
                    raise PermissionError("MCP tenant mismatch between auth and arguments.")
                if tenant_id and "tenant_id" not in args:
                    args["tenant_id"] = tenant_id
                if auth.get("user_id") and "user_id" not in args:
                    args["user_id"] = str(auth["user_id"])
                if auth.get("role") and "caller_role" not in args:
                    args["caller_role"] = str(auth["role"])
                return invoke_mcp_tool(
                    server_name,
                    name,
                    args,
                    bearer_token=auth.get("bearer_token"),
                    approval_id=auth.get("approval_id"),
                    user_confirmed=bool(auth.get("user_confirmed", False)),
                    outbound_query_policy=str(auth.get("outbound_query_policy", "generalize")),
                )

            _tool.__name__ = name
            return _tool

        mcp.tool(
            name=tool_name,
            description=(
                f"{server_name}.{tool_name} ({spec['class']}) — {entry.purpose_en} / "
                f"{entry.purpose_ja}"
            ),
        )(_make_tool())
    return mcp
