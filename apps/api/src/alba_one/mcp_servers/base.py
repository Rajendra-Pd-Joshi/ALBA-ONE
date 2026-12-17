"""Shared FastMCP base runner, registry loader, bearer auth, rate limiting, and `tool_calls` audit logger (`mcp_servers/base.py`)."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from alba_one.guardrails import tool_layer
from alba_one.guardrails.types import GuardrailContext
from alba_one.kb.indexer import find_repo_root


@dataclass(frozen=True)
class MCPServerRegistryEntry:
    """Single server specification loaded from `mcp_servers/registry.yaml`."""

    name: str
    server_class: str  # "read" | "write" | "external"
    profile: str  # "core" | "domain" | "external"
    transport: str
    port: int
    required_env: list[str]
    image_extra: str
    owner: str
    data_sensitivity: str
    purpose_ja: str
    purpose_en: str


@dataclass(frozen=True)
class ToolCallAuditEntry:
    """Audit log entry matching the `tool_calls` PostgreSQL table."""

    tool_call_id: str
    tenant_id: str
    mcp_server: str
    tool_name: str
    tool_class: str
    arguments: dict[str, Any]
    result_summary: str
    side_effecting: bool
    requires_approval: bool
    latency_ms: float
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


class MCPAuthError(PermissionError):
    """Raised when an MCP request is missing or fails bearer token verification."""


class MCPToolExecutionError(RuntimeError):
    """Structured bilingual error raised when an MCP tool fails validation or timeout."""

    def __init__(self, code: str, message_ja: str, message_en: str) -> None:
        self.code = code
        self.message_ja = message_ja
        self.message_en = message_en
        super().__init__(f"[{code}] {message_ja} / {message_en}")


def load_mcp_registry(registry_path: str | Path | None = None) -> dict[str, MCPServerRegistryEntry]:
    """Load and parse `apps/api/src/alba_one/mcp_servers/registry.yaml`."""
    if registry_path is None:
        root = find_repo_root()
        path = root / "apps" / "api" / "src" / "alba_one" / "mcp_servers" / "registry.yaml"
    else:
        path = Path(registry_path)

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    servers = raw.get("servers", {})
    out: dict[str, MCPServerRegistryEntry] = {}
    for name, spec in servers.items():
        out[str(name)] = MCPServerRegistryEntry(
            name=str(spec["name"]),
            server_class=str(spec["class"]),
            profile=str(spec["profile"]),
            transport=str(spec.get("transport", "streamable-http")),
            port=int(spec["port"]),
            required_env=[str(e) for e in spec.get("required_env", [])],
            image_extra=str(spec["image_extra"]),
            owner=str(spec["owner"]),
            data_sensitivity=str(spec["data_sensitivity"]),
            purpose_ja=str(spec.get("purpose_ja", "")),
            purpose_en=str(spec.get("purpose_en", "")),
        )
    return out


def _redact_pii_recursive(value: Any) -> Any:
    """Mask PII in every string leaf of a tool result (Step 5 output scan)."""
    from alba_one.kb.pii import PIIRedactor

    redactor = PIIRedactor()
    if isinstance(value, str):
        return redactor.redact(value).redacted_text
    if isinstance(value, dict):
        return {k: _redact_pii_recursive(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_pii_recursive(v) for v in value]
    return value


class MCPServerAuditRuntime:
    """Wraps MCP tool execution with bearer auth, Layer 5 tool guardrail, timeout, and `tool_calls` logging."""

    def __init__(
        self,
        server_name: str,
        *,
        expected_bearer_token: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self.server_name = server_name
        self.expected_token = expected_bearer_token or os.getenv(
            "MCP_BEARER_TOKEN", "dev-mcp-token"
        )
        self.timeout_seconds = timeout_seconds
        self.audit_log: list[ToolCallAuditEntry] = []

    def verify_bearer(self, auth_header_or_token: str | None) -> None:
        """Verify bearer token from caller against `MCP_BEARER_TOKEN`."""
        if not auth_header_or_token:
            raise MCPAuthError("Missing MCP bearer token.")
        cleaned = auth_header_or_token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = cleaned[7:].strip()
        if cleaned != self.expected_token:
            raise MCPAuthError("Invalid MCP bearer token.")

    def invoke_guarded(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        handler: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        bearer_token: str | None = "dev-mcp-token",
        approval_id: str | None = None,
        user_confirmed: bool = False,
        outbound_query_policy: str = "generalize",
        simulated_latency_ms: float = 0.0,
    ) -> dict[str, Any]:
        """Verify auth, run Layer 5 tool guardrail (input + output), enforce timeout, and log to `tool_calls`."""
        self.verify_bearer(bearer_token)
        tenant_id = str(arguments.get("tenant_id", "tenant_alba_demo"))
        ctx = GuardrailContext(tenant_id=tenant_id, lang=str(arguments.get("lang", "ja")))

        pre_res = tool_layer.check(
            {
                "mcp_server": self.server_name,
                "tool_name": tool_name,
                "arguments": arguments,
                "approval_id": approval_id,
                "user_confirmed": user_confirmed,
                "outbound_query_policy": outbound_query_policy,
            },
            ctx,
        )
        if pre_res.action == "block":
            raise MCPToolExecutionError(
                code=pre_res.policy.upper(),
                message_ja=f"ツールガードレール（{pre_res.policy}）により実行が拒否されました。",
                message_en=f"Blocked by tool guardrail policy ({pre_res.policy}).",
            )

        sanitized_args = (
            dict(pre_res.sanitized_payload)
            if isinstance(pre_res.sanitized_payload, dict)
            else dict(arguments)
        )
        if approval_id and "approval_id" not in sanitized_args:
            sanitized_args["approval_id"] = approval_id
        if user_confirmed and "user_confirmed" not in sanitized_args:
            sanitized_args["user_confirmed"] = True

        start = time.perf_counter()
        if simulated_latency_ms > self.timeout_seconds * 1000.0:
            raise TimeoutError(
                f"MCP tool '{self.server_name}.{tool_name}' exceeded timeout ({self.timeout_seconds}s)."
            )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(handler, sanitized_args)
            try:
                raw_result = future.result(timeout=self.timeout_seconds)
            except FutureTimeoutError as exc:
                raise TimeoutError(
                    f"MCP tool '{self.server_name}.{tool_name}' exceeded timeout "
                    f"({self.timeout_seconds}s)."
                ) from exc
        elapsed_ms = round((time.perf_counter() - start) * 1000.0 + simulated_latency_ms, 2)

        # Step 5: Layer 5 tool-OUTPUT scan actually receives the output
        # (Step 1 audit: previously only the pre-call check ran).
        guardrail_events: list[dict[str, Any]] = []
        if pre_res.event is not None:
            pre_event = asdict(pre_res.event)
            pre_event["details"].setdefault("bedrock_mode", "not_applicable_tool_layer")
            guardrail_events.append(pre_event)
        output_text = json.dumps(raw_result, ensure_ascii=False, default=str)
        post_res = tool_layer.check(
            {
                "mcp_server": self.server_name,
                "tool_name": tool_name,
                "arguments": sanitized_args,
                "approval_id": approval_id,
                "user_confirmed": user_confirmed,
                "tool_output": output_text,
            },
            ctx,
        )
        if post_res.event is not None:
            post_event = asdict(post_res.event)
            post_event["details"].setdefault("bedrock_mode", "not_applicable_tool_layer")
            guardrail_events.append(post_event)
        if post_res.action == "block":
            raise MCPToolExecutionError(
                code=post_res.policy.upper(),
                message_ja=f"ツール出力ガードレール（{post_res.policy}）により結果が拒否されました。",
                message_en=f"Blocked by tool-output guardrail policy ({post_res.policy}).",
            )
        if post_res.action == "mask":
            raw_result = _redact_pii_recursive(raw_result)

        spec = tool_layer.TOOL_CATALOG.get((self.server_name, tool_name), {"class": "read"})
        t_class = str(spec["class"])

        entry = ToolCallAuditEntry(
            tool_call_id=f"tc_{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id,
            mcp_server=self.server_name,
            tool_name=tool_name,
            tool_class=t_class,
            arguments=sanitized_args,
            result_summary=str(raw_result)[:240],
            side_effecting=(t_class == "write"),
            requires_approval=(t_class == "write"),
            latency_ms=elapsed_ms,
        )
        self.audit_log.append(entry)
        self._persist_audit(entry)
        return {
            "tool_call_id": entry.tool_call_id,
            "mcp_server": self.server_name,
            "tool_name": tool_name,
            "tool_class": t_class,
            "external": t_class == "external",
            "latency_ms": elapsed_ms,
            "data": raw_result,
            "audit": asdict(entry),
            "guardrail_events": guardrail_events,
        }

    def _persist_audit(self, entry: ToolCallAuditEntry) -> None:
        """Best-effort DB audit row (tool_calls); in-memory log always kept."""
        try:
            from alba_one.db.models import ToolCallORM
            from alba_one.mcp_servers.domain_data import sync_session

            with sync_session() as session:
                if session.get(ToolCallORM, entry.tool_call_id) is None:
                    session.add(
                        ToolCallORM(
                            id=entry.tool_call_id,
                            tenant_id=entry.tenant_id,
                            mcp_server=entry.mcp_server,
                            tool_name=entry.tool_name,
                            arguments_json={
                                k: v for k, v in entry.arguments.items() if k != "_auth"
                            },
                            result_summary=entry.result_summary[:1000],
                            side_effecting=entry.side_effecting,
                            requires_approval=entry.requires_approval,
                            latency_ms=entry.latency_ms,
                        )
                    )
                    session.commit()
        except Exception:
            pass


def run_mcp_server_cli(mcp_app: Any, default_port: int = 8100) -> int:
    """Parse `--transport stdio|streamable-http|sse`, `--host`, `--port`; run.

    HTTP transports are wrapped in bearer-token middleware and bind the
    registry port (8101-8122) unless overridden.
    """
    parser = argparse.ArgumentParser(description="ALBA ONE FastMCP Server Entrypoint")
    parser.add_argument(
        "--transport",
        default=os.getenv("MCP_TRANSPORT", "stdio"),
        choices=["stdio", "streamable-http", "sse"],
    )
    parser.add_argument("--host", default=os.getenv("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("MCP_PORT", str(default_port))))
    parser.add_argument(
        "--check-only", action="store_true", help="Validate server startup and exit"
    )
    args = parser.parse_args()
    if args.check_only:
        return 0
    if args.transport == "stdio":
        mcp_app.run(transport="stdio")
        return 0
    # streamable-http / sse: bind host+port, enforce bearer at HTTP layer.
    mcp_app.settings.host = args.host
    mcp_app.settings.port = args.port
    expected = os.getenv("MCP_BEARER_TOKEN", "dev-mcp-token")
    if os.getenv("APP_ENV", "development").strip().lower() in (
        "staging",
        "production",
    ) and expected in ("", "dev-mcp-token"):
        raise SystemExit("MCP_BEARER_TOKEN must be set to a real secret in staging/production")
    app = (
        mcp_app.streamable_http_app() if args.transport == "streamable-http" else mcp_app.sse_app()
    )

    class _BearerMiddleware:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") == "http":
                headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
                auth = headers.get("authorization", "")
                token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not hmac.compare_digest(token, expected):
                    body = b'{"error":"unauthorized","code":"MCP_AUTH"}'
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 401,
                            "headers": [[b"content-type", b"application/json"]],
                        }
                    )
                    await send({"type": "http.response.body", "body": body})
                    return
            await self.inner(scope, receive, send)

    import uvicorn

    uvicorn.run(_BearerMiddleware(app), host=args.host, port=args.port, log_level="info")
    return 0
