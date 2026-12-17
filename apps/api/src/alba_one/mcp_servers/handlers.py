"""Server-side MCP tool dispatch (`mcp_servers/handlers.py`, Step 7).

This module runs *inside* each MCP server process: the FastMCP server
factory calls :func:`invoke_mcp_tool` after transport auth, and contract
tests call it as an in-process test double. The decision planner/API
must NOT call it directly — they go through
``alba_one.mcp_client.client.MCPTransportExecutor`` (real MCP transport).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from alba_one.mcp_servers import external_providers as ext
from alba_one.mcp_servers.adapters import DeploymentStatusAdapter
from alba_one.mcp_servers.base import MCPServerAuditRuntime
from alba_one.mcp_servers.calculator_handlers import CALCULATOR_TOOL_HANDLERS
from alba_one.mcp_servers.document_extraction.extractor import extract_document
from alba_one.mcp_servers.domain_data import get_record
from alba_one.mcp_servers.domain_handlers import DOMAIN_TOOL_HANDLERS

_RUNTIMES: dict[str, MCPServerAuditRuntime] = {}


def get_server_runtime(server_name: str) -> MCPServerAuditRuntime:
    """Return or create the `MCPServerAuditRuntime` singleton for `server_name`."""
    if server_name not in _RUNTIMES:
        _RUNTIMES[server_name] = MCPServerAuditRuntime(server_name)
    return _RUNTIMES[server_name]


# ---------------------------------------------------------------------------
# Domain analyze tools: persisted records + deterministic calculators
# ---------------------------------------------------------------------------


def handle_delivery_planning(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    route = get_record(tenant_id, "delivery_routes", str(args.get("route_code", "RTE-TYO-NGO-01")))
    transit = float(route["estimated_transit_hours"])
    sla = float(route.get("sla_limit_hours", 6.0))
    return {
        "tenant_id": tenant_id,
        "route_code": route["route_code"],
        "cold_chain_2_to_8c_available": bool(route["cold_chain_2_to_8c_available"]),
        "estimated_transit_hours": transit,
        "sla_limit_hours": sla,
        "sla_compliant": transit <= sla,
        "recommended_backup_route": route.get("backup_route"),
        "distance_km": route.get("distance_km"),
        "is_synthetic": route["is_synthetic"],
        "source": route["source"],
    }


def handle_staffing(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    shift = get_record(tenant_id, "staff_shifts", str(args.get("port_code", "TYO")).upper())
    current = float(shift["current_monthly_overtime_hours"])
    limit = float(shift.get("article36_monthly_limit_hours", 45.0))
    return {
        "tenant_id": tenant_id,
        "port_code": shift["port_code"],
        "certified_cold_chain_operators_on_shift": int(
            shift["certified_cold_chain_operators_on_shift"]
        ),
        "article36_overtime_remaining_hours": round(limit - current, 2),
        "article36_compliant": current <= limit,
        "is_synthetic": shift["is_synthetic"],
        "source": shift["source"],
    }


def handle_vessel_allocation(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    berth = get_record(tenant_id, "vessel_berths", str(args.get("vessel_code", "VSL-SAKURA-01")))
    depth = float(berth["berth_depth_meters"])
    draft = float(berth["vessel_draft_meters"])
    tide = float(berth.get("tide_offset_meters", 0.0))
    return {
        "tenant_id": tenant_id,
        "vessel_code": berth["vessel_code"],
        "assigned_berth": berth["assigned_berth"],
        "max_draft_meters": depth,
        "vessel_draft_meters": draft,
        "ukc_margin_meters": round(depth + tide - draft, 3),
        "berth_feasible": depth + tide >= draft,
        "priority_cargo": berth.get("priority_cargo"),
        "is_synthetic": berth["is_synthetic"],
        "source": berth["source"],
    }


def handle_document_extraction(args: dict[str, Any]) -> dict[str, Any]:
    import os

    if not os.getenv("DOCUMENT_EXTRACTION_ROOT") and os.getenv(
        "APP_ENV", "development"
    ).strip().lower() not in ("staging", "production"):
        # Dev/test default: labelled synthetic seed documents in-repo.
        from alba_one.kb.indexer import find_repo_root

        os.environ["DOCUMENT_EXTRACTION_ROOT"] = str(
            find_repo_root() / "infra" / "seed" / "documents"
        )
    uri = str(args["uri"])
    root = os.getenv("DOCUMENT_EXTRACTION_ROOT", "")
    if root and uri.startswith("file:///"):
        from pathlib import Path

        relative = uri[len("file:///") :]
        if (Path(root) / relative).is_file():
            uri = relative
    result = extract_document(
        uri,
        content_base64=args.get("content_base64"),
        format_hint=args.get("format_hint"),
    )
    return {"tenant_id": str(args["tenant_id"]), "uri": str(args["uri"]), **result}


def handle_deployment_status(args: dict[str, Any]) -> dict[str, Any]:
    return DeploymentStatusAdapter().get_environment_status(
        str(args["environment"]), str(args["tenant_id"])
    )


# ---------------------------------------------------------------------------
# External tools: provider clients (fake labelled, forbidden in prod)
# ---------------------------------------------------------------------------


def _lang(args: dict[str, Any]) -> str:
    return "ja" if str(args.get("lang", "ja")) == "ja" else "en"


def handle_web_search(args: dict[str, Any]) -> dict[str, Any]:
    return ext.search_web(
        str(args["query"]), lang=_lang(args), max_results=int(args.get("max_results", 5))
    )


def handle_fetch_page(args: dict[str, Any]) -> dict[str, Any]:
    return ext.fetch_page(str(args["url"]), lang=_lang(args))


def handle_news_search(args: dict[str, Any]) -> dict[str, Any]:
    return ext.search_news(
        str(args["query"]), lang=_lang(args), max_results=int(args.get("max_results", 5))
    )


def handle_competitor_intel(args: dict[str, Any]) -> dict[str, Any]:
    return ext.track_competitor_releases(str(args["query"]), lang=_lang(args))


def handle_model_benchmarks(args: dict[str, Any]) -> dict[str, Any]:
    return ext.lookup_public_benchmarks(str(args["query"]), lang=_lang(args))


def handle_papers(args: dict[str, Any]) -> dict[str, Any]:
    return ext.search_papers(
        str(args["query"]), lang=_lang(args), max_results=int(args.get("max_results", 5))
    )


def handle_github_releases(args: dict[str, Any]) -> dict[str, Any]:
    return ext.list_repo_releases(str(args["repo"]), lang=_lang(args))


def handle_market_data(args: dict[str, Any]) -> dict[str, Any]:
    return ext.get_market_indices(str(args["index_code"]), lang=_lang(args))


def handle_weather_marine(args: dict[str, Any]) -> dict[str, Any]:
    return ext.get_port_weather(str(args["port_code"]), lang=_lang(args))


def handle_regulatory_jp(args: dict[str, Any]) -> dict[str, Any]:
    return ext.lookup_jp_regulation(str(args["topic"]), lang=_lang(args))


ALL_TOOL_HANDLERS: dict[tuple[str, str], Callable[[dict[str, Any]], dict[str, Any]]] = {
    **DOMAIN_TOOL_HANDLERS,
    **CALCULATOR_TOOL_HANDLERS,
    ("delivery_planning", "analyze_delivery_routes"): handle_delivery_planning,
    ("staffing", "analyze_staff_shifts"): handle_staffing,
    ("vessel_allocation", "analyze_berth_allocation"): handle_vessel_allocation,
    ("document_extraction", "extract_onprem_document"): handle_document_extraction,
    ("deployment_status", "get_environment_status"): handle_deployment_status,
    ("web_search", "search_web"): handle_web_search,
    ("web_search", "fetch_page"): handle_fetch_page,
    ("news_search", "search_news"): handle_news_search,
    ("competitor_intel", "track_competitor_releases"): handle_competitor_intel,
    ("model_benchmarks", "lookup_public_benchmarks"): handle_model_benchmarks,
    ("papers", "search_papers"): handle_papers,
    ("github_releases", "list_repo_releases"): handle_github_releases,
    ("market_data", "get_market_indices"): handle_market_data,
    ("weather_marine", "get_port_weather"): handle_weather_marine,
    ("regulatory_jp", "lookup_jp_regulation"): handle_regulatory_jp,
}


def invoke_mcp_tool(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    bearer_token: str | None = None,
    approval_id: str | None = None,
    user_confirmed: bool = False,
    outbound_query_policy: str = "generalize",
    simulated_latency_ms: float = 0.0,
) -> dict[str, Any]:
    """Server-side guarded dispatch (inside the MCP server process / tests).

    Planner/API code must use MCP transport instead of calling this.
    """
    rt = get_server_runtime(server_name)
    handler = ALL_TOOL_HANDLERS.get((server_name, tool_name))
    if handler is None:
        raise LookupError(f"Unknown MCP tool {server_name}.{tool_name}")
    return rt.invoke_guarded(
        tool_name,
        arguments,
        handler,
        bearer_token=bearer_token,
        approval_id=approval_id,
        user_confirmed=user_confirmed,
        outbound_query_policy=outbound_query_policy,
        simulated_latency_ms=simulated_latency_ms,
    )
