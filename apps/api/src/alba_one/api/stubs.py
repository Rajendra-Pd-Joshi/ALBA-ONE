"""FastAPI routers for `kb/pillars` and `guardrail_events` (Step 5); `chat` remains a stub.

(`tools` graduated in Phase 5; `decisions`, `approvals`, and `outcomes` graduated in Phase 7;
`metrics` and `evals` graduated to `alba_one.api.metrics` in Phase 9.)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.core.tenancy import get_tenant_context, require_permission
from alba_one.db import repositories as repo
from alba_one.db.session import get_db_session
from alba_one.schemas.common import TenantContext, UserContext

chat_router = APIRouter(prefix="/api/v1/chat", tags=["chat"])
kb_router = APIRouter(prefix="/api/v1/kb", tags=["kb"])
guardrail_events_router = APIRouter(prefix="/api/v1/guardrail-events", tags=["guardrail_events"])


@kb_router.get("/pillars")
async def list_pillars(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
) -> dict[str, Any]:
    """Return the three exact ALBA ONE product pillars in the user's active language."""
    return {
        "tenant_id": tenant.tenant_id,
        "language": user.language.value,
        "pillars": [
            {
                "id": "business_meaning_and_data",
                "ja": "業務の意味とデータの接続",
                "en": "Business meaning and data",
            },
            {
                "id": "workflow_decision_support",
                "ja": "業務ごとの判断支援",
                "en": "Workflow-specific decision support",
            },
            {
                "id": "outcome_and_knowledge_ops",
                "ja": "結果と知識の運用",
                "en": "Outcome and knowledge operations",
            },
        ],
    }


@guardrail_events_router.get("")
async def list_guardrail_events_endpoint(
    decision_id: str | None = Query(default=None),
    layer: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("decisions:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Tenant-scoped guardrail audit events across all 7 layers (Step 5)."""
    items = await repo.list_guardrail_events(
        session,
        tenant_id=tenant.tenant_id,
        decision_id=decision_id,
        layer=layer,
        limit=limit,
    )
    return {"tenant_id": tenant.tenant_id, "user_id": user.user_id, "items": items}
