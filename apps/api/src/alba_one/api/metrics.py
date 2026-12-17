"""FastAPI router for operational metrics (Step 8: DB-backed spans).

- GET /api/v1/metrics/decisions/{id}: per-stage breakdown (tenant-scoped)
- GET /api/v1/metrics/summary?group_by=stage|model|tool|tenant (tenant=admin)
- GET /api/v1/metrics/ops: error/block/budget/cache/cost summary (Step 9 UI)
- GET /api/v1/metrics/quality: guardrail + outcome quality summary
- GET /api/v1/metrics/prometheus: Prometheus text exposition (alert names)
- GET /api/v1/evals: evaluation reports
All span data comes from the persisted ``spans`` table, not process memory.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.core.config import get_settings
from alba_one.core.tenancy import get_tenant_context, require_permission
from alba_one.db import repositories as repo
from alba_one.db.session import get_db_session
from alba_one.kb.indexer import find_repo_root
from alba_one.observability.queries import (
    aggregate_decision_run_metrics,
    ops_summary,
    summarize_spans_grouped,
)
from alba_one.observability.service import get_recorder
from alba_one.observability.spans import SpanRecord
from alba_one.schemas.common import TenantContext, UserContext, UserRole

router = APIRouter(tags=["metrics", "evals"])


def _to_records(span_dicts: list[dict[str, Any]]) -> list[SpanRecord]:
    records: list[SpanRecord] = []
    for raw in span_dicts:
        try:
            records.append(
                SpanRecord(**{k: v for k, v in raw.items() if k in SpanRecord.__dataclass_fields__})
            )
        except Exception:
            continue
    return records


@router.get("/api/v1/metrics/decisions/{decision_id}")
async def get_decision_metrics_endpoint(
    decision_id: str,
    run_id: str | None = Query(default=None),
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    span_dicts = await repo.list_spans(session, tenant_id=tenant.tenant_id, decision_id=decision_id)
    metrics = aggregate_decision_run_metrics(
        _to_records(span_dicts),
        run_id=run_id or f"run_{decision_id}",
        decision_id=decision_id,
        tenant_id=tenant.tenant_id,
    )
    return {
        "requested_by": user.user_id,
        "tenant_id": tenant.tenant_id,
        "trace_ids": sorted({str(s.get("trace_id")) for s in span_dicts}),
        "telemetry_health": get_recorder(get_settings()).health_counters(),
        "metrics": metrics.to_dict(),
    }


@router.get("/api/v1/metrics/summary")
async def get_metrics_summary_endpoint(
    from_ts: str | None = Query(default=None, alias="from"),
    to_ts: str | None = Query(default=None, alias="to"),
    group_by: Literal["stage", "model", "tool", "tenant"] = Query(default="stage"),
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    if group_by == "tenant" and user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-tenant metrics summary (group_by=tenant) requires the 'admin' role.",
        )
    span_dicts = await repo.list_spans(
        session,
        tenant_id=None if group_by == "tenant" else tenant.tenant_id,
        from_ts=from_ts,
        to_ts=to_ts,
    )
    summary = summarize_spans_grouped(
        _to_records(span_dicts),
        tenant_id=None if group_by == "tenant" else tenant.tenant_id,
        group_by=group_by,
    )
    return {
        "tenant_id": tenant.tenant_id,
        "telemetry_health": get_recorder(get_settings()).health_counters(),
        "summary": summary,
    }


@router.get("/api/v1/metrics/ops")
async def get_ops_summary_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Ops summary for Quality UI: errors, blocks, budget, cache, cost."""
    settings = get_settings()
    span_dicts = await repo.list_spans(session, tenant_id=tenant.tenant_id)
    summary = ops_summary(
        _to_records(span_dicts),
        tenant_id=tenant.tenant_id,
        daily_cost_limit_usd=settings.ops_max_cost_usd_per_tenant_daily,
    )
    return {
        "tenant_id": tenant.tenant_id,
        "requested_by": user.user_id,
        "memory_mode": settings.memory_mode,
        "telemetry_health": get_recorder(settings).health_counters(),
        "ops": summary,
    }


