"""MCP Client & External Search Adapter (`mcp_client/client.py`).

Provides:
1. `build_multiserver_mcp_config()` reading `mcp_servers/registry.yaml` for `langchain-mcp-adapters` (`MultiServerMCPClient`).
2. `AGENT_TOOL_ALLOWLISTS`: per-agent server/tool allowlists so each agent only sees the tools it is allowed to call.
3. `discover_registered_tools()`: returns the complete catalogue of all 22 servers and their tools with class (`read` | `write` | `external`), profile, port, and required arguments.
4. `MCPExternalSearchAdapter`: replaces Phase 3's `ExternalSearchStub` so corrective retrieval calls the `web_search` and `news_search` MCP servers through Layer 5 tool guardrails.
5. CLI: `uv run python -m alba_one.mcp_client.client --list-tools`
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from collections.abc import Sequence
from typing import Any, cast

from alba_one.guardrails import tool_layer
from alba_one.guardrails.tool_layer import TOOL_CATALOG
from alba_one.guardrails.types import GuardrailContext
from alba_one.mcp_servers.base import MCPServerRegistryEntry, load_mcp_registry
from alba_one.retrieval.ports import ExternalResult, ExternalSearchPort


def _mcp_http_client_factory(headers=None, timeout=None, auth=None):  # type: ignore[no-untyped-def]
    """httpx factory ignoring proxy env (NO_PROXY bracket patterns break httpx)."""
    import httpx

    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, trust_env=False)


# Env passed through to stdio MCP server subprocesses (names only here;
# values come from the API process environment / secret manager).
_STDIO_ENV_PASSTHROUGH = (
    "APP_ENV",
    "DATABASE_URL",
    "MCP_BEARER_TOKEN",
    "MCP_EXTERNAL_MODE",
    "WEB_SEARCH_PROVIDER",
    "TAVILY_API_KEY",
    "BRAVE_API_KEY",
    "FIRECRAWL_API_KEY",
    "NEWS_API_KEY",
    "GITHUB_TOKEN",
    "GITHUB_REPO",
    "MARKET_DATA_API_KEY",
    "SEMANTIC_SCHOLAR_API_KEY",
    "MLFLOW_TRACKING_URI",
    "MLFLOW_TRACKING_TOKEN",
    "DEPLOYMENT_STATUS_MODE",
    "DEPLOYMENT_HEALTH_URLS_JSON",
    "DOCUMENT_EXTRACTION_ROOT",
    "MCP_DOMAIN_SEED_SYNTHETIC",
    "LLM_MODE",
    "EMBEDDING_MODE",
    "VECTOR_STORE_MODE",
    "RERANK_MODE",
    "GATEWAY_BASE_URL",
    "GATEWAY_API_KEY",
    "OPENAI_API_KEY",
    "PINECONE_API_KEY",
    "PINECONE_INDEX_NAME",
    "PINECONE_HOST",
    "COHERE_API_KEY",
    "MAIN_MODEL",
    "JUDGE_MODEL",
    "EVAL_JUDGE_MODEL",
    "EMBEDDING_MODEL",
    "EMBEDDING_DIMENSIONS",
    "REDIS_URL",
    "AWS_REGION",
    "BEDROCK_GUARDRAIL_ID",
    "BEDROCK_GUARDRAIL_VERSION",
    "MEM0_API_KEY",
    "LANGSMITH_API_KEY",
)

AGENT_TOOL_ALLOWLISTS: dict[str, list[str]] = {
    "retriever": [
        "knowledge_base",
        "sql_readonly",
        "decision_history",
        "memory",
        "web_search",
        "news_search",
        "regulatory_jp",
    ],
    "hypothesis_generator": [
        "knowledge_base",
        "sql_readonly",
        "departments",
        "experiment_tracking",
        "benchmark_registry",
        "decision_history",
        "delivery_planning",
        "staffing",
        "vessel_allocation",
        "document_extraction",
        "deployment_status",
        "web_search",
        "news_search",
        "competitor_intel",
        "model_benchmarks",
        "papers",
        "github_releases",
        "market_data",
        "weather_marine",
        "regulatory_jp",
    ],
    "decision_judge": [
        "knowledge_base",
        "departments",
        "approvals",
        "benchmark_registry",
        "decision_history",
        "memory",
    ],
    "outcome_reviewer": [
        "knowledge_base",
        "decision_history",
        "approvals",
        "memory",
    ],
}


def build_multiserver_mcp_config(
    *,
    profile_filter: str | None = None,
    agent_role: str | None = None,
    transport_override: str | None = None,
    tenant_id: str | None = None,
    user_id: str | None = None,
    role: str | None = None,
    servers: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Build the connection dict consumed by `langchain_mcp_adapters.client.MultiServerMCPClient`."""
    registry = load_mcp_registry()
    allowed_servers = (
        set(AGENT_TOOL_ALLOWLISTS.get(agent_role, registry.keys()))
        if agent_role
        else set(registry.keys())
    )
    bearer = os.getenv("MCP_BEARER_TOKEN", "dev-mcp-token")

    if servers is not None:
        allowed_servers &= set(servers)
    config: dict[str, dict[str, Any]] = {}
    for name, entry in registry.items():
        if name not in allowed_servers:
            continue
        if profile_filter and profile_filter != "all" and entry.profile != profile_filter:
            continue
        env_transport = os.getenv("MCP_TRANSPORT_MODE")
        if env_transport and env_transport.replace("-", "_") == "in_process_test":
            env_transport = None  # config builder describes real transports
        transport = (transport_override or env_transport or entry.transport).replace("-", "_")
        if transport == "stdio":
            env = {k: os.environ[k] for k in _STDIO_ENV_PASSTHROUGH if k in os.environ}
            env["MCP_BEARER_TOKEN"] = bearer
            src = os.path.join(os.getcwd(), "apps", "api", "src")
            env["PYTHONPATH"] = os.pathsep.join(
                [p for p in (src, os.getcwd(), os.getenv("PYTHONPATH", "")) if p]
            )
            config[name] = {
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-m", f"alba_one.mcp_servers.{name}.server", "--transport", "stdio"],
                "env": env,
            }
        elif transport in ("streamable_http", "sse"):
            host = os.getenv(f"MCP_{name.upper()}_HOST", os.getenv("MCP_HOST", "127.0.0.1"))
            headers = {"Authorization": f"Bearer {bearer}"}
            if tenant_id:
                headers["X-Tenant-Id"] = tenant_id
            if user_id:
                headers["X-User-Id"] = user_id
            if role:
                headers["X-User-Role"] = role
            path = "/mcp" if transport == "streamable_http" else "/sse"
            port = int(os.getenv(f"MCP_{name.upper()}_PORT", str(entry.port)))
            config[name] = {
                "transport": transport,
                "url": f"http://{host}:{port}{path}",
                "headers": headers,
                "httpx_client_factory": _mcp_http_client_factory,
            }
        else:
            raise ValueError(f"Unsupported MCP transport: {transport!r}")
    return config


