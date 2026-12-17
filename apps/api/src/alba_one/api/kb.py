"""FastAPI router for Knowledge Base endpoints (Step 3: DB-backed status).

Status counts come from ``kb_documents``/``kb_chunks`` (tenant-scoped SQL),
not in-memory dicts. Reindex (admin) runs the seed indexer and persists the
snapshot idempotently. Real document ingestion/search wiring is Step 6.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.api.rate_limit import enforce_rate_limit
from alba_one.core.tenancy import get_tenant_context, require_permission, require_role
from alba_one.db import repositories as repo
from alba_one.db.seed import seed_demo_data
from alba_one.db.session import get_db_session
from alba_one.mcp_servers.knowledge_base.service import KnowledgeBaseService
from alba_one.schemas.api import KBEntitiesResponse, KBReindexResponse, KBStatusResponse
from alba_one.schemas.common import TenantContext, UserContext, UserRole

router = APIRouter(tags=["kb"])

# NOTE: do not import the FastMCP server module here — the API uses the pure
# service layer, and importing the transport loads the real `mcp` package,
# which collides with the tests/mcp package name under pytest.
_kb_service: KnowledgeBaseService | None = None


def get_kb_service() -> KnowledgeBaseService:
    global _kb_service
    if _kb_service is None:
        _kb_service = KnowledgeBaseService.create_demo_default()
    return _kb_service


@router.get("/api/kb/status", response_model=KBStatusResponse)
@router.get("/api/v1/kb/status", response_model=KBStatusResponse)
async def get_kb_status(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """KB indexing status from persisted documents/chunks for this tenant."""
    counts = await repo.kb_status_counts(session, tenant_id=tenant.tenant_id)
    return {
        "tenant_id": tenant.tenant_id,
        "chunking_strategy": get_kb_service().indexer.strategy,
        **counts,
        "pinecone_stores_chunk_text": False,
        "storage": "database",
    }


@router.get("/api/kb/entities", response_model=KBEntitiesResponse)
@router.get("/api/v1/kb/entities", response_model=KBEntitiesResponse)
async def list_kb_entities(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
) -> dict[str, Any]:
    """Ontology entities filtered by the authenticated user's role ACL tags."""
    svc = get_kb_service()
    entities = svc.kb_list_entities(tenant_id=tenant.tenant_id, caller_role=user.role.value)
    return {"tenant_id": tenant.tenant_id, "role": user.role.value, "entities": entities}


@router.post(
    "/api/kb/reindex",
    response_model=KBReindexResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
@router.post(
    "/api/v1/kb/reindex",
    response_model=KBReindexResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def trigger_kb_reindex(
    mode: str = Query(default="full", pattern="^(full|incremental)$"),
    dry_run: bool = Query(default=False),
    tenant: TenantContext = Depends(get_tenant_context),
    admin_user: UserContext = Depends(require_role(UserRole.ADMIN)),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Re-index the synthetic demo seed into the DB (admin; idempotent).

    Only the demo tenant has seed data today; other tenants get a clear 400
    until Step 6 document ingestion lands — never a silent cross-tenant seed.
    """
    if dry_run:
        counts = await repo.kb_status_counts(session, tenant_id=tenant.tenant_id)
        return {"triggered_by": admin_user.user_id, "report": {"dry_run": True, **counts}}
    result = await seed_demo_data(session)
    if result["tenant_id"] != tenant.tenant_id:
        await session.rollback()
        raise HTTPException(
            status_code=400,
            detail=(
                f"Seed data belongs to tenant '{result['tenant_id']}'; "
                f"no seed source for tenant '{tenant.tenant_id}' yet."
            ),
        )
    await session.commit()
    return {"triggered_by": admin_user.user_id, "report": {"mode": mode, **result}}
