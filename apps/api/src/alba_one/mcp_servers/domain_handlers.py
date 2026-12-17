"""DB-backed handlers for ALBA ONE core/domain MCP servers (Step 7).

Every handler reads/writes the application database (same DB as the API)
through ``domain_data`` sync sessions. No hardcoded answers: demo-tenant
rows are labelled synthetic seed data; other tenants need real data
loaded, and missing records raise explicit errors.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import uuid
from collections.abc import Callable, Coroutine
from typing import Any, cast

from sqlalchemy import select, text

from alba_one.db.models import (
    ApprovalORM,
    DecisionORM,
    KBChunkORM,
    OntologyEntityORM,
    OutcomeORM,
    UserORM,
)
from alba_one.mcp_servers import domain_data
from alba_one.mcp_servers.domain_data import get_record, list_records, sync_session
from alba_one.memory.long_term import MEMORY_TYPES


def _run_async(coro: Coroutine[Any, Any, Any]) -> Any:
    """Run a coroutine from sync handler code (thread if a loop is running)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result: dict[str, Any] = {}

    def _target() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join(timeout=60)
    if "error" in result:
        raise result["error"]
    return result.get("value")


# ---------------------------------------------------------------------------
# knowledge_base -> Step 6 RetrievalService over the DB
# ---------------------------------------------------------------------------


async def _kb_search_async(args: dict[str, Any]) -> dict[str, Any]:
    from alba_one.core.config import get_settings
    from alba_one.db.seed import seed_demo_data
    from alba_one.db.session import create_engine_for_url, make_session_factory

    tenant_id = str(args["tenant_id"])
    engine = create_engine_for_url(
        domain_data.sync_database_url()
        .replace("sqlite://", "sqlite+aiosqlite://", 1)
        .replace("postgresql+psycopg://", "postgresql+psycopg://", 1)
    )
    try:
        factory = make_session_factory(engine)
        async with factory() as session:
            from alba_one.kb.service import RetrievalService

            svc = RetrievalService(session, get_settings())
            if tenant_id == domain_data.DEMO_TENANT and not domain_data.is_prod_like():
                docs = await svc.list_documents(tenant_id=tenant_id, caller_role="admin")
                if not docs:
                    await seed_demo_data(session)
                    await session.commit()
            result = await svc.search(
                tenant_id=tenant_id,
                caller_role=str(args.get("caller_role", "analyst")),
                query=str(args["query"]),
                lang=args.get("lang"),
                entity_type=args.get("entity_type"),
                top_k=int(args.get("top_k", 5)),
            )
            await session.commit()
            return {
                "tenant_id": tenant_id,
                "hits": result.get("hits", []),
                "provenance": result.get("provenance", {}),
            }
    finally:
        await engine.dispose()


def handle_kb_search(args: dict[str, Any]) -> dict[str, Any]:
    domain_data.ensure_seeded(str(args["tenant_id"]))
    return cast(dict[str, Any], _run_async(_kb_search_async(args)))


