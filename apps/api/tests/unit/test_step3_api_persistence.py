"""Step 3 regression tests: HTTP lifecycle, DB persistence, restart proof.

Runs the real FastAPI app (TestClient) against a temporary SQLite file DB —
the same ORM/repository code as Postgres, with JSON instead of pgvector
storage. Postgres itself is unverified in this VM (no Docker/Postgres).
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

# NOTE: alba_one.api.main is imported lazily inside _client(). Importing it at
# module level loads the real `mcp` package (via kb server), which collides
# with the tests/mcp package name during pytest collection of the full suite.
from alba_one.cache.rate_limit import _LIMITER_CACHE
from alba_one.core.config import get_settings
from alba_one.db.base import EmbeddingVector
from alba_one.db.session import reset_engine_for_tests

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
    "SEED_DEMO_DATA_ON_STARTUP": "true",
}


def _headers(user: str, role: str, tenant: str = "tenant_alba_demo") -> dict[str, str]:
    payload = {"sub": user, "tenant_id": tenant, "role": role, "lang": "en"}
    token = (
        "x." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".sig"
    )
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra_env: str) -> Iterator[Any]:
    env = {**BASE_ENV, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/alba.db", **extra_env}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    reset_engine_for_tests()
    _LIMITER_CACHE.clear()
    from fastapi.testclient import TestClient

    from alba_one.api.main import create_app

    try:
        with TestClient(create_app()) as client:
            yield client
    finally:
        get_settings.cache_clear()
        reset_engine_for_tests()
        _LIMITER_CACHE.clear()


def _create_decision(client: Any) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/decisions",
        json={
            "query": "Should we prioritize route TYO-OI-B3 delivery tomorrow?",
            "workflow_domain": "delivery_planning",
            "language": "en",
        },
        headers=_headers("analyst1", "analyst"),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_full_lifecycle_over_http_and_restart_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        # Seed loader ran on startup; KB status is DB-backed.
        kb = client.get("/api/v1/kb/status", headers=_headers("analyst1", "analyst"))
        assert kb.status_code == 200
        assert kb.json()["total_documents"] == 26
        assert kb.json()["total_chunks"] == 33
        assert kb.json()["storage"] == "database"

        decision = _create_decision(client)  # regression: was HTTP 500 (asyncio.run)
        assert decision["state"] == "awaiting_approval"
        decision_id = decision["decision_id"]
        rec = decision["recommendation"]

        approve_body = {
            "action": "approve",
            "rationale": "approved after review",
            "recommendation_id": rec["recommendation_id"],
            "recommendation_hash": rec["recommendation_hash"],
            "expected_version": rec["version"],
        }
        approved = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json=approve_body,
            headers={**_headers("approver1", "approver"), "Idempotency-Key": "key-1"},
        )
        assert approved.status_code == 202, approved.text
        assert approved.json()["state"] == "approved"

        # Idempotent replay returns the same approval, no duplicate event.
        replay = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json=approve_body,
            headers={**_headers("approver1", "approver"), "Idempotency-Key": "key-1"},
        )
        assert replay.status_code == 202
        assert replay.json()["approval_id"] == approved.json()["approval_id"]

        # Same key, different payload -> 409.
        conflict = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json={**approve_body, "action": "reject"},
            headers={**_headers("approver1", "approver"), "Idempotency-Key": "key-1"},
        )
        assert conflict.status_code == 409

        hyp_id = decision["hypotheses"][0]["hypothesis_id"]
        outcome_resp = client.post(
            f"/api/v1/decisions/{decision_id}/outcomes",
            json={
                "actual_kpis": {},
                "hypothesis_outcomes": {hyp_id: {"label": "confirmed", "rationale": "worked"}},
                "variance_reason": "on plan",
            },
            headers=_headers("approver1", "approver"),
        )
        assert outcome_resp.status_code == 201, outcome_resp.text
        outcome = outcome_resp.json()

        writeback = client.post(
            f"/api/v1/outcomes/{outcome['outcome_id']}/write-back",
            json={"statement_ja": "教訓テスト", "statement_en": "Lesson test"},
            headers=_headers("steward1", "knowledge_steward"),
        )
        assert writeback.status_code == 200, writeback.text
        assert writeback.json()["status"] == "written_back"
        assert writeback.json()["kb_chunks_indexed"] == 2
        assert writeback.json()["memory_id"]

        kb_after = client.get("/api/v1/kb/status", headers=_headers("analyst1", "analyst"))
        assert kb_after.json()["total_documents"] == 28  # + ja/en lesson docs

    # --- Restart: brand-new app instance against the same DB file. ---
    with _client(tmp_path, monkeypatch) as client:
        fetched = client.get(
            f"/api/v1/decisions/{decision_id}", headers=_headers("viewer1", "viewer")
        )
        assert fetched.status_code == 200
        assert fetched.json()["state"] == "outcome_reviewed"

        fetched_outcome = client.get(
            f"/api/v1/outcomes/{outcome['outcome_id']}", headers=_headers("viewer1", "viewer")
        )
        assert fetched_outcome.status_code == 200
        assert fetched_outcome.json()["proposed_lesson"]["status"] == "active"

        listed = client.get("/api/v1/decisions", headers=_headers("analyst1", "analyst"))
        listed_ids = [d["decision_id"] for d in listed.json()["items"]]
        # The created decision persists across restart. The labelled
        # synthetic demo decision (dec_demo_001, seeded by MCP domain
        # handlers in shared-DB test envs) may also be listed.
        assert decision_id in listed_ids
        assert set(listed_ids) <= {decision_id, "dec_demo_001"}

        # Seed on restart is idempotent: counts unchanged (28 docs incl. lesson).
        kb = client.get("/api/v1/kb/status", headers=_headers("analyst1", "analyst"))
        assert kb.json()["total_documents"] == 28


def test_permissions_tenant_isolation_and_error_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        decision = _create_decision(client)
        decision_id = decision["decision_id"]

        # Viewer cannot create; analyst cannot approve; steward cannot create.
        for user, role in (("viewer1", "viewer"), ("steward1", "knowledge_steward")):
            resp = client.post(
                "/api/v1/decisions", json={"query": "x"}, headers=_headers(user, role)
            )
            assert resp.status_code == 403
            assert resp.json()["error"]["code"] == "UNAUTHORIZED"
            assert resp.json()["detail"]["message_en"]

        rec = decision["recommendation"]
        resp = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json={
                "action": "approve",
                "rationale": "ok",
                "recommendation_id": rec["recommendation_id"],
                "recommendation_hash": rec["recommendation_hash"],
                "expected_version": rec["version"],
            },
            headers=_headers("analyst1", "analyst"),
        )
        assert resp.status_code == 403

        # Cross-tenant reads are 404 (no existence leak), list is empty.
        other = _headers("analyst2", "analyst", tenant="tenant_other")
        assert client.get(f"/api/v1/decisions/{decision_id}", headers=other).status_code == 404
        assert client.get("/api/v1/decisions", headers=other).json()["items"] == []
        assert client.get("/api/v1/kb/status", headers=other).json()["total_documents"] == 0

        # Validation errors use the same envelope (missing query -> 422, not 500).
        bad = client.post("/api/v1/decisions", json={}, headers=_headers("analyst1", "analyst"))
        assert bad.status_code == 422
        assert bad.json()["error"]["code"] == "VALIDATION_ERROR"

        # Unknown decision approve/outcome -> 404, not 500.
        missing = client.post(
            "/api/v1/approvals/dec_missing/decide",
            json={
                "action": "approve",
                "recommendation_id": "rec_x",
                "recommendation_hash": "h",
                "expected_version": 1,
            },
            headers=_headers("approver1", "approver"),
        )
        assert missing.status_code == 404


def test_rate_limit_and_cors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _client(
        tmp_path,
        monkeypatch,
        RATE_LIMIT_USER_BURST="1",
        RATE_LIMIT_USER_RPM="1",
        RATE_LIMIT_TENANT_BURST="100",
        RATE_LIMIT_TENANT_RPM="6000",
    ) as client:
        first = client.post(
            "/api/v1/decisions",
            json={"query": "first decision question"},
            headers=_headers("analyst1", "analyst"),
        )
        assert first.status_code == 201
        second = client.post(
            "/api/v1/decisions",
            json={"query": "second decision question"},
            headers=_headers("analyst1", "analyst"),
        )
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"

        preflight = client.options(
            "/api/v1/decisions",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert preflight.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_alembic_migration_head_on_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Migration chain 0001->0006 applies cleanly (SQLite dialect)."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    db_path = tmp_path / "migrated.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    root = Path(__file__).resolve().parents[4]
    cfg = Config(str(root / "apps" / "api" / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "apps" / "api" / "alembic"))
    command.upgrade(cfg, "head")

    engine = create_engine(f"sqlite:///{db_path}")
    tables = set(inspect(engine).get_table_names())
    for expected in (
        "decisions",
        "approvals",
        "outcomes",
        "lessons",
        "decision_outbox",
        "idempotency_keys",
        "memory_items",
        "decision_checkpoints",
        "kb_chunks",
        "spans",
        "mcp_domain_records",
    ):
        assert expected in tables
    chunk_cols = {c["name"] for c in inspect(engine).get_columns("kb_chunks")}
    assert {"embedding", "entity_type", "metadata_json"} <= chunk_cols
    decision_cols = {c["name"] for c in inspect(engine).get_columns("decisions")}
    assert {"state", "version", "record_json"} <= decision_cols
    views = set(inspect(engine).get_view_names())
    assert {
        "v_kb_companies",
        "v_kb_delivery_routes",
        "v_kb_vessels_berths",
        "v_kb_staff_shifts",
        "v_kb_ml_model_releases",
    } <= views
    engine.dispose()


def test_embedding_vector_type_processors() -> None:
    """pgvector bind/result processors round-trip list[float]."""
    from alba_one.db.base import _PgVectorType

    pg_type = _PgVectorType()
    assert pg_type.get_col_spec() == "vector"
    bind = pg_type.bind_processor(dialect=None)  # type: ignore[arg-type]
    result = pg_type.result_processor(dialect=None, coltype=None)  # type: ignore[arg-type]
    assert bind([0.1, -2.0]) == "[0.1,-2.0]"
    assert result("[0.1,-2.0]") == [0.1, -2.0]
    assert bind(None) is None
    assert result(None) is None
    assert isinstance(EmbeddingVector(), EmbeddingVector)
