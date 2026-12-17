"""FastAPI routes for Decisions, HITL Approvals, Outcomes & Steward Write-Backs.

Step 3/4: state is DB-backed; decisions run on the LangGraph graph. Each request hydrates the domain services from
tenant-scoped repositories, runs the existing decision/HITL/outcome logic,
and persists mutations in the same transaction — restart loses nothing.
Typed schemas at the boundary; per-endpoint permissions enforced.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.agents.decision_graph import (
    record_from_graph_state,
    resume_decision_graph,
    run_decision_graph,
)
from alba_one.agents.decision_state import MaxEvidenceLoopsExceededError
from alba_one.agents.hitl.service import HITLAuthorizationError, StaleApprovalConflictError
from alba_one.agents.outcomes.models import ProposedLessonDraft
from alba_one.agents.workflow import DecisionOSWorkflowService
from alba_one.api.rate_limit import enforce_rate_limit
from alba_one.core.config import get_settings
from alba_one.core.tenancy import get_tenant_context, require_permission
from alba_one.db import repositories as repo
from alba_one.db.seed import indexer_snapshot
from alba_one.db.session import get_db_session, get_session_factory
from alba_one.schemas.api import (
    ApprovalDecisionRequest,
    ApprovalDecisionResponse,
    ClarifyDecisionRequest,
    CreateDecisionRequest,
    DecisionListResponse,
    DecisionRecordResponse,
    OutcomeListResponse,
    OutcomeRecordResponse,
    OutcomeStatsResponse,
    OutcomeSubmitRequest,
    WriteBackRequest,
    WriteBackResponse,
)
from alba_one.schemas.common import TenantContext, UserContext

router = APIRouter(tags=["decisions", "approvals", "outcomes"])


def _not_found(kind: str, ident: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{kind} '{ident}' not found.")


def _database_url() -> str:
    return get_settings().database_url


def _merge_graph_events(record: dict[str, Any], graph_result: dict[str, Any]) -> None:
    """Copy graph progress (events/phase) into the persisted record."""
    record["graph_events"] = graph_result.get("events", record.get("graph_events", []))
    record["phase"] = graph_result.get("phase", record.get("phase", ""))
    record["graph_thread_id"] = record["decision_id"]
    for key in (
        "llm_mode",
        "llm_calls",
        "guardrail_events",
        "guardrail_blocked",
        "ops_tokens_used",
        "ops_cost_usd",
        "trace_id",
        "spans",
        "memory_context",
    ):
        if key in graph_result:
            record[key] = graph_result[key]


async def _persist_graph_audit(
    session: AsyncSession,
    *,
    tenant_id: str,
    decision_id: str,
    source: dict[str, Any],
    lang: str,
) -> None:
    """Persist Step 5 guardrail events + LLM call metadata (idempotent)."""
    await repo.save_guardrail_events(
        session,
        tenant_id=tenant_id,
        decision_id=decision_id,
        events=list(source.get("guardrail_events", []) or []),
        lang=lang,
    )
    await repo.save_llm_calls(
        session,
        tenant_id=tenant_id,
        decision_id=decision_id,
        calls=list(source.get("llm_calls", []) or []),
        lang=lang,
    )
    # Step 8: persist unified spans + run metrics, export best-effort.
    span_dicts = list(source.get("spans", []) or [])
    if span_dicts:
        await repo.save_spans(session, tenant_id=tenant_id, spans=span_dicts)
        from alba_one.observability.queries import aggregate_decision_run_metrics
        from alba_one.observability.spans import SpanRecord

        records = []
        for raw in span_dicts:
            try:
                records.append(
                    SpanRecord(
                        **{k: v for k, v in raw.items() if k in SpanRecord.__dataclass_fields__}
                    )
                )
            except Exception:
                continue
        metrics = aggregate_decision_run_metrics(
            records,
            run_id=f"run_{decision_id}",
            decision_id=decision_id,
            tenant_id=tenant_id,
            budget_exhausted=bool(source.get("ops_blocked")),
        )
        await repo.upsert_decision_run_metrics(session, metrics=metrics.to_dict())
        try:
            from alba_one.observability.service import export_spans

            export_spans(get_settings(), span_dicts)
        except Exception:
            pass  # export never breaks a request; failures counted in recorder


async def _hydrate_outcomes(
    svc: DecisionOSWorkflowService, session: AsyncSession, tenant_id: str
) -> None:
    for outcome in await repo.list_outcome_records(session, tenant_id=tenant_id):
        svc.outcomes.outcomes[str(outcome["outcome_id"])] = outcome
    for lesson in await repo.list_lesson_records(session, tenant_id=tenant_id):
        svc.outcomes.lessons[str(lesson["lesson_id"])] = ProposedLessonDraft(**lesson)


@router.post(
    "/api/v1/decisions",
    status_code=status.HTTP_201_CREATED,
    response_model=DecisionRecordResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def create_decision_endpoint(
    payload: CreateDecisionRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:create")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Run the LangGraph decision graph to its first interrupt and persist.

    Normal questions pause at the HITL approval interrupt
    (``awaiting_approval``); ambiguous questions pause earlier at the
    clarification interrupt (``clarifying``) — see the clarify endpoint.
    Checkpoint thread_id == decision_id, so resume survives restart.
    """
    decision_id = f"dec_{uuid.uuid4().hex[:10]}"
    settings = get_settings()
    from alba_one.core.logging import trace_id_var

    trace_id = trace_id_var.get() or f"tr_{decision_id}"
    daily_cost = await repo.tenant_daily_llm_cost_usd(session, tenant_id=tenant.tenant_id)
    result = await run_decision_graph(
        {
            "decision_id": decision_id,
            "tenant_id": tenant.tenant_id,
            "requester_id": user.user_id,
            "requester_role": user.role.value,
            "question": payload.query,
            "workflow": payload.workflow_domain,
            "lang": (payload.language or user.language).value,
            "tenant_daily_cost_usd": daily_cost,
            "trace_id": trace_id,
        },
        database_url=_database_url(),
        settings=settings,
    )
    record = record_from_graph_state(result)
    await repo.save_decision_record(session, record, requester_role=user.role.value)
    await _persist_graph_audit(
        session,
        tenant_id=tenant.tenant_id,
        decision_id=decision_id,
        source=record,
        lang=user.language.value,
    )
    await session.commit()
    if record.get("state") == "blocked":
        blocked = record.get("guardrail_blocked", {})
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "message_ja": blocked.get("refusal_message")
                or "入力がガードレールにより拒否されました。",
                "message_en": blocked.get("refusal_message")
                or "Input blocked by guardrail policy.",
                "decision_id": decision_id,
                "layer": blocked.get("layer"),
                "policy": blocked.get("policy"),
            },
        )
    return record


