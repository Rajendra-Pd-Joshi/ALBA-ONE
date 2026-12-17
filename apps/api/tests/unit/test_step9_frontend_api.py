"""Step 9: UI session/outcomes-list/memory endpoints over HTTP (tmp SQLite)."""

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
from .test_step8_integration import BASE_ENV


def _headers(user: str, role: str, tenant: str = "tenant_alba_demo") -> dict[str, str]:
    payload = {"sub": user, "tenant_id": tenant, "role": role, "lang": "en"}
    token = (
        "x." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".sig"
    )
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    env = {**BASE_ENV, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/step9.db"}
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


def test_me_outcomes_list_and_memory_are_tenant_scoped(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        me = client.get("/api/v1/me", headers=_headers("approver1", "approver"))
        assert me.status_code == 200, me.text
        body = me.json()
        assert body["tenant_id"] == "tenant_alba_demo"
        assert body["role"] == "approver"
        assert "decisions:approve" in body["permissions"]
        assert body["auth_mode"] == "dev_stub"  # labelled; refused in prod by startup checks

        # Dev-stub mode (development/test only; startup refuses it in
        # staging/production) defaults identity — the web proxy enforces
        # session-cookie presence with 401 before forwarding.
        anon = client.get("/api/v1/me")
        assert anon.status_code == 200 and anon.json()["auth_mode"] == "dev_stub"

        outcomes = client.get("/api/v1/outcomes", headers=_headers("viewer1", "viewer"))
        assert outcomes.status_code == 200, outcomes.text
        assert isinstance(outcomes.json()["items"], list)

        memory = client.get("/api/v1/memory", headers=_headers("viewer1", "viewer"))
        assert memory.status_code == 200, memory.text
        assert memory.json()["memory_mode"] == "local_db"
        assert isinstance(memory.json()["items"], list)

        # Real outcome appears in steward list (Outcome Review page).
        created = client.post(
            "/api/v1/decisions",
            json={
                "query": "Should we prioritize route TYO-OI-B3 delivery tomorrow?",
                "workflow_domain": "delivery_planning",
                "language": "en",
            },
            headers=_headers("analyst1", "analyst"),
        )
        assert created.status_code == 201, created.text
        dec = created.json()
        rec = dec["recommendation"]
        approved = client.post(
            f"/api/v1/approvals/{dec['decision_id']}/decide",
            json={
                "action": "approve",
                "rationale": "ok",
                "recommendation_id": rec["recommendation_id"],
                "recommendation_hash": rec["recommendation_hash"],
                "expected_version": rec["version"],
            },
            headers=_headers("approver1", "approver"),
        )
        assert approved.status_code == 202, approved.text
        hyp = dec["hypotheses"][0]["hypothesis_id"]
        outcome = client.post(
            f"/api/v1/decisions/{dec['decision_id']}/outcomes",
            json={
                "actual_kpis": {},
                "hypothesis_outcomes": {hyp: {"label": "confirmed", "rationale": "ok"}},
                "variance_reason": "held",
            },
            headers=_headers("approver1", "approver"),
        )
        assert outcome.status_code == 201, outcome.text
        steward_list = client.get(
            "/api/v1/outcomes", headers=_headers("steward1", "knowledge_steward")
        )
        assert steward_list.status_code == 200, steward_list.text
        assert any(
            o["outcome_id"] == outcome.json()["outcome_id"] for o in steward_list.json()["items"]
        )

        # Cross-tenant: other tenant sees no demo outcomes/memory.
        other = client.get(
            "/api/v1/outcomes", headers=_headers("v2", "viewer", tenant="tenant_other")
        )
        assert other.status_code == 200
        assert other.json()["items"] == []