def handle_kb_get_chunk(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        row = session.scalar(
            select(KBChunkORM).where(
                KBChunkORM.tenant_id == tenant_id, KBChunkORM.id == str(args["chunk_id"])
            )
        )
        if row is None:
            raise LookupError(f"KB chunk '{args['chunk_id']}' not found for tenant.")
        return {
            "chunk_id": row.id,
            "document_id": row.document_id,
            "tenant_id": tenant_id,
            "text": row.text,
            "acl_tags": list(row.acl_tags),
            "entity_type": row.entity_type,
            "is_synthetic": bool(row.is_synthetic),
        }


def _entity_dict(row: OntologyEntityORM) -> dict[str, Any]:
    return {
        "entity_type": row.entity_type,
        "label_ja": row.label_ja,
        "label_en": row.label_en,
        "source_view": row.source_view,
        "acl_tags": list(row.acl_tags),
        "attributes": list(row.attributes),
        "authority_role": row.authority_role,
        "is_synthetic": bool(row.is_synthetic),
    }


def handle_kb_get_entity(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        row = session.scalar(
            select(OntologyEntityORM).where(
                OntologyEntityORM.tenant_id == tenant_id,
                OntologyEntityORM.entity_type == str(args["entity_type"]),
            )
        )
        if row is None:
            raise LookupError(f"Ontology entity '{args['entity_type']}' not found for tenant.")
        return _entity_dict(row)


def handle_kb_list_entities(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        rows = session.scalars(
            select(OntologyEntityORM).where(OntologyEntityORM.tenant_id == tenant_id)
        ).all()
        return {"tenant_id": tenant_id, "entities": [_entity_dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# sql_readonly -> guarded execution on DBA-approved views
# ---------------------------------------------------------------------------


def handle_sql_query_view(args: dict[str, Any]) -> dict[str, Any]:
    """Execute the Layer-5-sanitized SELECT on an allowlisted view.

    Tenant isolation is enforced by wrapping the query when it does not
    already filter on tenant_id, and binding the caller's tenant.
    """
    tenant_id = str(args["tenant_id"])
    sql = str(args["sql"]).strip().rstrip(";")
    max_rows = min(int(args.get("max_rows", 100)), 500)
    domain_data.ensure_seeded(tenant_id)
    engine = domain_data.get_sync_engine()
    if not engine.url.drivername.startswith("sqlite"):
        pass  # Postgres views come from migration 0006.
    else:
        domain_data.ensure_views(engine)
    limit_match = re.search(r"\bLIMIT\s+(\d+)\s*$", sql, re.IGNORECASE)
    if limit_match:
        sql = sql[: limit_match.start()].rstrip()
    if "tenant_id" not in sql.lower():
        sql = f"SELECT * FROM ({sql}) AS _alba_view WHERE tenant_id = :tenant_id"
        params: dict[str, Any] = {"tenant_id": tenant_id}
    elif ":tenant_id" in sql:
        params = {"tenant_id": tenant_id}
    else:
        # Literal tenant filter present: verify it matches the caller.
        literal = re.search(r"tenant_id\s*=\s*'([^']+)'", sql, re.IGNORECASE)
        if literal and literal.group(1) != tenant_id:
            raise PermissionError("SQL tenant filter does not match caller tenant.")
        params = {}
    sql = f"{sql} LIMIT {max_rows}"
    with engine.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL statement_timeout = 5000"))
        result = conn.execute(text(sql), params)
        rows = [dict(r) for r in result.mappings().all()]
    for row in rows:
        for key, value in list(row.items()):
            if not isinstance(value, (str, int, float, bool, type(None), list, dict)):
                row[key] = str(value)
    return {
        "sql_executed": sql,
        "statement_timeout_ms": 5000,
        "row_count": len(rows),
        "rows": rows,
        "tenant_id": tenant_id,
    }


# ---------------------------------------------------------------------------
# departments / approvals / decision_history (DB)
# ---------------------------------------------------------------------------


def handle_department_metrics(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    dept = str(args["department"]).lower()
    record = get_record(tenant_id, "department_metrics", dept)
    period = str(args.get("period", record.pop("period", "2026-Q3")))
    is_synthetic = record.pop("is_synthetic", False)
    source = record.pop("source", "")
    return {
        "tenant_id": tenant_id,
        "department": dept,
        "period": period,
        "metrics": record,
        "is_synthetic": is_synthetic,
        "source": source,
    }


def handle_department_signoff(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    decision_id = str(args.get("decision_id", ""))
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        stmt = select(ApprovalORM).where(ApprovalORM.tenant_id == tenant_id)
        if decision_id:
            stmt = stmt.where(ApprovalORM.decision_id == decision_id)
        row = session.scalars(stmt.order_by(ApprovalORM.created_at.desc())).first()
        if row is None:
            return {
                "tenant_id": tenant_id,
                "department": str(args["department"]),
                "decision_id": decision_id,
                "signoff_status": "pending",
                "reviewer_role": f"{args['department']}_lead",
            }
        status = {
            "approve": "approved",
            "approve_with_conditions": "approved_with_conditions",
            "reject": "rejected",
        }.get(row.action, row.action)
        return {
            "tenant_id": tenant_id,
            "department": str(args["department"]),
            "decision_id": row.decision_id,
            "signoff_status": status,
            "reviewer_role": row.approver_role or f"{args['department']}_lead",
            "is_synthetic": bool(row.is_synthetic),
        }


def handle_request_approval(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    decision_id = str(args["decision_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        decision = session.scalar(
            select(DecisionORM).where(
                DecisionORM.tenant_id == tenant_id, DecisionORM.id == decision_id
            )
        )
        if decision is None:
            raise LookupError(f"Decision '{decision_id}' not found for tenant.")
        existing = session.scalars(
            select(ApprovalORM).where(
                ApprovalORM.tenant_id == tenant_id,
                ApprovalORM.decision_id == decision_id,
                ApprovalORM.action == "request",
            )
        ).first()
        if existing is not None:
            return {
                "approval_id": existing.id,
                "decision_id": decision_id,
                "tenant_id": tenant_id,
                "status": "pending",
                "approver_role": existing.approver_role,
                "conditions": [],
            }
        approver_id = str(args.get("approver_id", "user_director_01"))
        if session.get(UserORM, approver_id) is None:
            session.add(
                UserORM(
                    id=approver_id,
                    tenant_id=tenant_id,
                    email=f"{approver_id}@example.invalid",
                    display_name_ja=approver_id,
                    display_name_en=approver_id,
                    role="approver",
                )
            )
            session.flush()
        approval_id = f"apr_{uuid.uuid4().hex[:12]}"
        session.add(
            ApprovalORM(
                id=approval_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                approver_id=approver_id,
                action="request",
                reason=str(args.get("reason", "Approval requested via MCP")),
                approver_role=str(args.get("approver_role", "Director")),
                is_synthetic=bool(decision.is_synthetic),
                event_json={"status": "pending", "conditions": list(args.get("conditions", []))},
            )
        )
        session.commit()
        return {
            "approval_id": approval_id,
            "decision_id": decision_id,
            "tenant_id": tenant_id,
            "status": "pending",
            "approver_role": str(args.get("approver_role", "Director")),
            "conditions": list(args.get("conditions", [])),
        }


def _approval_dict(row: ApprovalORM) -> dict[str, Any]:
    status = (row.event_json or {}).get("status") or {
        "request": "pending",
        "approve": "approved",
        "approve_with_conditions": "approved_with_conditions",
        "reject": "rejected",
    }.get(row.action, row.action)
    return {
        "approval_id": row.id,
        "decision_id": row.decision_id,
        "tenant_id": row.tenant_id,
        "status": status,
        "approver_role": row.approver_role,
        "conditions": list((row.event_json or {}).get("conditions", [])),
        "is_synthetic": bool(row.is_synthetic),
    }


def handle_check_approval_status(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        row = session.scalars(
            select(ApprovalORM)
            .where(
                ApprovalORM.tenant_id == tenant_id,
                ApprovalORM.decision_id == str(args["decision_id"]),
            )
            .order_by(ApprovalORM.created_at.desc())
        ).first()
        if row is None:
            return {
                "approval_id": "",
                "decision_id": str(args["decision_id"]),
                "tenant_id": tenant_id,
                "status": "not_requested",
            }
        return _approval_dict(row)


def handle_list_pending_approvals(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        rows = session.scalars(
            select(ApprovalORM).where(
                ApprovalORM.tenant_id == tenant_id, ApprovalORM.action == "request"
            )
        ).all()
        items = [_approval_dict(r) for r in rows]
        return {"tenant_id": tenant_id, "pending_count": len(items), "items": items}


def _decision_match(row: DecisionORM, query: str) -> float:
    haystack = f"{row.query_text} {row.rationale or ''} {row.workflow_domain}".lower()
    tokens = [t for t in re.split(r"\s+", query.lower()) if len(t) > 1]
    if not tokens:
        return 0.0
    hits = sum(1 for t in tokens if t in haystack)
    # Japanese queries have no spaces: fall back to substring overlap.
    if hits == 0 and query.strip():
        grams = {query[i : i + 2] for i in range(len(query) - 1)}
        hits = sum(1 for g in grams if g in haystack)
        return round(hits / max(len(grams), 1), 4)
    return round(hits / len(tokens), 4)


def handle_search_similar_decisions(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    query = str(args["query"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        rows = session.scalars(select(DecisionORM).where(DecisionORM.tenant_id == tenant_id)).all()
        scored = sorted(
            ((_decision_match(r, query), r) for r in rows), key=lambda pair: pair[0], reverse=True
        )
        matches: list[dict[str, Any]] = []
        for score, row in scored[: int(args.get("top_k", 5))]:
            if score <= 0 and matches:
                continue
            outcome = session.scalars(
                select(OutcomeORM).where(
                    OutcomeORM.tenant_id == tenant_id, OutcomeORM.decision_id == row.id
                )
            ).first()
            matches.append(
                {
                    "decision_id": row.id,
                    "title": row.query_text,
                    "similarity": score,
                    "status": row.status,
                    "outcome_score": (outcome.record_json or {}).get("outcome_score")
                    if outcome
                    else None,
                    "is_synthetic": bool(row.is_synthetic),
                }
            )
        return {"tenant_id": tenant_id, "query": query, "matches": matches}


def handle_get_decision_record(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    domain_data.ensure_seeded(tenant_id)
    with sync_session() as session:
        row = session.scalar(
            select(DecisionORM).where(
                DecisionORM.tenant_id == tenant_id, DecisionORM.id == str(args["decision_id"])
            )
        )
        if row is None:
            raise LookupError(f"Decision '{args['decision_id']}' not found for tenant.")
        approval = session.scalars(
            select(ApprovalORM)
            .where(ApprovalORM.tenant_id == tenant_id, ApprovalORM.decision_id == row.id)
            .order_by(ApprovalORM.created_at.desc())
        ).first()
        outcome = session.scalars(
            select(OutcomeORM).where(
                OutcomeORM.tenant_id == tenant_id, OutcomeORM.decision_id == row.id
            )
        ).first()
        return {
            "tenant_id": tenant_id,
            "decision_id": row.id,
            "chosen_hypothesis": (row.record_json or {}).get(
                "chosen_hypothesis", row.rationale or ""
            ),
            "approval_status": _approval_dict(approval)["status"] if approval else row.status,
            "outcome_review": outcome.measured_result if outcome else None,
            "is_synthetic": bool(row.is_synthetic),
        }


# ---------------------------------------------------------------------------
# experiment_tracking / benchmark_registry (MLflow adapter or DB records)
# ---------------------------------------------------------------------------


def _mlflow() -> Any | None:
    if os.getenv("MLFLOW_TRACKING_URI"):
        from alba_one.mcp_servers.adapters import MLflowAdapter

        return MLflowAdapter()
    return None


def handle_list_experiments(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    adapter = _mlflow()
    if adapter is not None:
        return cast(dict[str, Any], adapter.list_experiments(tenant_id))
    records = list_records(tenant_id, "experiments")
    return {
        "tenant_id": tenant_id,
        "source": "db_domain_records",
        "experiments": [
            {
                "experiment_id": r["record_key"],
                "name": r.get("name", ""),
                "status": r.get("status", ""),
                "is_synthetic": r["is_synthetic"],
            }
            for r in records
        ],
    }


def handle_get_run(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    adapter = _mlflow()
    if adapter is not None:
        return cast(
            dict[str, Any],
            adapter.get_run(
                str(args["experiment_id"]), run_id=args.get("run_id"), tenant_id=tenant_id
            ),
        )
    record = get_record(tenant_id, "experiments", str(args["experiment_id"]))
    return {
        "tenant_id": tenant_id,
        "experiment_id": str(args["experiment_id"]),
        "metrics": record.get("metrics", {}),
        "status": record.get("status", ""),
        "is_synthetic": record["is_synthetic"],
        "source": record["source"],
    }


def handle_compare_runs(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    adapter = _mlflow()
    if adapter is not None:
        return cast(
            dict[str, Any],
            adapter.compare_runs(str(args["baseline_id"]), str(args["candidate_id"]), tenant_id),
        )
    base = get_record(tenant_id, "experiments", str(args["baseline_id"])).get("metrics", {})
    cand = get_record(tenant_id, "experiments", str(args["candidate_id"])).get("metrics", {})
    deltas = {f"{k}_delta": round(float(cand[k]) - float(base[k]), 6) for k in cand if k in base}
    regression = (
        deltas.get("ndcg_at_10_delta", 0) < -0.01
        or deltas.get("hallucination_rate_delta", 0) > 0.005
    )
    return {
        "tenant_id": tenant_id,
        "baseline_id": str(args["baseline_id"]),
        "candidate_id": str(args["candidate_id"]),
        "deltas": {**deltas, "regression_detected": regression},
        "source": "db_domain_records",
    }


def handle_get_model_versions(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    adapter = _mlflow()
    if adapter is not None:
        return cast(
            dict[str, Any], adapter.get_model_versions(str(args["model_family"]), tenant_id)
        )
    records = [
        r
        for r in list_records(tenant_id, "model_versions")
        if r.get("model_family") == str(args["model_family"])
    ]
    return {
        "tenant_id": tenant_id,
        "model_family": str(args["model_family"]),
        "versions": [
            {
                "version_tag": r["record_key"],
                "stage": r.get("stage", ""),
                "is_synthetic": r["is_synthetic"],
            }
            for r in records
        ],
    }


def handle_release_readiness(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    adapter = _mlflow()
    if adapter is not None:
        return cast(
            dict[str, Any],
            adapter.get_release_readiness_summary(
                str(args["version_tag"]), tenant_id, run_id=args.get("run_id")
            ),
        )
    version = get_record(tenant_id, "model_versions", str(args["version_tag"]))
    bench = get_record(tenant_id, "benchmark_results", str(args["version_tag"]))
    scores = bench.get("scores", {})
    safety = (
        bool(version.get("safety_eval_passed"))
        and float(scores.get("safety_refusal_accuracy", 0)) >= 0.99
    )
    ready = safety and float(scores.get("jp_contract_qa_f1", 0)) >= 0.85
    return {
        "tenant_id": tenant_id,
        "version_tag": str(args["version_tag"]),
        "ready_for_canary": ready,
        "safety_eval_passed": safety,
        "required_approver_role": "AI Governance Lead",
        "checks": {"scores": scores, "stage": version.get("stage")},
        "is_synthetic": version["is_synthetic"],
        "source": version["source"],
    }


def handle_benchmark_results(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    record = get_record(tenant_id, "benchmark_results", str(args["version_tag"]))
    return {
        "tenant_id": tenant_id,
        "version_tag": str(args["version_tag"]),
        "suite": record.get("suite", ""),
        "scores": record.get("scores", {}),
        "is_synthetic": record["is_synthetic"],
        "source": record["source"],
    }


def handle_compare_regressions(args: dict[str, Any]) -> dict[str, Any]:
    tenant_id = str(args["tenant_id"])
    base = get_record(tenant_id, "benchmark_results", str(args["baseline_tag"])).get("scores", {})
    cand = get_record(tenant_id, "benchmark_results", str(args["candidate_tag"])).get("scores", {})
    deltas = {k: round(float(cand[k]) - float(base[k]), 6) for k in cand if k in base}
    blocking = any(v < -0.01 for v in deltas.values())
    return {
        "tenant_id": tenant_id,
        "baseline_tag": str(args["baseline_tag"]),
        "candidate_tag": str(args["candidate_tag"]),
        "has_blocking_regression": blocking,
        "deltas": deltas,
        "summary": (
            "Blocking regression detected."
            if blocking
            else "No blocking regression across benchmark scores."
        ),
    }


# ---------------------------------------------------------------------------
# memory -> MemoryService (Step 8: policy/PII/TTL/supersede + Mem0 wiring)
# ---------------------------------------------------------------------------


def _memory_service() -> Any:
    """Build the configured MemoryService over the MCP sync DB sessions.

    ``sync_session`` is a ``@contextmanager`` generator; `DbMemoryAdapter`
    accepts it (and plain sessionmakers) as its session factory.
    """
    from alba_one.core.config import get_settings
    from alba_one.memory.factory import build_memory_service

    return build_memory_service(get_settings(), session_factory=sync_session)


def _memory_dict(item: Any) -> dict[str, Any]:
    return {
        "memory_id": item.memory_id,
        "tenant_id": item.tenant_id,
        "user_id": item.user_id,
        "team_id": item.team_id,
        "memory_type": item.memory_type,
        "topic_key": item.topic_key,
        "topic": item.topic_key,
        "content": item.content,
        "lang": item.lang,
        "approval_id": item.approval_id,
        "user_confirmed": item.user_confirmed,
        "superseded_by": item.superseded_by,
        "source_decision_id": item.source_decision_id,
        "source_outcome_id": item.source_outcome_id,
        "provider": item.provider,
        "provider_memory_id": item.provider_memory_id,
        "created_at_epoch": item.created_at_epoch,
        "expires_at_epoch": item.expires_at_epoch,
        "metadata": dict(item.metadata or {}),
        "is_synthetic": bool((item.metadata or {}).get("is_synthetic", False)),
    }


def handle_memory_search(args: dict[str, Any]) -> dict[str, Any]:
    items = _memory_service().search_memories(
        tenant_id=str(args["tenant_id"]),
        user_id=str(args["user_id"]),
        query=str(args["query"]),
        team_id=args.get("team_id"),
        top_k=int(args.get("top_k", 5)),
    )
    return {"items": [_memory_dict(item) for item in items]}


def handle_memory_list(args: dict[str, Any]) -> dict[str, Any]:
    items = _memory_service().list_my_memories(
        tenant_id=str(args["tenant_id"]),
        user_id=str(args["user_id"]),
        team_id=args.get("team_id"),
    )
    return {"items": [_memory_dict(item) for item in items]}


def handle_memory_delete(args: dict[str, Any]) -> dict[str, Any]:
    memory_id = str(args["memory_id"])
    try:
        deleted = _memory_service().delete_memory(
            tenant_id=str(args["tenant_id"]),
            user_id=str(args["user_id"]),
            memory_id=memory_id,
        )
    except PermissionError:
        # Another user's / tenant's memory: keep the {deleted, memory_id}
        # tool contract and delete nothing.
        deleted = False
    return {"deleted": bool(deleted), "memory_id": memory_id}


def handle_memory_propose(args: dict[str, Any]) -> dict[str, Any]:
    memory_type = str(args.get("memory_type", "approved_decision_fact"))
    if memory_type not in MEMORY_TYPES:
        raise ValueError(f"Unknown memory_type: {memory_type!r}")
    tenant_id, user_id = str(args["tenant_id"]), str(args["user_id"])
    domain_data.ensure_seeded(tenant_id)
    # Through MemoryService: write gate, secret block, PII scrubbing, TTL and
    # supersede are enforced before anything reaches the adapter/provider.
    item = _memory_service().propose_memory(
        tenant_id=tenant_id,
        user_id=user_id,
        memory_type=memory_type,
        topic_key=str(args.get("topic_key", "general")),
        content=str(args["content"]),
        lang=str(args.get("lang", "ja")),
        team_id=args.get("team_id"),
        approval_id=args.get("approval_id"),
        user_confirmed=bool(args.get("user_confirmed", False)),
        ttl_seconds=args.get("ttl_seconds"),
        metadata=args.get("metadata") if isinstance(args.get("metadata"), dict) else None,
        source_decision_id=args.get("source_decision_id"),
        source_outcome_id=args.get("source_outcome_id"),
    )
    return _memory_dict(item)


DOMAIN_TOOL_HANDLERS: dict[tuple[str, str], Callable[[dict[str, Any]], dict[str, Any]]] = {
    ("knowledge_base", "kb_search"): handle_kb_search,
    ("knowledge_base", "kb_get_chunk"): handle_kb_get_chunk,
    ("knowledge_base", "kb_get_entity"): handle_kb_get_entity,
    ("knowledge_base", "kb_list_entities"): handle_kb_list_entities,
    ("sql_readonly", "query_view"): handle_sql_query_view,
    ("departments", "get_department_metrics"): handle_department_metrics,
    ("departments", "get_signoff_status"): handle_department_signoff,
    ("approvals", "request_approval"): handle_request_approval,
    ("approvals", "check_approval_status"): handle_check_approval_status,
    ("approvals", "list_pending"): handle_list_pending_approvals,
    ("experiment_tracking", "list_experiments"): handle_list_experiments,
    ("experiment_tracking", "get_run"): handle_get_run,
    ("experiment_tracking", "compare_runs"): handle_compare_runs,
    ("experiment_tracking", "get_model_versions"): handle_get_model_versions,
    ("experiment_tracking", "get_release_readiness_summary"): handle_release_readiness,
    ("benchmark_registry", "get_benchmark_results"): handle_benchmark_results,
    ("benchmark_registry", "compare_regressions"): handle_compare_regressions,
    ("decision_history", "search_similar_decisions"): handle_search_similar_decisions,
    ("decision_history", "get_decision_record"): handle_get_decision_record,
    ("memory", "search_memories"): handle_memory_search,
    ("memory", "list_my_memories"): handle_memory_list,
    ("memory", "delete_memory"): handle_memory_delete,
    ("memory", "propose_memory"): handle_memory_propose,
}