@router.get("/api/v1/decisions", response_model=DecisionListResponse)
async def list_decisions_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List decisions scoped to the caller's tenant (DB query, tenant-filtered)."""
    items = await repo.list_decision_records(session, tenant_id=tenant.tenant_id)
    return {"tenant_id": tenant.tenant_id, "user_id": user.user_id, "items": items}


@router.get("/api/v1/decisions/{decision_id}", response_model=DecisionRecordResponse)
async def get_decision_endpoint(
    decision_id: str,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    record = await repo.get_decision_record(
        session, tenant_id=tenant.tenant_id, decision_id=decision_id
    )
    if record is None:
        raise _not_found("Decision", decision_id)
    return record


@router.post(
    "/api/v1/decisions/{decision_id}/clarify",
    response_model=DecisionRecordResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def clarify_decision_endpoint(
    decision_id: str,
    payload: ClarifyDecisionRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:create")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Answer the clarification interrupt; graph resumes to HITL approval."""
    record = await repo.get_decision_record(
        session, tenant_id=tenant.tenant_id, decision_id=decision_id
    )
    if record is None:
        raise _not_found("Decision", decision_id)
    if record.get("state") != "clarifying":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message_ja": "この意思決定は確認待ち状態ではありません。",
                "message_en": "Decision is not awaiting clarification.",
            },
        )
    result = await resume_decision_graph(
        decision_id,
        {"answer": payload.answer},
        database_url=_database_url(),
        settings=get_settings(),
    )
    updated = record_from_graph_state(result)
    updated["created_at"] = record.get("created_at") or updated.get("created_at")
    await repo.save_decision_record(session, updated, requester_role=user.role.value)
    await _persist_graph_audit(
        session,
        tenant_id=tenant.tenant_id,
        decision_id=decision_id,
        source=updated,
        lang=user.language.value,
    )
    await session.commit()
    return updated


@router.get("/api/v1/decisions/{decision_id}/events")
async def decision_events_endpoint(
    decision_id: str,
    follow: bool = Query(default=True),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> StreamingResponse:
    """SSE stream of graph progress events (frontend ``sse.ts`` contract).

    Events are the persisted ``graph_events`` (schema_version 1.0,
    event_type state_changed/outbox_resumed/guardrail_alert). Replays from
    ``Last-Event-ID``, then follows new events by polling the DB record
    (bounded to ~30s per connection; the client reconnects with backoff).
    ``?follow=false`` returns the replay only and closes (tests/tools).
    """
    record = await repo.get_decision_record(
        session, tenant_id=tenant.tenant_id, decision_id=decision_id
    )
    if record is None:
        raise _not_found("Decision", decision_id)

    async def _stream() -> AsyncGenerator[str, None]:
        seen = last_event_id or ""
        for _ in range(60 if follow else 1):
            async with get_session_factory()() as poll_session:
                current = await repo.get_decision_record(
                    poll_session, tenant_id=tenant.tenant_id, decision_id=decision_id
                )
            events = (current or {}).get("graph_events", [])
            start = 0
            if seen:
                ids = [str(e.get("event_id", "")) for e in events]
                start = ids.index(seen) + 1 if seen in ids else 0
            for event in events[start:]:
                seen = str(event.get("event_id", ""))
                yield (
                    f"id: {seen}\n"
                    f"event: {event.get('event_type', 'state_changed')}\n"
                    f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                )
            if not follow:
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post(
    "/api/v1/approvals/{decision_id}/decide",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApprovalDecisionResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def decide_approval_endpoint(
    decision_id: str,
    payload: ApprovalDecisionRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:approve")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Record a human approval; approval + outbox + state persist atomically."""
    payload_dict = payload.model_dump(mode="json")
    # Service treats empty conditions/questions as absent; keep payload stable
    # for idempotency comparison by dropping empty optionals.
    payload_dict = {k: v for k, v in payload_dict.items() if v not in (None, [], "")}

    if idempotency_key:
        cached = await repo.get_idempotent_response(
            session,
            tenant_id=tenant.tenant_id,
            decision_id=decision_id,
            idempotency_key=idempotency_key,
        )
        if cached is not None:
            if cached["payload"] == payload_dict:
                return dict(cached["response"])
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message_ja": "同一のIdempotency-Keyで異なるペイロードが送信されました。",
                    "message_en": "Idempotency-Key reused with a different request payload.",
                },
            )

    record = await repo.get_decision_record(
        session, tenant_id=tenant.tenant_id, decision_id=decision_id
    )
    if record is None:
        raise _not_found("Decision", decision_id)

    # Layer 6 (HITL) enforced on the submitted human decision itself:
    # approver role + mandatory reason, event persisted either way.
    from alba_one.guardrails.pipeline import build_guardrail_pipeline
    from alba_one.guardrails.types import GuardrailContext

    hitl_res = build_guardrail_pipeline(get_settings()).check_hitl(
        {
            "kind": "submit_approval",
            "approver_role": user.role.value,
            "action": payload_dict.get("action"),
            "reason": payload_dict.get("rationale", ""),
        },
        GuardrailContext(
            tenant_id=tenant.tenant_id,
            user_id=user.user_id,
            role=user.role.value,
            lang=user.language.value,
            decision_id=decision_id,
        ),
    )
    if hitl_res.event is not None:
        record.setdefault("guardrail_events", []).append(
            {
                "event_id": hitl_res.event.event_id,
                "tenant_id": tenant.tenant_id,
                "decision_id": decision_id,
                "layer": hitl_res.event.layer,
                "action": hitl_res.event.action,
                "policy": hitl_res.event.policy,
                "details": hitl_res.event.details,
                "lang": hitl_res.event.lang,
                "created_at": hitl_res.event.created_at,
            }
        )
        await _persist_graph_audit(
            session,
            tenant_id=tenant.tenant_id,
            decision_id=decision_id,
            source=record,
            lang=user.language.value,
        )
    if hitl_res.action == "block":
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message_ja": "承認ガードレールにより拒否されました（承認者ロールと理由が必須です）。",
                "message_en": f"Blocked by HITL guardrail policy ({hitl_res.policy}).",
            },
        )

    svc = DecisionOSWorkflowService()
    svc.hitl.decisions[decision_id] = record
    svc.decisions = svc.hitl.decisions
    try:
        response = svc.hitl.submit_decision(
            decision_id=decision_id,
            tenant_id=tenant.tenant_id,
            authenticated_user_id=user.user_id,
            authenticated_role=user.role.value,
            payload=payload_dict,
            idempotency_key=None,  # DB idempotency handled above/below
        )
    except StaleApprovalConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message_ja": exc.message_ja, "message_en": exc.message_en},
        ) from exc
    except HITLAuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except MaxEvidenceLoopsExceededError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Resume the LangGraph thread (Command(resume=...)); checkpoint is
    # durable, so this works after an API restart. Legacy pre-Step-4
    # records have no graph thread and keep the Step 3 outbox behaviour.
    if record.get("graph_thread_id"):
        graph_result = await resume_decision_graph(
            decision_id,
            {
                "action": payload_dict["action"],
                "approval_id": svc.hitl.approval_events[-1].approval_id,
                "questions": payload_dict.get("questions", []),
                "version": int(record["version"]),
                "tracked_conditions": record.get("tracked_conditions", []),
            },
            database_url=_database_url(),
            settings=get_settings(),
        )
        if payload_dict["action"] == "request_more_evidence":
            # Graph looped retrieve->judge and paused at a fresh HITL
            # interrupt with a new recommendation/version.
            refreshed = record_from_graph_state(graph_result)
            refreshed["created_at"] = record.get("created_at")
            refreshed["tracked_conditions"] = record.get("tracked_conditions", [])
            record.update(refreshed)
            response["state"] = record["state"]
        else:
            _merge_graph_events(record, graph_result)
        response["graph_phase"] = record.get("phase", "")

    await repo.save_decision_record(session, record, requester_role=user.role.value)
    await _persist_graph_audit(
        session,
        tenant_id=tenant.tenant_id,
        decision_id=decision_id,
        source=record,
        lang=user.language.value,
    )
    event = svc.hitl.approval_events[-1].to_dict()
    outbox = svc.hitl.outbox[-1].to_dict()
    await repo.save_approval_and_outbox(
        session, event=event, outbox=outbox, approver_role=user.role.value, lang=user.language.value
    )
    if idempotency_key:
        await repo.save_idempotent_response(
            session,
            tenant_id=tenant.tenant_id,
            decision_id=decision_id,
            idempotency_key=idempotency_key,
            payload=payload_dict,
            response=response,
            lang=user.language.value,
        )
    await session.commit()
    return response