def discover_registered_tools(
    *,
    agent_role: str | None = None,
    profile_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Return all registered MCP tools across the 22 servers with their server metadata and class."""
    registry: dict[str, MCPServerRegistryEntry] = load_mcp_registry()
    allowed_servers = (
        set(AGENT_TOOL_ALLOWLISTS.get(agent_role, registry.keys()))
        if agent_role
        else set(registry.keys())
    )

    discovered: list[dict[str, Any]] = []
    for (server_name, tool_name), spec in TOOL_CATALOG.items():
        if server_name not in allowed_servers:
            continue
        entry = registry.get(server_name)
        if entry is None:
            continue
        if profile_filter and profile_filter != "all" and entry.profile != profile_filter:
            continue
        discovered.append(
            {
                "mcp_server": server_name,
                "tool_name": tool_name,
                "class": spec["class"],
                "profile": entry.profile,
                "transport": entry.transport,
                "port": entry.port,
                "required_args": list(spec["required_args"]),
                "owner": entry.owner,
                "data_sensitivity": entry.data_sensitivity,
                "purpose_ja": entry.purpose_ja,
                "purpose_en": entry.purpose_en,
            }
        )
    return discovered


class MCPTransportError(RuntimeError):
    """Structured MCP transport/tool error envelope."""

    def __init__(self, code: str, server: str, tool: str, message: str) -> None:
        self.code = code
        self.server = server
        self.tool = tool
        super().__init__(f"[{code}] {server}.{tool}: {message}")

    def to_envelope(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "mcp_server": self.server,
                "tool_name": self.tool,
                "message": str(self),
            }
        }


def _parse_tool_result(raw: Any) -> dict[str, Any]:
    """Normalize LangChain MCP tool output to the server envelope dict."""
    if isinstance(raw, dict):
        if "data" in raw and "tool_name" in raw:
            return raw
        # structuredContent wrapper variants
        for key in ("structuredContent", "structured_content", "result"):
            if isinstance(raw.get(key), dict):
                return _parse_tool_result(raw[key])
        return raw
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("type") == "text":
                try:
                    return _parse_tool_result(json.loads(str(item.get("text", ""))))
                except (ValueError, TypeError):
                    continue
            if isinstance(item, str):
                try:
                    return _parse_tool_result(json.loads(item))
                except (ValueError, TypeError):
                    continue
    if isinstance(raw, str):
        return _parse_tool_result(json.loads(raw))
    raise MCPTransportError("MCP_BAD_RESULT", "", "", f"Unparseable tool result: {type(raw)}")


class MCPTransportExecutor:
    """Real MCP transport executor (Step 7).

    Uses ``langchain_mcp_adapters.MultiServerMCPClient`` over stdio
    (local) or streamable-HTTP/SSE (deployed, registry ports). Enforces
    per-agent allowlist + Layer-5 guardrail before and after the call,
    propagates bearer/tenant/user/role, applies a timeout, and raises
    structured errors. ``in_process_test`` mode is a labelled test
    double only and is refused in staging/production.
    """

    def __init__(
        self,
        *,
        tenant_id: str = "tenant_alba_demo",
        user_id: str = "user_analyst_01",
        role: str = "analyst",
        agent_role: str = "hypothesis_generator",
        transport_mode: str | None = None,
        bearer_token: str | None = None,
        timeout_seconds: float | None = None,
        approval_id: str | None = None,
        user_confirmed: bool = False,
    ) -> None:
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.role = role
        self.agent_role = agent_role
        self.transport_mode = (
            transport_mode or os.getenv("MCP_TRANSPORT_MODE") or "stdio"
        ).replace("-", "_")
        if self.transport_mode == "in_process_test" and os.getenv(
            "APP_ENV", "development"
        ).strip().lower() in ("staging", "production"):
            raise MCPTransportError(
                "MCP_IN_PROCESS_FORBIDDEN",
                "",
                "",
                "in_process_test transport is forbidden in staging/production",
            )
        self.bearer_token = bearer_token or os.getenv("MCP_BEARER_TOKEN", "dev-mcp-token")
        self.timeout_seconds = timeout_seconds or float(os.getenv("MCP_TIMEOUT_SECONDS", "15"))
        self.approval_id = approval_id
        self.user_confirmed = user_confirmed
        self._tools_cache: dict[str, Any] = {}
        self._client: Any = None
        self._lock = asyncio.Lock()

    def _check_allowlist(self, server: str, tool: str) -> None:
        allowed = AGENT_TOOL_ALLOWLISTS.get(self.agent_role)
        if allowed is not None and server not in allowed:
            raise MCPTransportError(
                "MCP_NOT_ALLOWLISTED",
                server,
                tool,
                f"Agent role {self.agent_role!r} may not call server {server!r}",
            )
        if (server, tool) not in TOOL_CATALOG:
            raise MCPTransportError("MCP_UNKNOWN_TOOL", server, tool, "Tool not in catalogue")

    async def _get_tool(self, server: str, tool: str) -> Any:
        async with self._lock:
            if server not in self._tools_cache:
                from langchain_mcp_adapters.client import MultiServerMCPClient

                config = build_multiserver_mcp_config(
                    transport_override=self.transport_mode,
                    tenant_id=self.tenant_id,
                    user_id=self.user_id,
                    role=self.role,
                    servers=[server],
                )
                client = MultiServerMCPClient(cast(Any, config))
                tools = await client.get_tools(server_name=server)
                self._tools_cache[server] = {t.name: t for t in tools}
            tool_obj = self._tools_cache[server].get(tool)
            if tool_obj is None:
                raise MCPTransportError(
                    "MCP_TOOL_NOT_EXPOSED",
                    server,
                    tool,
                    f"Server did not expose tool; exposed={sorted(self._tools_cache[server])}",
                )
            return tool_obj

    async def __call__(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._check_allowlist(server, tool)
        args = dict(arguments)
        args.setdefault("tenant_id", self.tenant_id)
        ctx = GuardrailContext(
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            role=self.role,
            lang=str(args.get("lang", "ja")),
        )
        pre = tool_layer.check(
            {
                "mcp_server": server,
                "tool_name": tool,
                "arguments": args,
                "approval_id": self.approval_id,
                "user_confirmed": self.user_confirmed,
                "outbound_query_policy": "generalize",
            },
            ctx,
        )
        if pre.action == "block":
            raise MCPTransportError(
                f"GUARDRAIL_{pre.policy.upper()}",
                server,
                tool,
                "Blocked by Layer-5 tool guardrail before transport",
            )
        if isinstance(pre.sanitized_payload, dict):
            args = dict(pre.sanitized_payload)
        payload = {
            **args,
            "_auth": {
                "bearer_token": self.bearer_token,
                "tenant_id": self.tenant_id,
                "user_id": self.user_id,
                "role": self.role,
                "approval_id": self.approval_id,
                "user_confirmed": self.user_confirmed,
                "outbound_query_policy": "generalize",
            },
        }
        try:
            if self.transport_mode == "in_process_test":
                # Labelled test double: same server-side dispatch, no transport.
                from alba_one.mcp_servers.handlers import invoke_mcp_tool

                envelope = await asyncio.to_thread(
                    invoke_mcp_tool,
                    server,
                    tool,
                    args,
                    bearer_token=self.bearer_token,
                    approval_id=self.approval_id,
                    user_confirmed=self.user_confirmed,
                )
            else:
                tool_obj = await self._get_tool(server, tool)
                raw = await asyncio.wait_for(
                    tool_obj.ainvoke({"payload": payload}), timeout=self.timeout_seconds
                )
                envelope = _parse_tool_result(raw)
        except TimeoutError as exc:
            raise MCPTransportError(
                "MCP_TIMEOUT", server, tool, f"Exceeded {self.timeout_seconds}s"
            ) from exc
        except MCPTransportError:
            raise
        except Exception as exc:
            raise MCPTransportError(
                "MCP_TOOL_ERROR", server, tool, f"{type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(envelope, dict) or "data" not in envelope:
            raise MCPTransportError("MCP_BAD_ENVELOPE", server, tool, str(envelope)[:300])
        envelope.setdefault("transport", self.transport_mode)
        post = tool_layer.check(
            {
                "mcp_server": server,
                "tool_name": tool,
                "arguments": args,
                "approval_id": self.approval_id,
                "user_confirmed": self.user_confirmed,
                "tool_output": json.dumps(
                    envelope.get("data", {}), ensure_ascii=False, default=str
                ),
            },
            ctx,
        )
        if post.action == "block":
            raise MCPTransportError(
                f"GUARDRAIL_OUTPUT_{post.policy.upper()}",
                server,
                tool,
                "Blocked by Layer-5 tool-output guardrail",
            )
        return envelope

    async def list_tools(self, server: str) -> list[str]:
        if self.transport_mode == "in_process_test":
            return [t for (s, t) in TOOL_CATALOG if s == server]
        async with self._lock:
            if server not in self._tools_cache:
                from langchain_mcp_adapters.client import MultiServerMCPClient

                config = build_multiserver_mcp_config(
                    transport_override=self.transport_mode,
                    tenant_id=self.tenant_id,
                    user_id=self.user_id,
                    role=self.role,
                    servers=[server],
                )
                client = MultiServerMCPClient(cast(Any, config))
                tools = await client.get_tools(server_name=server)
                self._tools_cache[server] = {t.name: t for t in tools}
            return sorted(self._tools_cache[server])


def run_executor_sync(
    executor: MCPTransportExecutor, server: str, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Sync bridge for the external-search adapter."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(executor(server, tool, arguments))
    result: dict[str, Any] = {}

    def _target() -> None:
        try:
            result["value"] = asyncio.run(executor(server, tool, arguments))
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join(timeout=executor.timeout_seconds + 30)
    if "error" in result:
        raise result["error"]
    return cast(dict[str, Any], result["value"])


class MCPExternalSearchAdapter(ExternalSearchPort):
    """Replaces Phase 3 `ExternalSearchStub` with guarded calls to `web_search` and `news_search` MCP servers."""

    def __init__(
        self,
        *,
        tenant_id: str = "tenant_alba_demo",
        bearer_token: str | None = None,
        outbound_query_policy: str = "generalize",
    ) -> None:
        self.tenant_id = tenant_id
        self.bearer_token = bearer_token or os.getenv("MCP_BEARER_TOKEN", "dev-mcp-token")
        self.outbound_query_policy = outbound_query_policy

    def search_external(
        self,
        query: str,
        lang: str = "ja",
        sources: Sequence[str] = ("web", "news"),
    ) -> list[ExternalResult]:
        results: list[ExternalResult] = []
        if "web" in sources:
            res = run_executor_sync(
                MCPTransportExecutor(
                    tenant_id=self.tenant_id, agent_role="retriever", bearer_token=self.bearer_token
                ),
                "web_search",
                "search_web",
                {"tenant_id": self.tenant_id, "query": query, "lang": lang, "max_results": 3},
            )
            for item in res["data"].get("results", []):
                results.append(
                    ExternalResult(
                        text=f"{item.get('title', '')}: {item.get('snippet', '')}",
                        source_url=str(item.get("url", "")),
                        retrieved_at=str(item.get("retrieved_at", "")),
                        source_kind="web",
                        external=True,
                    )
                )
        if "news" in sources:
            res = run_executor_sync(
                MCPTransportExecutor(
                    tenant_id=self.tenant_id, agent_role="retriever", bearer_token=self.bearer_token
                ),
                "news_search",
                "search_news",
                {"tenant_id": self.tenant_id, "query": query, "lang": lang},
            )
            for art in res["data"].get("articles", []):
                results.append(
                    ExternalResult(
                        text=str(art.get("title", "")),
                        source_url=str(art.get("source_url", "")),
                        retrieved_at=str(art.get("retrieved_at", "")),
                        source_kind="news",
                        external=True,
                    )
                )
        return results


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: `uv run python -m alba_one.mcp_client.client --list-tools`."""
    parser = argparse.ArgumentParser(description="ALBA ONE MCP Client Tool Discovery CLI")
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="Print all discovered MCP tools with server and class",
    )
    parser.add_argument("--agent", default=None, help="Filter tools by agent role allowlist")
    parser.add_argument(
        "--profile", default=None, help="Filter tools by compose profile (core|domain|external|all)"
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    tools = discover_registered_tools(agent_role=args.agent, profile_filter=args.profile)
    if args.json:
        print(json.dumps({"tool_count": len(tools), "tools": tools}, ensure_ascii=False, indent=2))
        return 0

    print(
        f"ALBA ONE MCP Client — Discovered {len(tools)} tools across {len({t['mcp_server'] for t in tools})} servers:"
    )
    print(f"{'SERVER':<22} {'TOOL':<32} {'CLASS':<10} {'PROFILE':<10} {'PORT':<6} REQUIRED_ARGS")
    print("-" * 105)
    for t in tools:
        req = ", ".join(t["required_args"])
        print(
            f"{t['mcp_server']:<22} {t['tool_name']:<32} {t['class']:<10} "
            f"{t['profile']:<10} {t['port']:<6} [{req}]"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
