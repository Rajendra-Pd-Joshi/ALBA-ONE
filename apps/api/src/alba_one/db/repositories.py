"""Tenant-scoped async repositories (Step 3 persistence).

Every query carries ``tenant_id``; cross-tenant reads return ``None`` (the API
maps that to 404, never leaking existence). Domain services still operate on
plain record dicts — repositories round-trip those dicts through normalized
columns + a ``record_json`` snapshot so the exact API record survives restart
while state/version/workflow stay queryable.

Callers own the transaction: repositories flush, endpoints commit.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.db.base import select_for_tenant
from alba_one.db.models import (
    ApprovalORM,
    DecisionCheckpointORM,
    DecisionORM,
    DecisionRunMetricsORM,
    GuardrailEventORM,
    HypothesisORM,
    IdempotencyORM,
    KBChunkORM,
    KBDocumentORM,
    LessonORM,
    LLMCallORM,
    MemoryItemORM,
    OutboxORM,
    OutcomeORM,
    SpanORM,
    TenantORM,
    UserORM,
)


async def ensure_tenant_user(
    session: AsyncSession,
    *,
    tenant_id: str,
    user_id: str,
    role: str,
    lang: str,
) -> None:
    """Upsert tenant + user rows so FK-bearing records can be inserted.

    Identity comes from verified auth claims; the DB row is a local mirror
    (display names are placeholders until a user directory sync exists).
    """
    tenant = await session.get(TenantORM, tenant_id)
    if tenant is None:
        session.add(
            TenantORM(
                id=tenant_id,
                name_ja=tenant_id,
                name_en=tenant_id,
                isms_enforced=True,
                is_synthetic=tenant_id == "tenant_alba_demo",
            )
        )
        await session.flush()
    user = await session.get(UserORM, user_id)
    if user is None:
        session.add(
            UserORM(
                id=user_id,
                tenant_id=tenant_id,
                lang=lang,
                email=f"{user_id}@users.alba-one.invalid",
                display_name_ja=user_id,
                display_name_en=user_id,
                role=role,
            )
        )
        await session.flush()
    elif user.tenant_id != tenant_id:
        raise PermissionError(
            f"User '{user_id}' belongs to tenant '{user.tenant_id}', not '{tenant_id}'."
        )


def _decision_columns(record: dict[str, Any]) -> dict[str, Any]:
    rec = record.get("recommendation") or {}
    return {
        "user_id": str(record["requester_id"]),
        "workflow_domain": str(record.get("workflow", "delivery_planning")),
        "query_text": str(record.get("question", "")),
        "status": str(record.get("state", "awaiting_approval")),
        "state": str(record.get("state", "awaiting_approval")),
        "verdict": rec.get("verdict"),
        "version": int(record.get("version", 1)),
        "evidence_loops_used": int(record.get("evidence_loops_used", 0)),
        "options_compared": [
            str(h.get("option_label") or h.get("hypothesis_id", ""))
            for h in record.get("hypotheses", [])
        ],
        "rationale": rec.get("rationale_en") or rec.get("rationale_ja"),
        "conditions": [str(c.get("description", "")) for c in record.get("tracked_conditions", [])],
        "cited_hypothesis_ids": [str(x) for x in rec.get("cited_hypothesis_ids", [])],
        "context_json": {"stored_calculators": record.get("stored_calculators", {})},
        "record_json": copy.deepcopy(record),
        "lang": str(record.get("lang", "ja")),
    }


async def save_decision_record(
    session: AsyncSession, record: dict[str, Any], *, requester_role: str = "analyst"
) -> None:
    """Upsert a decision record + its hypotheses (tenant-scoped)."""
    tenant_id = str(record["tenant_id"])
    await ensure_tenant_user(
        session,
        tenant_id=tenant_id,
        user_id=str(record["requester_id"]),
        role=requester_role,
        lang=str(record.get("lang", "ja")),
    )
    decision_id = str(record["decision_id"])
    existing = await session.get(DecisionORM, decision_id)
    cols = _decision_columns(record)
    if existing is None:
        session.add(DecisionORM(id=decision_id, tenant_id=tenant_id, **cols))
    else:
        if existing.tenant_id != tenant_id:
            raise PermissionError(f"Decision '{decision_id}' belongs to another tenant.")
        for key, value in cols.items():
            setattr(existing, key, value)
    await session.flush()

    await session.execute(
        delete(HypothesisORM).where(
            HypothesisORM.decision_id == decision_id,
            HypothesisORM.tenant_id == tenant_id,
        )
    )
    for hyp in record.get("hypotheses", []):
        conf = hyp.get("confidence") or {}
        session.add(
            HypothesisORM(
                # Hypothesis ids (H1/H2/H_BASELINE) repeat per decision.
                id=f"{decision_id}:{hyp.get('hypothesis_id', '')}",
                tenant_id=tenant_id,
                lang=str(record.get("lang", "ja")),
                decision_id=decision_id,
                statement=str(hyp.get("statement_en") or hyp.get("statement_ja") or ""),
                stance=str(hyp.get("stance", "neutral")),
                rationale=str(hyp.get("rationale_en") or hyp.get("rationale_ja") or ""),
                evidence_json=list(hyp.get("evidence", [])),
                assumptions=list(hyp.get("assumptions", [])),
                risks=list(hyp.get("risks", [])),
                confidence_score=float(conf.get("score", hyp.get("confidence_score", 0.0))),
                confidence_json=dict(conf) if isinstance(conf, dict) else {},
            )
        )
    await session.flush()


async def get_decision_record(
    session: AsyncSession, *, tenant_id: str, decision_id: str
) -> dict[str, Any] | None:
    stmt = select_for_tenant(DecisionORM, tenant_id).where(DecisionORM.id == decision_id)
    row = cast("DecisionORM | None", (await session.execute(stmt)).scalar_one_or_none())
    if row is None:
        return None
    record = copy.deepcopy(row.record_json or {})
    if not record:
        record = {
            "decision_id": row.id,
            "tenant_id": row.tenant_id,
            "requester_id": row.user_id,
            "question": row.query_text,
            "workflow": row.workflow_domain,
            "lang": row.lang,
            "state": row.state,
            "version": row.version,
            "evidence_loops_used": row.evidence_loops_used,
            "hypotheses": [],
            "recommendation": {},
            "stored_calculators": (row.context_json or {}).get("stored_calculators", {}),
            "tracked_conditions": [],
        }
    for key, value in (
        ("decision_id", row.id),
        ("tenant_id", row.tenant_id),
        ("requester_id", row.user_id),
        ("question", row.query_text),
        ("workflow", row.workflow_domain),
        ("lang", row.lang),
    ):
        record.setdefault(key, value)
    # Normalized columns win over snapshot for state/version (single source).
    record["state"] = row.state
    record["version"] = row.version
    record["evidence_loops_used"] = row.evidence_loops_used
    return record


async def list_decision_records(
    session: AsyncSession, *, tenant_id: str, limit: int = 100
) -> list[dict[str, Any]]:
    stmt = (
        select_for_tenant(DecisionORM, tenant_id)
        .order_by(DecisionORM.created_at.desc())
        .limit(limit)
    )
    rows = cast("list[DecisionORM]", (await session.execute(stmt)).scalars().all())
    out: list[dict[str, Any]] = []
    for row in rows:
        record = copy.deepcopy(row.record_json or {})
        for key, value in (
            ("decision_id", row.id),
            ("tenant_id", row.tenant_id),
            ("requester_id", row.user_id),
            ("question", row.query_text),
            ("workflow", row.workflow_domain),
            ("lang", row.lang),
        ):
            record.setdefault(key, value)
        record["state"] = row.state
        record["version"] = row.version
        out.append(record)
    return out


async def save_approval_and_outbox(
    session: AsyncSession,
    *,
    event: dict[str, Any],
    outbox: dict[str, Any],
    approver_role: str,
    lang: str,
) -> None:
    """Persist append-only approval event + outbox row + resume checkpoint."""
    tenant_id = str(event["tenant_id"])
    await ensure_tenant_user(
        session,
        tenant_id=tenant_id,
        user_id=str(event["approver_id"]),
        role=approver_role,
        lang=lang,
    )
    if await session.get(ApprovalORM, str(event["approval_id"])) is None:
        session.add(
            ApprovalORM(
                id=str(event["approval_id"]),
                tenant_id=tenant_id,
                lang=lang,
                decision_id=str(event["decision_id"]),
                approver_id=str(event["approver_id"]),
                approver_role=str(event.get("approver_role", approver_role)),
                action=str(event["action"]),
                reason=str(event.get("rationale", "")),
                edited_conditions=list(event.get("conditions", [])),
                questions=list(event.get("questions", [])),
                diverged_from_recommendation=bool(event.get("diverged_from_recommendation")),
                recommendation_id=str(event.get("recommendation_id", "")),
                recommendation_hash=str(event.get("recommendation_hash", "")),
                expected_version=int(event.get("expected_version", 0)),
                ledger_snapshot_id=str(event.get("ledger_snapshot_id", "")),
                gates_applied=list(event.get("gates_applied", [])),
                event_json=copy.deepcopy(event),
            )
        )
    completed = outbox.get("status") == "completed"
    existing_outbox = await session.get(OutboxORM, str(outbox["outbox_id"]))
    if existing_outbox is None:
        session.add(
            OutboxORM(
                id=str(outbox["outbox_id"]),
                tenant_id=tenant_id,
                lang=lang,
                decision_id=str(outbox["decision_id"]),
                approval_id=str(outbox["approval_id"]),
                target_state=str(outbox["target_state"]),
                resume_payload=dict(outbox.get("resume_payload", {})),
                status=str(outbox.get("status", "pending")),
                attempt_count=int(outbox.get("attempt_count", 0)),
                last_error=outbox.get("last_error"),
                completed_at=datetime.now(UTC) if completed else None,
            )
        )
    else:
        existing_outbox.status = str(outbox.get("status", existing_outbox.status))
        existing_outbox.attempt_count = int(outbox.get("attempt_count", 0))
        existing_outbox.last_error = outbox.get("last_error")
        if completed and existing_outbox.completed_at is None:
            existing_outbox.completed_at = datetime.now(UTC)

    if completed:
        thread_id = str(outbox["decision_id"])
        checkpoint = await session.get(DecisionCheckpointORM, thread_id)
        payload = {
            "thread_id": thread_id,
            "approval_id": outbox.get("approval_id"),
            "action": (outbox.get("resume_payload") or {}).get("action"),
        }
        if checkpoint is None:
            session.add(
                DecisionCheckpointORM(
                    thread_id=thread_id,
                    tenant_id=tenant_id,
                    lang=lang,
                    decision_id=thread_id,
                    approval_id=str(outbox.get("approval_id") or "") or None,
                    action=payload["action"],
                    checkpoint_json=payload,
                    resumed_at=datetime.now(UTC),
                )
            )
        else:
            checkpoint.approval_id = str(outbox.get("approval_id") or "") or None
            checkpoint.action = payload["action"]
            checkpoint.checkpoint_json = payload
            checkpoint.resumed_at = datetime.now(UTC)
    await session.flush()


async def get_idempotent_response(
    session: AsyncSession, *, tenant_id: str, decision_id: str, idempotency_key: str
) -> dict[str, Any] | None:
    stmt = select_for_tenant(IdempotencyORM, tenant_id).where(
        IdempotencyORM.decision_id == decision_id,
        IdempotencyORM.idempotency_key == idempotency_key,
    )
    row = cast("IdempotencyORM | None", (await session.execute(stmt)).scalar_one_or_none())
    if row is None:
        return None
    return {
        "payload": copy.deepcopy(row.payload_json),
        "response": copy.deepcopy(row.response_json),
    }


async def save_idempotent_response(
    session: AsyncSession,
    *,
    tenant_id: str,
    decision_id: str,
    idempotency_key: str,
    payload: dict[str, Any],
    response: dict[str, Any],
    lang: str,
) -> None:
    row_id = f"{tenant_id}:{decision_id}:{idempotency_key}"[:255]
    if await session.get(IdempotencyORM, row_id) is None:
        session.add(
            IdempotencyORM(
                id=row_id,
                tenant_id=tenant_id,
                lang=lang,
                decision_id=decision_id,
                idempotency_key=idempotency_key,
                payload_json=copy.deepcopy(payload),
                response_json=copy.deepcopy(response),
            )
        )
        await session.flush()


async def save_outcome_and_lesson(
    session: AsyncSession,
    *,
    outcome: dict[str, Any],
    reviewer_role: str,
    lang: str,
) -> None:
    tenant_id = str(outcome["tenant_id"])
    await ensure_tenant_user(
        session,
        tenant_id=tenant_id,
        user_id=str(outcome["reviewer_id"]),
        role=reviewer_role,
        lang=lang,
    )
    lesson = outcome.get("proposed_lesson") or {}
    existing = await session.get(OutcomeORM, str(outcome["outcome_id"]))
    cols: dict[str, Any] = {
        "decision_id": str(outcome["decision_id"]),
        "measured_result": str(outcome.get("variance_reason", "")),
        "variance_reason": str(outcome.get("variance_reason", "")),
        "reviewed_by": str(outcome["reviewer_id"]),
        "lesson_id": lesson.get("lesson_id"),
        "record_json": copy.deepcopy(outcome),
        "lang": lang,
    }
    if existing is None:
        session.add(OutcomeORM(id=str(outcome["outcome_id"]), tenant_id=tenant_id, **cols))
    else:
        for key, value in cols.items():
            setattr(existing, key, value)
    await session.flush()
    if lesson:
        await save_lesson(session, lesson=lesson, lang=lang)


async def save_lesson(session: AsyncSession, *, lesson: dict[str, Any], lang: str) -> None:
    tenant_id = str(lesson["tenant_id"])
    existing = await session.get(LessonORM, str(lesson["lesson_id"]))
    cols: dict[str, Any] = {
        "outcome_id": str(lesson["outcome_id"]),
        "decision_id": str(lesson["decision_id"]),
        "topic_key": str(lesson.get("topic_key", "")),
        "lesson_type": str(lesson.get("lesson_type", "process_improvement")),
        "statement_ja": str(lesson.get("statement_ja", "")),
        "statement_en": str(lesson.get("statement_en", "")),
        "status": str(lesson.get("status", "pending_steward_review")),
        "reviewer_id": str(lesson.get("reviewer_id", "")),
        "approved_by_steward_id": lesson.get("approved_by_steward_id"),
        "superseded_by": lesson.get("superseded_by"),
        "evidence_grade": str(lesson.get("evidence_grade", "single_outcome")),
        "corroborated_count": int(lesson.get("corroborated_count", 1)),
        "record_json": copy.deepcopy(lesson),
        "lang": lang,
    }
    if existing is None:
        session.add(LessonORM(id=str(lesson["lesson_id"]), tenant_id=tenant_id, **cols))
    else:
        if existing.tenant_id != tenant_id:
            raise PermissionError("Lesson belongs to another tenant.")
        for key, value in cols.items():
            setattr(existing, key, value)
    await session.flush()


async def get_outcome_record(
    session: AsyncSession, *, tenant_id: str, outcome_id: str
) -> dict[str, Any] | None:
    stmt = select_for_tenant(OutcomeORM, tenant_id).where(OutcomeORM.id == outcome_id)
    row = cast("OutcomeORM | None", (await session.execute(stmt)).scalar_one_or_none())
    if row is None:
        return None
    record = copy.deepcopy(row.record_json or {})
    # Lesson status may have moved (write-back) after the outcome snapshot.
    if row.lesson_id:
        lesson_row = await session.get(LessonORM, row.lesson_id)
        if lesson_row is not None and lesson_row.tenant_id == tenant_id:
            record["proposed_lesson"] = copy.deepcopy(lesson_row.record_json or {})
    return record


async def list_outcome_records(session: AsyncSession, *, tenant_id: str) -> list[dict[str, Any]]:
    stmt = select_for_tenant(OutcomeORM, tenant_id).order_by(OutcomeORM.created_at)
    rows = cast("list[OutcomeORM]", (await session.execute(stmt)).scalars().all())
    out = []
    for r in rows:
        record = copy.deepcopy(r.record_json or {})
        record.setdefault("outcome_id", r.id)
        record.setdefault("decision_id", r.decision_id)
        out.append(record)
    return out


async def list_lesson_records(session: AsyncSession, *, tenant_id: str) -> list[dict[str, Any]]:
    stmt = select_for_tenant(LessonORM, tenant_id).order_by(LessonORM.created_at)
    rows = cast("list[LessonORM]", (await session.execute(stmt)).scalars().all())
    return [copy.deepcopy(r.record_json or {}) for r in rows]


async def save_memory_item(session: AsyncSession, *, item: dict[str, Any], lang: str) -> None:
    tenant_id = str(item["tenant_id"])
    existing = await session.get(MemoryItemORM, str(item["memory_id"]))
    cols: dict[str, Any] = {
        "user_id": str(item["user_id"]),
        "team_id": item.get("team_id"),
        "memory_type": str(item["memory_type"]),
        "topic_key": str(item.get("topic_key", "")),
        "content": str(item.get("content", "")),
        "approval_id": item.get("approval_id"),
        "user_confirmed": bool(item.get("user_confirmed")),
        "superseded_by": item.get("superseded_by"),
        "expires_at_epoch": float(item.get("expires_at_epoch", 0.0)),
        "source_decision_id": item.get("source_decision_id"),
        "source_outcome_id": item.get("source_outcome_id"),
        "provider": str(item.get("provider", "local_db")),
        "provider_memory_id": item.get("provider_memory_id"),
        "created_at_epoch": float(item.get("created_at_epoch", 0.0)),
        "record_json": copy.deepcopy(item),
        "lang": str(item.get("lang", lang)),
    }
    if existing is None:
        session.add(MemoryItemORM(id=str(item["memory_id"]), tenant_id=tenant_id, **cols))
    else:
        for key, value in cols.items():
            setattr(existing, key, value)
    await session.flush()


async def kb_status_counts(session: AsyncSession, *, tenant_id: str) -> dict[str, Any]:
    doc_count = (
        await session.execute(
            select(func.count())
            .select_from(KBDocumentORM)
            .where(KBDocumentORM.tenant_id == tenant_id)
        )
    ).scalar_one()
    chunk_rows = (
        await session.execute(
            select(KBChunkORM.entity_type, func.count())
            .where(KBChunkORM.tenant_id == tenant_id)
            .group_by(KBChunkORM.entity_type)
        )
    ).all()
    by_entity = {str(entity or "unknown"): int(count) for entity, count in chunk_rows}
    return {
        "total_documents": int(doc_count),
        "total_chunks": sum(by_entity.values()),
        "chunks_by_entity_type": by_entity,
    }


async def persist_kb_snapshot(
    session: AsyncSession,
    *,
    tenant_id: str,
    documents: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    embeddings: dict[str, list[float]] | None = None,
) -> None:
    """Upsert KB documents/chunks for a tenant (seed + write-back path).

    ``documents``/``chunks`` are plain dicts (see ``db.seed``) so this stays
    decoupled from indexer dataclasses. Chunks for documents no longer in
    the snapshot are deleted (full-sync semantics for the given doc set).
    """
    await ensure_tenant_user(
        session, tenant_id=tenant_id, user_id="system_kb_indexer", role="admin", lang="ja"
    )
    doc_ids: list[str] = []
    for doc in documents:
        doc_id = str(doc["doc_id"])
        doc_ids.append(doc_id)
        cols: dict[str, Any] = {
            "title": str(doc.get("title", "")),
            "pillar": str(doc.get("entity_type", "")),
            "source_table": str(doc.get("source_table", "")),
            "entity_ids": list(doc.get("entity_ids", [])),
            "acl_tags": list(doc.get("acl_tags", [])),
            "content_hash": str(doc.get("content_hash", "")),
            "metadata_json": dict(doc.get("structured_metadata", {})),
            "lang": str(doc.get("lang", "ja")),
            "is_synthetic": bool(doc.get("is_synthetic", True)),
        }
        existing = await session.get(KBDocumentORM, doc_id)
        if existing is None:
            session.add(KBDocumentORM(id=doc_id, tenant_id=tenant_id, **cols))
        elif existing.tenant_id == tenant_id:
            for key, value in cols.items():
                setattr(existing, key, value)
    await session.flush()

    if doc_ids:
        await session.execute(
            delete(KBChunkORM).where(
                KBChunkORM.tenant_id == tenant_id,
                KBChunkORM.document_id.in_(doc_ids),
            )
        )
    for chunk in chunks:
        chunk_id = str(chunk["chunk_id"])
        session.add(
            KBChunkORM(
                id=chunk_id,
                tenant_id=tenant_id,
                lang=str(chunk.get("lang", "ja")),
                is_synthetic=bool(chunk.get("is_synthetic", True)),
                document_id=str(chunk["document_id"]),
                chunk_index=int(chunk.get("chunk_index", 0)),
                text=str(chunk.get("text", "")),
                tokenized_text=str(chunk.get("tokenized_text", "")),
                source_table=str(chunk.get("source_table", "")),
                entity_ids=list(chunk.get("entity_ids", [])),
                acl_tags=list(chunk.get("acl_tags", [])),
                pinecone_vector_id=chunk_id,
                entity_type=str(chunk.get("entity_type", "")),
                embedding=(embeddings or {}).get(chunk_id),
                metadata_json=dict(chunk.get("metadata", {})),
            )
        )
    await session.flush()


async def save_guardrail_events(
    session: AsyncSession,
    *,
    tenant_id: str,
    decision_id: str | None,
    events: list[dict[str, Any]],
    lang: str = "ja",
) -> int:
    """Persist guardrail events idempotently by event_id (Step 5)."""
    inserted = 0
    for ev in events:
        event_id = str(ev.get("event_id") or "")
        if not event_id or await session.get(GuardrailEventORM, event_id) is not None:
            continue
        session.add(
            GuardrailEventORM(
                id=event_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                layer=str(ev.get("layer", ""))[:32],
                action=str(ev.get("action", ""))[:32],
                policy=str(ev.get("policy", ""))[:128],
                details_json=dict(ev.get("details", {}) or {}),
                lang=str(ev.get("lang", lang))[:8],
                is_synthetic=tenant_id == "tenant_alba_demo",
            )
        )
        inserted += 1
    await session.flush()
    return inserted


async def list_guardrail_events(
    session: AsyncSession,
    *,
    tenant_id: str,
    decision_id: str | None = None,
    layer: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Tenant-scoped guardrail event list (newest first)."""
    stmt = select_for_tenant(GuardrailEventORM, tenant_id)
    if decision_id:
        stmt = stmt.where(GuardrailEventORM.decision_id == decision_id)
    if layer:
        stmt = stmt.where(GuardrailEventORM.layer == layer)
    stmt = stmt.order_by(GuardrailEventORM.created_at.desc()).limit(max(1, min(limit, 500)))
    rows = cast(list[GuardrailEventORM], (await session.execute(stmt)).scalars().all())
    return [
        {
            "event_id": r.id,
            "tenant_id": r.tenant_id,
            "decision_id": r.decision_id,
            "layer": r.layer,
            "action": r.action,
            "policy": r.policy,
            "details": r.details_json,
            "lang": r.lang,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def save_llm_calls(
    session: AsyncSession,
    *,
    tenant_id: str,
    decision_id: str | None,
    calls: list[dict[str, Any]],
    lang: str = "ja",
) -> int:
    """Persist LLM call metadata idempotently by call_id (Step 5)."""
    inserted = 0
    for call in calls:
        call_id = str(call.get("call_id") or "")
        if not call_id or await session.get(LLMCallORM, call_id) is not None:
            continue
        usage = call.get("usage") or {}
        session.add(
            LLMCallORM(
                id=call_id,
                tenant_id=tenant_id,
                decision_id=decision_id,
                model=str(call.get("model_configured") or call.get("provider") or "deterministic")[
                    :128
                ],
                task=str(call.get("task", ""))[:64],
                prompt_version=str(call.get("prompt_version", "v1.0"))[:64],
                prompt_tokens=int(usage.get("input_tokens", 0)),
                completion_tokens=int(usage.get("output_tokens", 0)),
                total_tokens=int(usage.get("total_tokens", 0)),
                cost_usd=float(call.get("cost_usd") or 0.0),
                latency_ms=float(call.get("latency_ms") or 0.0),
                cache_hit=bool((call.get("cache") or {}).get("hit", False)),
                error=call.get("error"),
                lang=lang[:8],
                is_synthetic=tenant_id == "tenant_alba_demo",
            )
        )
        inserted += 1
    await session.flush()
    return inserted


async def tenant_daily_llm_cost_usd(session: AsyncSession, *, tenant_id: str) -> float:
    """Today's (UTC) persisted LLM cost for the tenant — Layer 7 budget."""
    start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    stmt = select(func.coalesce(func.sum(LLMCallORM.cost_usd), 0.0)).where(
        LLMCallORM.tenant_id == tenant_id, LLMCallORM.created_at >= start
    )
    return float((await session.execute(stmt)).scalar_one() or 0.0)


# ---------------------------------------------------------------------------
# Step 8: observability spans + run metrics + memory listing
# ---------------------------------------------------------------------------


def _parse_started_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        return datetime.now(UTC)


async def save_spans(session: AsyncSession, *, tenant_id: str, spans: list[dict[str, Any]]) -> int:
    """Persist span dicts idempotently by span_id (tenant-checked)."""
    inserted = 0
    for span in spans:
        span_id = str(span.get("span_id") or "")
        if not span_id or str(span.get("tenant_id") or tenant_id) != tenant_id:
            continue
        if await session.get(SpanORM, span_id) is not None:
            continue
        session.add(
            SpanORM(
                span_id=span_id,
                parent_span_id=span.get("parent_span_id"),
                trace_id=str(span.get("trace_id") or span_id)[:64],
                tenant_id=tenant_id,
                decision_id=span.get("decision_id"),
                run_id=str(span.get("run_id") or span.get("decision_id") or span_id)[:64],
                attempt=int(span.get("attempt", 1)),
                phase_step=str(span.get("phase_step", "api_request"))[:32],
                kind=str(span.get("kind", "graph_node"))[:24],
                model_or_tool=str(span.get("model_or_tool", ""))[:128],
                provider=str(span.get("provider", ""))[:64],
                prompt_version=span.get("prompt_version"),
                guardrail_version=span.get("guardrail_version"),
                model_config_version=span.get("model_config_version"),
                tool_def_hash=span.get("tool_def_hash"),
                app_version=str(span.get("app_version", "1.0.0"))[:32],
                lang=str(span.get("lang", "ja"))[:8],
                tokens_in=int(span.get("tokens_in", 0)),
                tokens_out=int(span.get("tokens_out", 0)),
                tokens_estimated=bool(span.get("tokens_estimated", False)),
                latency_ms=float(span.get("latency_ms", 0.0)),
                ttfb_ms=span.get("ttfb_ms"),
                status=str(span.get("status", "ok"))[:24],
                error_type=span.get("error_type"),
                retry_count=int(span.get("retry_count", 0)),
                cache_hit=bool(span.get("cache_hit", False)),
                cost_amount=span.get("cost_amount"),
                cost_currency=str(span.get("cost_currency", "USD"))[:8],
                price_table_version=str(span.get("price_table_version", ""))[:32],
                cost_estimated=bool(span.get("cost_estimated", False)),
                prompt_hash=str(span.get("prompt_hash", ""))[:64],
                prompt_bytes=int(span.get("prompt_bytes", 0)),
                output_hash=str(span.get("output_hash", ""))[:64],
                output_bytes=int(span.get("output_bytes", 0)),
                captured_prompt_redacted=span.get("captured_prompt_redacted"),
                captured_output_redacted=span.get("captured_output_redacted"),
                attributes_json=dict(span.get("attributes", {}) or {}),
                started_at=_parse_started_at(span.get("started_at")),
            )
        )
        inserted += 1
    await session.flush()
    return inserted


def span_row_to_dict(row: SpanORM) -> dict[str, Any]:
    return {
        "span_id": row.span_id,
        "parent_span_id": row.parent_span_id,
        "trace_id": row.trace_id,
        "tenant_id": row.tenant_id,
        "decision_id": row.decision_id,
        "run_id": row.run_id,
        "attempt": row.attempt,
        "phase_step": row.phase_step,
        "kind": row.kind,
        "model_or_tool": row.model_or_tool,
        "provider": row.provider,
        "prompt_version": row.prompt_version,
        "guardrail_version": row.guardrail_version,
        "model_config_version": row.model_config_version,
        "tool_def_hash": row.tool_def_hash,
        "app_version": row.app_version,
        "lang": row.lang,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "tokens_estimated": row.tokens_estimated,
        "latency_ms": row.latency_ms,
        "ttfb_ms": row.ttfb_ms,
        "status": row.status,
        "error_type": row.error_type,
        "retry_count": row.retry_count,
        "cache_hit": row.cache_hit,
        "cost_amount": row.cost_amount,
        "cost_currency": row.cost_currency,
        "price_table_version": row.price_table_version,
        "cost_estimated": row.cost_estimated,
        "prompt_hash": row.prompt_hash,
        "prompt_bytes": row.prompt_bytes,
        "output_hash": row.output_hash,
        "output_bytes": row.output_bytes,
        "captured_prompt_redacted": row.captured_prompt_redacted,
        "captured_output_redacted": row.captured_output_redacted,
        "attributes": dict(row.attributes_json or {}),
        "started_at": row.started_at.isoformat() if row.started_at else None,
    }


async def list_spans(
    session: AsyncSession,
    *,
    tenant_id: str | None,
    decision_id: str | None = None,
    from_ts: str | None = None,
    to_ts: str | None = None,
    limit: int = 5000,
) -> list[dict[str, Any]]:
    """Tenant-scoped span list (tenant_id=None only for admin cross-tenant)."""
    stmt = select(SpanORM)
    if tenant_id is not None:
        stmt = stmt.where(SpanORM.tenant_id == tenant_id)
    if decision_id:
        stmt = stmt.where(SpanORM.decision_id == decision_id)
    if from_ts:
        stmt = stmt.where(SpanORM.started_at >= _parse_started_at(from_ts))
    if to_ts:
        stmt = stmt.where(SpanORM.started_at <= _parse_started_at(to_ts))
    stmt = stmt.order_by(SpanORM.started_at).limit(max(1, min(limit, 20000)))
    rows = cast(list[SpanORM], (await session.execute(stmt)).scalars().all())
    return [span_row_to_dict(r) for r in rows]


async def upsert_decision_run_metrics(session: AsyncSession, *, metrics: dict[str, Any]) -> None:
    """Upsert aggregated run metrics (decision_run_metrics)."""
    import json as _json

    run_id = str(metrics["run_id"])[:64]
    cols: dict[str, Any] = {
        "decision_id": str(metrics["decision_id"])[:64],
        "tenant_id": str(metrics["tenant_id"])[:64],
        "total_latency_ms": float(metrics.get("total_latency_ms", 0.0)),
        "per_stage_latency_json": _json.dumps(metrics.get("per_stage_latency_ms", {})),
        "tokens_in": int(metrics.get("tokens_in", 0)),
        "tokens_out": int(metrics.get("tokens_out", 0)),
        "total_cost_usd": metrics.get("total_cost_usd"),
        "total_cost_jpy": metrics.get("total_cost_jpy"),
        "unpriced_calls": int(metrics.get("unpriced_calls", 0)),
        "tool_call_count": int(metrics.get("tool_call_count", 0)),
        "retry_count": int(metrics.get("retry_count", 0)),
        "guardrail_event_count": int(sum((metrics.get("guardrail_event_counts") or {}).values())),
        "cache_hit_ratio": float(metrics.get("cache_hit_ratio", 0.0)),
        "budget_exhausted": bool(metrics.get("budget_exhausted", False)),
    }
    existing = await session.get(DecisionRunMetricsORM, run_id)
    if existing is None:
        session.add(DecisionRunMetricsORM(run_id=run_id, **cols))
    else:
        for key, value in cols.items():
            setattr(existing, key, value)
    await session.flush()


async def list_memory_items(
    session: AsyncSession, *, tenant_id: str, user_id: str | None = None
) -> list[dict[str, Any]]:
    stmt = select_for_tenant(MemoryItemORM, tenant_id)
    if user_id:
        stmt = stmt.where(MemoryItemORM.user_id == user_id)
    rows = cast(list[MemoryItemORM], (await session.execute(stmt)).scalars().all())
    out: list[dict[str, Any]] = []
    for r in rows:
        item = copy.deepcopy(r.record_json or {})
        item.setdefault("memory_id", r.id)
        item.setdefault("tenant_id", r.tenant_id)
        item.setdefault("user_id", r.user_id)
        item.setdefault("content", r.content)
        item["source_decision_id"] = r.source_decision_id
        item["source_outcome_id"] = r.source_outcome_id
        item["provider"] = r.provider
        item["provider_memory_id"] = r.provider_memory_id
        out.append(item)
    return out