@router.post(
    "/api/v1/decisions/{decision_id}/outcomes",
    status_code=status.HTTP_201_CREATED,
    response_model=OutcomeRecordResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def submit_outcome_endpoint(
    decision_id: str,
    payload: OutcomeSubmitRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("outcomes:review")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Submit an outcome review; decision state + outcome + lesson persist."""
    record = await repo.get_decision_record(
        session, tenant_id=tenant.tenant_id, decision_id=decision_id
    )
    if record is None:
        raise _not_found("Decision", decision_id)
    svc = DecisionOSWorkflowService()
    await _hydrate_outcomes(svc, session, tenant.tenant_id)
    try:
        outcome = svc.outcomes.submit_outcome_review(
            decision_record=record,
            reviewer_id=user.user_id,
            payload=payload.model_dump(mode="json", exclude_none=True),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if record.get("graph_thread_id"):
        graph_result = await resume_decision_graph(
            decision_id,
            {"outcome_id": outcome["outcome_id"], "state": "outcome_reviewed"},
            database_url=_database_url(),
            settings=get_settings(),
        )
        _merge_graph_events(record, graph_result)
    await repo.save_decision_record(session, record, requester_role=user.role.value)
    await _persist_graph_audit(
        session,
        tenant_id=tenant.tenant_id,
        decision_id=decision_id,
        source=record,
        lang=user.language.value,
    )
    await repo.save_outcome_and_lesson(
        session, outcome=outcome, reviewer_role=user.role.value, lang=user.language.value
    )
    await session.commit()
    return outcome


@router.get("/api/v1/outcomes", response_model=OutcomeListResponse)
async def list_outcomes_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("outcomes:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """List outcome reviews for the tenant (Outcome Review page, Step 9)."""
    items = await repo.list_outcome_records(session, tenant_id=tenant.tenant_id)
    # Seeded demo outcome rows are sparse; normalise envelope fields.
    for item in items:
        item.setdefault("tenant_id", tenant.tenant_id)
        item.setdefault("reviewer_id", "seed_demo")
        item.setdefault("proposed_lesson", {})
    return {"tenant_id": tenant.tenant_id, "user_id": user.user_id, "items": items}


@router.get("/api/v1/outcomes/stats", response_model=OutcomeStatsResponse)
async def get_outcome_stats_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("outcomes:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Decision-quality calibration stats from persisted outcomes."""
    svc = DecisionOSWorkflowService()
    await _hydrate_outcomes(svc, session, tenant.tenant_id)
    return svc.outcomes.compute_decision_quality_stats(tenant_id=tenant.tenant_id)


@router.get("/api/v1/outcomes/{outcome_id}", response_model=OutcomeRecordResponse)
async def get_outcome_endpoint(
    outcome_id: str,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("outcomes:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Fetch one outcome (web client contract; missing before Step 3)."""
    outcome = await repo.get_outcome_record(
        session, tenant_id=tenant.tenant_id, outcome_id=outcome_id
    )
    if outcome is None:
        raise _not_found("Outcome", outcome_id)
    return outcome


@router.post(
    "/api/v1/outcomes/{outcome_id}/write-back",
    response_model=WriteBackResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def approve_outcome_writeback_endpoint(
    outcome_id: str,
    payload: WriteBackRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:writeback")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Steward write-back gate; lesson + KB chunks + memory item persist."""
    from alba_one.agents.outcomes.service import OutcomeAndWriteBackService
    from alba_one.mcp_servers.domain_data import sync_session
    from alba_one.memory.factory import build_memory_service

    svc = DecisionOSWorkflowService(
        outcomes_service=OutcomeAndWriteBackService(
            memory_service=build_memory_service(get_settings(), session_factory=sync_session)
        )
    )
    await _hydrate_outcomes(svc, session, tenant.tenant_id)
    if outcome_id not in svc.outcomes.outcomes:
        raise _not_found("Outcome", outcome_id)
    try:
        result = svc.outcomes.approve_lesson_writeback(
            outcome_id=outcome_id,
            tenant_id=tenant.tenant_id,
            steward_user_id=user.user_id,
            steward_role=user.role.value,
            edited_statement_ja=payload.statement_ja,
            edited_statement_en=payload.statement_en,
            approved=payload.approved,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KeyError as exc:
        raise _not_found("Outcome", outcome_id) from exc

    # Persist every lesson for the tenant (active + superseded + rejected).
    for lesson in svc.outcomes.lessons.values():
        if lesson.tenant_id == tenant.tenant_id:
            await repo.save_lesson(session, lesson=lesson.to_dict(), lang=user.language.value)
    outcome = svc.outcomes.outcomes[outcome_id]
    outcome["proposed_lesson"] = result["lesson"]
    await repo.save_outcome_and_lesson(
        session, outcome=outcome, reviewer_role=user.role.value, lang=user.language.value
    )
    if result["status"] == "written_back":
        documents, chunks, embeddings = indexer_snapshot(
            svc.outcomes.kb_indexer, tenant_id=tenant.tenant_id
        )
        await repo.persist_kb_snapshot(
            session,
            tenant_id=tenant.tenant_id,
            documents=documents,
            chunks=chunks,
            embeddings=embeddings,
        )
        for item in svc.outcomes.memory_service.adapter.list_raw(tenant_id=tenant.tenant_id):
            await repo.save_memory_item(session, item=asdict(item), lang=user.language.value)
    decision_record = await repo.get_decision_record(
        session, tenant_id=tenant.tenant_id, decision_id=str(outcome["decision_id"])
    )
    if decision_record is not None and decision_record.get("graph_thread_id"):
        graph_result = await resume_decision_graph(
            str(outcome["decision_id"]),
            {"status": result["status"], "outcome_id": outcome_id},
            database_url=_database_url(),
            settings=get_settings(),
        )
        _merge_graph_events(decision_record, graph_result)
        await repo.save_decision_record(session, decision_record, requester_role=user.role.value)
        await _persist_graph_audit(
            session,
            tenant_id=tenant.tenant_id,
            decision_id=str(outcome["decision_id"]),
            source=decision_record,
            lang=user.language.value,
        )
    await session.commit()
    return result
