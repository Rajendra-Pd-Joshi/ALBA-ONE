"""DB-backed domain data for MCP servers (Step 7).

MCP server processes are separate from the API: they read/write the same
database through a sync SQLAlchemy engine derived from ``DATABASE_URL``.
Domain facts (department metrics, benchmarks, experiments, delivery
routes, staff shifts, vessel berths, model versions) live in the
tenant-scoped ``mcp_domain_records`` table. The demo tenant is seeded
with clearly labelled synthetic rows (``is_synthetic=true``,
``source='synthetic_seed_step7'``); real company data is a user gate
and replaces those rows. In staging/production no synthetic seeding
happens and a missing record is an explicit error, never a hardcoded
answer.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from alba_one.db.base import Base
from alba_one.db.models import (
    ApprovalORM,
    DecisionORM,
    MCPDomainRecordORM,
    OutcomeORM,
    TenantORM,
    UserORM,
)

DEMO_TENANT = "tenant_alba_demo"
SYNTHETIC_SOURCE = "synthetic_seed_step7"

_engine: Engine | None = None
_factory: sessionmaker[Session] | None = None


def app_env() -> str:
    return (os.getenv("APP_ENV") or "development").strip().lower()


def is_prod_like() -> bool:
    return app_env() in ("staging", "production")


def sync_database_url(url: str | None = None) -> str:
    raw = (url or os.getenv("DATABASE_URL") or "sqlite:///./alba_one_mcp.db").strip()
    if raw.startswith("sqlite+aiosqlite://"):
        return "sqlite://" + raw[len("sqlite+aiosqlite://") :]
    if raw.startswith("postgresql+asyncpg://"):
        return "postgresql+psycopg://" + raw[len("postgresql+asyncpg://") :]
    if raw.startswith("postgres://"):
        return "postgresql+psycopg://" + raw[len("postgres://") :]
    if raw.startswith("postgresql://"):
        return "postgresql+psycopg://" + raw[len("postgresql://") :]
    return raw


def get_sync_engine() -> Engine:
    global _engine, _factory
    if _engine is None:
        url = sync_database_url()
        kwargs: dict[str, Any] = {"pool_pre_ping": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        _engine = create_engine(url, **kwargs)
        _factory = sessionmaker(bind=_engine, expire_on_commit=False)
        if url.startswith("sqlite") and not is_prod_like():
            # Local/test only: same create_all policy as the API (Step 3).
            Base.metadata.create_all(_engine)
            ensure_views(_engine)
    return _engine


def reset_engine_for_tests() -> None:
    global _engine, _factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _factory = None


@contextmanager
def sync_session() -> Iterator[Session]:
    get_sync_engine()
    assert _factory is not None
    with _factory() as session:
        yield session


_VIEW_QUERIES = {
    "v_kb_companies": (
        "SELECT tenant_id, entity_type AS source_pk, label_ja, label_en, "
        "authority_role, is_synthetic FROM ontology_entities"
    ),
    "v_kb_delivery_routes": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'delivery_routes'"
    ),
    "v_kb_vessels_berths": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'vessel_berths'"
    ),
    "v_kb_staff_shifts": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'staff_shifts'"
    ),
    "v_kb_ml_model_releases": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'model_versions'"
    ),
}


def ensure_views(engine: Engine) -> None:
    """Create DBA-approved read-only views if missing (SQLite local/test).

    Postgres gets the same views from Alembic migration 0006.
    """
    with engine.begin() as conn:
        for name, query in _VIEW_QUERIES.items():
            conn.execute(text(f"CREATE VIEW IF NOT EXISTS {name} AS {query}"))


# ---------------------------------------------------------------------------
# Labelled synthetic seed (demo tenant, non-production only)
# ---------------------------------------------------------------------------

_SEED: list[tuple[str, str, dict[str, Any]]] = [
    (
        "department_metrics",
        "finance",
        {
            "budget_utilization_pct": 84.2,
            "reallocation_cap_jpy": 5_000_000,
            "currency": "JPY",
            "period": "2026-Q3",
        },
    ),
    (
        "department_metrics",
        "hr",
        {
            "article36_monthly_limit_hours": 45.0,
            "max_current_overtime_hours": 41.5,
            "compliant": True,
            "period": "2026-Q3",
        },
    ),
    (
        "department_metrics",
        "ops",
        {"on_time_berth_rate_pct": 94.8, "cold_chain_sla_breaches": 0, "period": "2026-Q3"},
    ),
    (
        "department_metrics",
        "legal_compliance",
        {"isms_status": "ISO/IEC 27001 certified", "pending_audits": 0, "period": "2026-Q3"},
    ),
    (
        "department_metrics",
        "sales",
        {"pharma_tier1_accounts": 12, "sla_penalty_exposure_jpy": 0, "period": "2026-Q3"},
    ),
    (
        "department_metrics",
        "engineering",
        {"canary_error_rate_pct": 0.12, "p95_latency_ms": 420.0, "period": "2026-Q3"},
    ),
    (
        "benchmark_results",
        "ALBA-NEPTUNE-V2.4",
        {
            "suite": "alba_internal_maritime_v2",
            "scores": {
                "jp_contract_qa_f1": 0.914,
                "en_logistics_qa_f1": 0.928,
                "safety_refusal_accuracy": 0.995,
            },
        },
    ),
    (
        "benchmark_results",
        "ALBA-NEPTUNE-V2.3",
        {
            "suite": "alba_internal_maritime_v2",
            "scores": {
                "jp_contract_qa_f1": 0.890,
                "en_logistics_qa_f1": 0.905,
                "safety_refusal_accuracy": 0.995,
            },
        },
    ),
    (
        "experiments",
        "exp_neptune_v24",
        {
            "name": "ALBA-NEPTUNE-V2.4-Routing",
            "status": "completed",
            "model_family": "ALBA-NEPTUNE",
            "version_tag": "ALBA-NEPTUNE-V2.4",
            "metrics": {"ndcg_at_10": 0.892, "p95_latency_ms": 385.0, "hallucination_rate": 0.008},
        },
    ),
    (
        "experiments",
        "exp_neptune_v23",
        {
            "name": "ALBA-NEPTUNE-V2.3-Baseline",
            "status": "completed",
            "model_family": "ALBA-NEPTUNE",
            "version_tag": "ALBA-NEPTUNE-V2.3",
            "metrics": {"ndcg_at_10": 0.861, "p95_latency_ms": 410.0, "hallucination_rate": 0.011},
        },
    ),
    (
        "model_versions",
        "ALBA-NEPTUNE-V2.3",
        {"model_family": "ALBA-NEPTUNE", "stage": "Production", "safety_eval_passed": True},
    ),
    (
        "model_versions",
        "ALBA-NEPTUNE-V2.4",
        {"model_family": "ALBA-NEPTUNE", "stage": "Staging", "safety_eval_passed": True},
    ),
    (
        "delivery_routes",
        "RTE-TYO-NGO-01",
        {
            "route_code": "RTE-TYO-NGO-01",
            "cold_chain_2_to_8c_available": True,
            "estimated_transit_hours": 5.5,
            "sla_limit_hours": 6.0,
            "distance_km": 350.0,
            "backup_route": "RTE-YOK-NGO-02",
            "historical_transit_hours": [5.1, 5.4, 5.8, 6.2, 5.5, 5.3, 6.4, 5.2, 5.6, 5.7],
        },
    ),
    (
        "delivery_routes",
        "RTE-YOK-NGO-02",
        {
            "route_code": "RTE-YOK-NGO-02",
            "cold_chain_2_to_8c_available": True,
            "estimated_transit_hours": 6.1,
            "sla_limit_hours": 7.0,
            "distance_km": 380.0,
            "backup_route": "RTE-TYO-NGO-01",
            "historical_transit_hours": [5.9, 6.0, 6.3, 6.1, 6.4, 5.8, 6.2, 6.0, 6.5, 5.9],
        },
    ),
    (
        "staff_shifts",
        "TYO",
        {
            "port_code": "TYO",
            "certified_cold_chain_operators_on_shift": 6,
            "current_monthly_overtime_hours": 38.5,
            "article36_monthly_limit_hours": 45.0,
        },
    ),
    (
        "staff_shifts",
        "YOK",
        {
            "port_code": "YOK",
            "certified_cold_chain_operators_on_shift": 4,
            "current_monthly_overtime_hours": 41.0,
            "article36_monthly_limit_hours": 45.0,
        },
    ),
    (
        "vessel_berths",
        "VSL-SAKURA-01",
        {
            "vessel_code": "VSL-SAKURA-01",
            "assigned_berth": "TYO-B3",
            "berth_depth_meters": 14.5,
            "vessel_draft_meters": 12.8,
            "tide_offset_meters": 0.2,
            "priority_cargo": "Pharma Cold-Chain Reefer (2-8C)",
        },
    ),
    (
        "deployment_status",
        "production",
        {
            "environment": "production",
            "active_model_version": "ALBA-NEPTUNE-V2.3",
            "canary_model_version": "ALBA-NEPTUNE-V2.4",
            "canary_traffic_pct": 10,
            "healthy": True,
        },
    ),
    (
        "deployment_status",
        "staging",
        {
            "environment": "staging",
            "active_model_version": "ALBA-NEPTUNE-V2.4",
            "canary_model_version": None,
            "canary_traffic_pct": 0,
            "healthy": True,
        },
    ),
]


def seed_synthetic_domain_data(
    session: Session, tenant_id: str = DEMO_TENANT, *, include_demo_decision: bool = True
) -> int:
    """Idempotently seed labelled synthetic domain rows + demo decision."""
    if is_prod_like() or tenant_id != DEMO_TENANT:
        return 0
    if os.getenv("MCP_DOMAIN_SEED_SYNTHETIC", "true").strip().lower() in ("0", "false", "no"):
        return 0
    count = 0
    if session.get(TenantORM, tenant_id) is None:
        session.add(
            TenantORM(id=tenant_id, name_ja="ALBAデモ", name_en="ALBA Demo", is_synthetic=True)
        )
        session.flush()
    for user_id, role in (
        ("user_analyst_01", "analyst"),
        ("usr_tanaka_01", "analyst"),
        ("user_director_01", "approver"),
    ):
        if session.get(UserORM, user_id) is None:
            session.add(
                UserORM(
                    id=user_id,
                    tenant_id=tenant_id,
                    email=f"{user_id}@example.invalid",
                    display_name_ja=user_id,
                    display_name_en=user_id,
                    role=role,
                )
            )
    session.flush()
    for domain, key, payload in _SEED:
        existing = session.scalar(
            select(MCPDomainRecordORM).where(
                MCPDomainRecordORM.tenant_id == tenant_id,
                MCPDomainRecordORM.domain == domain,
                MCPDomainRecordORM.record_key == key,
            )
        )
        if existing is None:
            session.add(
                MCPDomainRecordORM(
                    id=f"{tenant_id}:{domain}:{key}",
                    tenant_id=tenant_id,
                    domain=domain,
                    record_key=key,
                    payload_json=payload,
                    source=SYNTHETIC_SOURCE,
                    is_synthetic=True,
                )
            )
            count += 1
    if include_demo_decision and session.get(DecisionORM, "dec_demo_001") is None:
        session.add(
            DecisionORM(
                id="dec_demo_001",
                tenant_id=tenant_id,
                user_id="user_analyst_01",
                workflow_domain="vessel_allocation",
                query_text="東京港 医薬品定温コンテナ 強風時 着岸優先ルール",
                status="approved_with_conditions",
                state="approved",
                is_synthetic=True,
                verdict="recommend_approve",
                rationale="Berth VSL-SAKURA-01 at TYO-B3 with refrigerated truck standby",
                conditions=["Monitor gust wind speed every 30 minutes at Berth TYO-B3."],
                record_json={
                    "decision_id": "dec_demo_001",
                    "tenant_id": tenant_id,
                    "requester_id": "user_analyst_01",
                    "question": "東京港 医薬品定温コンテナ 強風時 着岸優先ルール",
                    "workflow": "vessel_allocation",
                    "lang": "ja",
                    "state": "approved",
                    "version": 1,
                    "is_synthetic": True,
                    "chosen_hypothesis": "H1: Berth VSL-SAKURA-01 at TYO-B3",
                },
            )
        )
        session.flush()
        session.add(
            ApprovalORM(
                id="apr_demo_001",
                tenant_id=tenant_id,
                decision_id="dec_demo_001",
                approver_id="user_director_01",
                action="approve_with_conditions",
                reason="Synthetic demo approval",
                approver_role="Port Operations Director",
                is_synthetic=True,
                event_json={"status": "approved_with_conditions"},
            )
        )
        session.add(
            OutcomeORM(
                id="out_demo_001",
                tenant_id=tenant_id,
                decision_id="dec_demo_001",
                measured_result="SLA met with 0 cold-chain excursions; cost delta +420,000 JPY.",
                variance_reason="Gust monitoring kept berth operations within threshold.",
                reviewed_by="user_director_01",
                is_synthetic=True,
                record_json={
                    "outcome_id": "out_demo_001",
                    "decision_id": "dec_demo_001",
                    "outcome_score": 0.94,
                    "is_synthetic": True,
                },
            )
        )
        count += 1
    session.commit()
    return count


def ensure_seeded(tenant_id: str) -> None:
    if tenant_id == DEMO_TENANT and not is_prod_like():
        with sync_session() as session:
            seed_synthetic_domain_data(session, tenant_id)


def get_record(tenant_id: str, domain: str, key: str) -> dict[str, Any]:
    ensure_seeded(tenant_id)
    with sync_session() as session:
        row = session.scalar(
            select(MCPDomainRecordORM).where(
                MCPDomainRecordORM.tenant_id == tenant_id,
                MCPDomainRecordORM.domain == domain,
                MCPDomainRecordORM.record_key == key,
            )
        )
        if row is None:
            raise LookupError(
                f"No {domain} record '{key}' for tenant '{tenant_id}' "
                "(real company data not loaded; synthetic seed is demo-tenant only)."
            )
        return {
            **dict(row.payload_json),
            "is_synthetic": bool(row.is_synthetic),
            "source": row.source,
        }


def list_records(tenant_id: str, domain: str) -> list[dict[str, Any]]:
    ensure_seeded(tenant_id)
    with sync_session() as session:
        rows = session.scalars(
            select(MCPDomainRecordORM)
            .where(
                MCPDomainRecordORM.tenant_id == tenant_id,
                MCPDomainRecordORM.domain == domain,
            )
            .order_by(MCPDomainRecordORM.record_key)
        ).all()
        return [
            {
                "record_key": r.record_key,
                **dict(r.payload_json),
                "is_synthetic": bool(r.is_synthetic),
                "source": r.source,
            }
            for r in rows
        ]
