"""Step 7: real MCP transport + 22 servers / 43 tools reconciliation."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

_BOOTSTRAP = Path(__file__).resolve().parent / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})

from alba_one.guardrails.tool_layer import TOOL_CATALOG
from alba_one.mcp_client.client import (
    MCPTransportError,
    MCPTransportExecutor,
    discover_registered_tools,
)
from alba_one.mcp_servers.base import MCPToolExecutionError, load_mcp_registry
from alba_one.mcp_servers.factory import catalog_tools_for, create_mcp_server
from alba_one.mcp_servers.handlers import invoke_mcp_tool


@pytest.fixture()
def mcp_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "step7.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "dev-mcp-token")
    monkeypatch.setenv("MCP_EXTERNAL_MODE", "fake")
    monkeypatch.setenv("DEPLOYMENT_STATUS_MODE", "fake")
    from alba_one.mcp_servers import domain_data

    domain_data.reset_engine_for_tests()
    yield db
    domain_data.reset_engine_for_tests()


def test_tool_count_reconciliation_22_servers_43_tools() -> None:
    registry = load_mcp_registry()
    assert len(registry) == 22
    assert len(TOOL_CATALOG) == 43
    assert len(discover_registered_tools()) == 43
    raw = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2]
            / "src"
            / "alba_one"
            / "mcp_servers"
            / "registry.yaml"
        ).read_text(encoding="utf-8")
    )
    registry_tools = {
        (name, tool) for name, spec in raw["servers"].items() for tool in spec["tools"]
    }
    assert registry_tools == set(TOOL_CATALOG)

    async def _exposed() -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for name in registry:
            server = create_mcp_server(name)
            out[name] = sorted(t.name for t in await server.list_tools())
        return out

    exposed = asyncio.run(_exposed())
    for name in registry:
        assert exposed[name] == sorted(catalog_tools_for(name)), name
    assert sum(len(v) for v in exposed.values()) == 43


def test_stdio_roundtrip_core_domain_external(mcp_env: Path) -> None:
    async def _run() -> None:
        core = MCPTransportExecutor(
            tenant_id="tenant_alba_demo",
            agent_role="retriever",
            transport_mode="stdio",
            timeout_seconds=60,
        )
        assert await core.list_tools("knowledge_base") == sorted(
            catalog_tools_for("knowledge_base")
        )
        kb = await core(
            "knowledge_base",
            "kb_search",
            {
                "tenant_id": "tenant_alba_demo",
                "query": "cold chain berth",
                "lang": "en",
                "top_k": 2,
            },
        )
        assert kb["transport"] == "stdio"
        assert kb["data"]["hits"], kb

        domain = MCPTransportExecutor(
            tenant_id="tenant_alba_demo",
            agent_role="hypothesis_generator",
            transport_mode="stdio",
            timeout_seconds=60,
        )
        delivery = await domain(
            "delivery_planning",
            "analyze_delivery_routes",
            {"tenant_id": "tenant_alba_demo", "lang": "en"},
        )
        assert delivery["data"]["route_code"] == "RTE-TYO-NGO-01"
        assert delivery["data"]["is_synthetic"] is True
        calc = await domain(
            "delivery_planning",
            "calculate_route_cost_jpy",
            {"tenant_id": "tenant_alba_demo", "distance_km": 350.0},
        )
        assert calc["tool_name"] == "calculate_route_cost_jpy"

        external = await domain(
            "papers",
            "search_papers",
            {"tenant_id": "tenant_alba_demo", "query": "cold chain", "lang": "en"},
        )
        assert external["data"]["is_synthetic"] is True
        assert external["data"]["provenance"]["mode"] == "fake"

    asyncio.run(_run())


def test_http_transport_and_bearer_auth(mcp_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    port = 18109
    monkeypatch.setenv("MCP_DELIVERY_PLANNING_PORT", str(port))
    env = {**os.environ, "PYTHONPATH": "apps/api/src:."}
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "alba_one.mcp_servers.delivery_planning.server",
            "--transport",
            "streamable-http",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=Path(__file__).resolve().parents[4],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 30
        result: dict[str, Any] | None = None
        last_error: Exception | None = None
        while time.time() < deadline and result is None:
            try:
                executor = MCPTransportExecutor(
                    tenant_id="tenant_alba_demo",
                    agent_role="hypothesis_generator",
                    transport_mode="streamable_http",
                    timeout_seconds=10,
                )
                result = asyncio.run(
                    executor(
                        "delivery_planning",
                        "analyze_delivery_routes",
                        {"tenant_id": "tenant_alba_demo", "lang": "en"},
                    )
                )
            except Exception as exc:  # server still starting
                last_error = exc
                time.sleep(0.5)
        assert result is not None, last_error
        assert result["data"]["sla_compliant"] is True

        bad = MCPTransportExecutor(
            tenant_id="tenant_alba_demo",
            agent_role="hypothesis_generator",
            transport_mode="streamable_http",
            bearer_token="wrong-token",
            timeout_seconds=10,
        )
        with pytest.raises(MCPTransportError):
            asyncio.run(
                bad(
                    "delivery_planning",
                    "analyze_delivery_routes",
                    {"tenant_id": "tenant_alba_demo", "lang": "en"},
                )
            )
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_tenant_isolation_and_write_gate(mcp_env: Path) -> None:
    # Demo synthetic data must not leak to another tenant.
    with pytest.raises(LookupError):
        invoke_mcp_tool(
            "delivery_planning",
            "analyze_delivery_routes",
            {"tenant_id": "tenant_other", "lang": "en"},
            bearer_token="dev-mcp-token",
        )

    # Write tool without approval is blocked by Layer 5.
    async def _write() -> None:
        executor = MCPTransportExecutor(
            tenant_id="tenant_alba_demo",
            agent_role="decision_judge",
            transport_mode="in_process_test",
        )
        with pytest.raises(MCPTransportError):
            await executor(
                "approvals",
                "request_approval",
                {"tenant_id": "tenant_alba_demo", "decision_id": "dec_demo_001"},
            )

    asyncio.run(_write())


def test_sql_guard_and_execution(mcp_env: Path) -> None:
    ok = invoke_mcp_tool(
        "sql_readonly",
        "query_view",
        {"tenant_id": "tenant_alba_demo", "sql": "SELECT * FROM v_kb_vessels_berths LIMIT 10"},
        bearer_token="dev-mcp-token",
    )
    assert ok["data"]["row_count"] >= 1
    assert all(r["tenant_id"] == "tenant_alba_demo" for r in ok["data"]["rows"])
    with pytest.raises(MCPToolExecutionError):
        invoke_mcp_tool(
            "sql_readonly",
            "query_view",
            {
                "tenant_id": "tenant_alba_demo",
                "sql": "SELECT * FROM v_kb_vessels_berths; DROP TABLE decisions",
            },
            bearer_token="dev-mcp-token",
        )


def test_ssrf_blocked(mcp_env: Path) -> None:
    async def _fetch() -> None:
        executor = MCPTransportExecutor(
            tenant_id="tenant_alba_demo",
            agent_role="hypothesis_generator",
            transport_mode="in_process_test",
        )
        with pytest.raises(MCPTransportError):
            await executor(
                "web_search",
                "fetch_page",
                {"tenant_id": "tenant_alba_demo", "url": "http://127.0.0.1:8000/admin"},
            )

    asyncio.run(_fetch())


def test_decision_graph_tool_calls_through_mcp_transport(mcp_env: Path) -> None:
    from alba_one.agents.decision_graph import build_decision_graph

    async def _run() -> dict[str, Any]:
        executor = MCPTransportExecutor(
            tenant_id="tenant_alba_demo",
            agent_role="hypothesis_generator",
            transport_mode="stdio",
            timeout_seconds=60,
        )
        graph = build_decision_graph(tool_executor=executor)
        return await graph.ainvoke(
            {
                "decision_id": "dec_step7_transport",
                "tenant_id": "tenant_alba_demo",
                "requester_id": "user_analyst_01",
                "question": "Should we berth the pharma reefer vessel at Tokyo during strong wind?",
                "workflow": "vessel_allocation",
                "lang": "en",
                "version": 1,
            },
            config={"configurable": {"thread_id": "dec_step7_transport"}, "recursion_limit": 50},
        )

    result = asyncio.run(_run())
    source_ids = {str(i.get("source_id")) for i in result.get("ledger_items", [])}
    assert any(s.startswith("delivery_planning.") for s in source_ids), source_ids
    assert result.get("total_tool_calls", 0) >= 4