@router.get("/api/v1/metrics/quality")
async def get_quality_summary_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Guardrail/outcome quality counters (tenant-scoped)."""
    events = await repo.list_guardrail_events(session, tenant_id=tenant.tenant_id, limit=500)
    by_layer: dict[str, dict[str, int]] = {}
    for ev in events:
        bucket = by_layer.setdefault(str(ev.get("layer", "")), {})
        action = str(ev.get("action", ""))
        bucket[action] = bucket.get(action, 0) + 1
    outcomes = await repo.list_outcome_records(session, tenant_id=tenant.tenant_id)
    lessons = await repo.list_lesson_records(session, tenant_id=tenant.tenant_id)
    memories = await repo.list_memory_items(session, tenant_id=tenant.tenant_id)
    return {
        "tenant_id": tenant.tenant_id,
        "requested_by": user.user_id,
        "guardrail_events_by_layer": by_layer,
        "guardrail_blocked_total": sum(b.get("block", 0) for b in by_layer.values()),
        "reviewed_outcomes": len(outcomes),
        "lessons_total": len(lessons),
        "lessons_active": sum(1 for lesson in lessons if lesson.get("status") == "active"),
        "memory_items": len(memories),
        "memory_by_provider": {
            provider: sum(1 for m in memories if m.get("provider") == provider)
            for provider in sorted({str(m.get("provider", "local_db")) for m in memories})
        },
    }


@router.get("/api/v1/metrics/prometheus", response_class=PlainTextResponse)
async def get_prometheus_metrics_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> PlainTextResponse:
    from alba_one.observability.prometheus import render_prometheus

    settings = get_settings()
    span_dicts = await repo.list_spans(session, tenant_id=tenant.tenant_id)
    text = render_prometheus(
        _to_records(span_dicts),
        tenant_id=tenant.tenant_id,
        daily_cost_limit_usd=settings.ops_max_cost_usd_per_tenant_daily,
        counters=get_recorder(settings).health_counters(),
    )
    return PlainTextResponse(text, media_type="text/plain; version=0.0.4")


@router.get("/api/v1/evals")
async def list_eval_reports_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("evals:run")),
) -> dict[str, Any]:
    reports_dir = find_repo_root() / "evals" / "reports"
    reports: list[dict[str, Any]] = []
    summary: list[dict[str, Any]] = []
    if reports_dir.is_dir():
        for p in sorted(reports_dir.glob("*.json")):
            try:
                report = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            reports.append({"filename": p.name, "report": report})
            prov = report.get("_provenance", {}) if isinstance(report, dict) else {}
            summary.append(
                {
                    "filename": p.name,
                    "suite": report.get("suite") or report.get("eval") or p.stem,
                    "generated_at_utc": prov.get("generated_at_utc") or report.get("timestamp_utc"),
                    "git_head": prov.get("git_head"),
                    "goldens_status": prov.get("goldens_status") or report.get("goldens_status"),
                    "judge_mode": prov.get("judge_mode") or report.get("judge_mode"),
                    "items_evaluated": report.get("items_evaluated")
                    or report.get("evaluated_items"),
                    "metrics": report.get("metrics") or report.get("deterministic_metrics") or {},
                    "critical_bypasses": report.get("critical_bypasses"),
                    "statement": report.get("statement"),
                }
            )
    return {
        "tenant_id": tenant.tenant_id,
        "user_id": user.user_id,
        "report_count": len(reports),
        "labels": {
            "goldens": "draft (unreviewed) until owner sign-off",
            "judge": "fake deterministic judge unless a report says live",
            "thresholds": "proposed only; thresholds.yaml remains TODO(owner)",
        },
        "summary": summary,
        "reports": reports,
    }
