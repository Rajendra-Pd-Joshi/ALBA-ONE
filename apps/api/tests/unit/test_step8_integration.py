"""Step 8 integration: spans persisted, metrics DB-backed, memory reused.

Full lifecycle over HTTP on tmp SQLite: create -> approve -> outcome ->
steward write-back (memory through policy gate, local_db labelled) ->
later decision retrieves the approved lesson as memory context with
provenance. Metrics/ops/quality/prometheus read persisted spans.
LangSmith tracing off; no live calls.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import _bootstrap  # noqa: F401
import pytest

from alba_one.cache.rate_limit import _LIMITER_CACHE
from alba_one.core.config import get_settings
from alba_one.db.session import reset_engine_for_tests
from alba_one.observability.service import reset_recorder_for_tests

BASE_ENV = {
    "APP_ENV": "test",
    "AUTH_STUB_ENABLED": "true",
    "MAIN_MODEL": "gpt-4o-2024-08-06",
    "JUDGE_MODEL": "gpt-4o-2024-08-06",
    "EVAL_JUDGE_MODEL": "claude-3-5-sonnet-20241022",
    "EMBEDDING_MODEL": "text-embedding-3-large",
    "EMBEDDING_DIMENSIONS": "1536",
    "GATEWAY_BASE_URL": "https://api.portkey.ai/v1",
    "GATEWAY_API_KEY": "test",
    "OPENAI_API_KEY": "test",
    "PINECONE_API_KEY": "test",
    "PINECONE_INDEX_NAME": "alba-one-kb",
    "COHERE_API_KEY": "test",
    "REDIS_URL": "memory://",
    "AWS_REGION": "ap-northeast-1",
    "BEDROCK_GUARDRAIL_ID": "gr-test",
    "BEDROCK_GUARDRAIL_VERSION": "1",
    "MEM0_API_KEY": "test",
    "LANGSMITH_API_KEY": "test",
    "LANGSMITH_TRACING": "false",
    "MEMORY_MODE": "local_db",
    "MCP_TRANSPORT_MODE": "in_process_test",
    "SEED_DEMO_DATA_ON_STARTUP": "true",
}


def _headers(user: str, role: str, tenant: str = "tenant_alba_demo") -> dict[str, str]:
    payload = {"sub": user, "tenant_id": tenant, "role": role, "lang": "en"}
    token = (
        "x." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".sig"
    )
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    env = {**BASE_ENV, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/alba.db"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    reset_engine_for_tests()
    reset_recorder_for_tests()
    _LIMITER_CACHE.clear()
    from fastapi.testclient import TestClient

    from alba_one.api.main import create_app
    from alba_one.mcp_servers import domain_data

    domain_data.reset_engine_for_tests()
    try:
        with TestClient(create_app()) as client:
            yield client
    finally:
        get_settings.cache_clear()
        reset_engine_for_tests()
        reset_recorder_for_tests()
        _LIMITER_CACHE.clear()
        domain_data.reset_engine_for_tests()


def _create(client: Any, query: str) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/decisions",
        json={"query": query, "workflow_domain": "delivery_planning", "language": "en"},
        headers=_headers("analyst1", "analyst"),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_spans_metrics_and_memory_reuse_over_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        decision = _create(client, "Should we prioritize route TYO-OI-B3 delivery tomorrow?")
        decision_id = decision["decision_id"]
        assert decision["trace_id"]
        assert decision["spans"], "graph must record spans"
        phases = {s["phase_step"] for s in decision["spans"]}
        assert {"retrieve", "hypothesis", "judge"} <= phases

        # Metrics read persisted spans (not process memory).
        m = client.get(
            f"/api/v1/metrics/decisions/{decision_id}",
            headers=_headers("analyst1", "analyst"),
        )
        assert m.status_code == 200, m.text
        assert m.json()["metrics"]["span_count"] >= 5
        assert m.json()["trace_ids"] == [decision["trace_id"]]

        rec = decision["recommendation"]
        approved = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json={
                "action": "approve",
                "rationale": "approved",
                "recommendation_id": rec["recommendation_id"],
                "recommendation_hash": rec["recommendation_hash"],
                "expected_version": rec["version"],
            },
            headers=_headers("approver1", "approver"),
        )
        assert approved.status_code == 202, approved.text

        hyp_id = decision["hypotheses"][0]["hypothesis_id"]
        outcome_resp = client.post(
            f"/api/v1/decisions/{decision_id}/outcomes",
            json={
                "actual_kpis": {},
                "hypothesis_outcomes": {hyp_id: {"label": "confirmed", "rationale": "worked"}},
                "variance_reason": "cold-chain SLA held with buffer",
                "topic_key": "delivery_sla_buffer",
            },
            headers=_headers("approver1", "approver"),
        )
        assert outcome_resp.status_code == 201, outcome_resp.text
        outcome = outcome_resp.json()

        writeback = client.post(
            f"/api/v1/outcomes/{outcome['outcome_id']}/write-back",
            json={
                "statement_ja": "配送SLAにはバッファを確保すると遅延が減る",
                "statement_en": "Keeping a delivery SLA buffer reduces cold-chain delays",
            },
            headers=_headers("steward1", "knowledge_steward"),
        )
        assert writeback.status_code == 200, writeback.text
        assert writeback.json()["memory_id"]

        # Later decision retrieves approved lesson as memory context.
        later = _create(client, "How should we plan delivery SLA buffer for cold-chain routes?")
        memory_context = later.get("memory_context") or []
        assert memory_context, "approved lesson must be retrieved as memory"
        mem = memory_context[0]
        assert mem["source_decision_id"] == decision_id
        assert mem["source_outcome_id"] == outcome["outcome_id"]
        assert mem["provider"] in ("local_db", "in_memory")

        # Ops / quality / prometheus from persisted spans.
        ops = client.get("/api/v1/metrics/ops", headers=_headers("analyst1", "analyst"))
        assert ops.status_code == 200, ops.text
        assert ops.json()["ops"]["span_count"] > 0
        assert ops.json()["memory_mode"] == "local_db"

        quality = client.get("/api/v1/metrics/quality", headers=_headers("analyst1", "analyst"))
        assert quality.status_code == 200, quality.text
        assert quality.json()["memory_items"] >= 1
        assert quality.json()["lessons_active"] >= 1

        prom = client.get("/api/v1/metrics/prometheus", headers=_headers("analyst1", "analyst"))
        assert prom.status_code == 200, prom.text
        assert "alba_one_spans_total" in prom.text
        assert "alba_one_decision_latency_ms_bucket" in prom.text
        assert "alba_one_tenant_daily_cost_usd" in prom.text

        summary = client.get(
            "/api/v1/metrics/summary?group_by=stage",
            headers=_headers("analyst1", "analyst"),
        )
        assert summary.status_code == 200, summary.text
        assert summary.json()["summary"]["total_spans"] > 0

        # Cross-tenant metrics are empty, not leaked.
        other = client.get(
            "/api/v1/metrics/ops", headers=_headers("analyst2", "analyst", tenant="tenant_other")
        )
        assert other.status_code == 200
        assert other.json()["ops"]["span_count"] == 0

        health = client.get("/health/deep")
        assert health.status_code == 200, health.text
        names = {c["name"] for c in health.json()["components"]}
        assert {"memory", "langsmith", "otel"} <= names
