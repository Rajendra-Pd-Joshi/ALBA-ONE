"""FastAPI routes for Decisions, HITL Approvals, Outcomes & Steward Write-Backs.

Step 3: state is DB-backed. Each request hydrates the domain services from
tenant-scoped repositories, runs the existing decision/HITL/outcome logic,
and persists mutations in the same transaction — restart loses nothing.
Typed schemas at the boundary; per-endpoint permissions enforced.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.agents.decision_state import MaxEvidenceLoopsExceededError
from alba_one.agents.hitl.service import HITLAuthorizationError, StaleApprovalConflictError
from alba_one.agents.outcomes.models import ProposedLessonDraft
from alba_one.agents.workflow import DecisionOSWorkflowService
from alba_one.api.rate_limit import enforce_rate_limit
from alba_one.core.tenancy import get_tenant_context, require_permission
from alba_one.db import repositories as repo
from alba_one.db.seed import indexer_snapshot
from alba_one.db.session import get_db_session
from alba_one.schemas.api import (
    ApprovalDecisionRequest,
    ApprovalDecisionResponse,
    CreateDecisionRequest,
    DecisionListResponse,
    DecisionRecordResponse,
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
    """Start a decision workflow and persist it at ``awaiting_approval``."""
    svc = DecisionOSWorkflowService()
    record = await svc.create_decision_async(
        question=payload.query,
        tenant_id=tenant.tenant_id,
        requester_id=user.user_id,
        workflow=payload.workflow_domain,
        lang=(payload.language or user.language).value,
    )
    await repo.save_decision_record(session, record, requester_role=user.role.value)
    await session.commit()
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

    await repo.save_decision_record(session, record, requester_role=user.role.value)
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
    await repo.save_decision_record(session, record, requester_role=user.role.value)
    await repo.save_outcome_and_lesson(
        session, outcome=outcome, reviewer_role=user.role.value, lang=user.language.value
    )
    await session.commit()
    return outcome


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
    svc = DecisionOSWorkflowService()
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
    await session.commit()
    return result
