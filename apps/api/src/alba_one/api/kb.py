"""FastAPI router for Knowledge Base endpoints (Step 6: real retrieval).

Ingest/search/documents/entities are DB-backed via ``RetrievalService``
with labelled fake/local modes; provenance (which store/mode served) is
returned on status, ingest, search and delete.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.api.rate_limit import enforce_rate_limit
from alba_one.core.config import get_settings
from alba_one.core.tenancy import get_tenant_context, require_permission, require_role
from alba_one.db import repositories as repo
from alba_one.db.seed import seed_demo_data
from alba_one.db.session import get_db_session
from alba_one.kb.service import RetrievalService
from alba_one.schemas.api import (
    KBEntitiesResponse,
    KBEntityRequest,
    KBIngestRequest,
    KBReindexResponse,
    KBSearchRequest,
    KBStatusResponse,
)
from alba_one.schemas.common import TenantContext, UserContext, UserRole

router = APIRouter(tags=["kb"])


def _service(session: AsyncSession) -> RetrievalService:
    return RetrievalService(session, get_settings())


@router.get("/api/kb/status", response_model=KBStatusResponse)
@router.get("/api/v1/kb/status", response_model=KBStatusResponse)
async def get_kb_status(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    counts = await repo.kb_status_counts(session, tenant_id=tenant.tenant_id)
    svc = _service(session)
    return {
        "tenant_id": tenant.tenant_id,
        "chunking_strategy": get_settings().default_chunking_strategy,
        **counts,
        "pinecone_stores_chunk_text": False,
        "storage": "database",
        "provenance": svc.provenance(tenant.tenant_id),
    }


@router.post(
    "/api/v1/kb/documents",
    dependencies=[Depends(enforce_rate_limit)],
)
async def ingest_kb_document(
    body: KBIngestRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    svc = _service(session)
    try:
        result = await svc.ingest_document(
            tenant_id=tenant.tenant_id,
            title=body.title,
            text=body.text,
            lang=body.lang,
            entity_type=body.entity_type,
            acl_tags=body.acl_tags or None,
            entity_ids=body.entity_ids,
            valid_from=body.valid_from,
            valid_to=body.valid_to,
            source_table=body.source_table,
            source_pk=body.source_pk,
            document_id=body.document_id,
            chunking_strategy=body.chunking_strategy,
            is_synthetic=body.is_synthetic,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await session.commit()
    return result


@router.get("/api/v1/kb/documents")
async def list_kb_documents(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    docs = await _service(session).list_documents(
        tenant_id=tenant.tenant_id, caller_role=user.role.value
    )
    return {"tenant_id": tenant.tenant_id, "documents": docs}


@router.delete(
    "/api/v1/kb/documents/{document_id}",
    dependencies=[Depends(enforce_rate_limit)],
)
async def delete_kb_document(
    document_id: str,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    try:
        result = await _service(session).delete_document(
            tenant_id=tenant.tenant_id, document_id=document_id
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await session.commit()
    return result


@router.post(
    "/api/v1/kb/search",
    dependencies=[Depends(enforce_rate_limit)],
)
async def search_kb(
    body: KBSearchRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    return await _service(session).search(
        tenant_id=tenant.tenant_id,
        caller_role=user.role.value,
        query=body.query,
        lang=body.lang,
        entity_type=body.entity_type,
        top_k=body.top_k,
        mode=body.mode,
    )


@router.get("/api/kb/entities", response_model=KBEntitiesResponse)
@router.get("/api/v1/kb/entities", response_model=KBEntitiesResponse)
async def list_kb_entities(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    svc = _service(session)
    entities = await svc.list_entities(tenant_id=tenant.tenant_id, caller_role=user.role.value)
    relations = await svc.list_relations(tenant_id=tenant.tenant_id)
    return {
        "tenant_id": tenant.tenant_id,
        "role": user.role.value,
        "entities": entities,
        "relations": relations,
    }


@router.post(
    "/api/v1/kb/entities",
    dependencies=[Depends(enforce_rate_limit)],
)
async def upsert_kb_entity(
    body: KBEntityRequest,
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("kb:write")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    entity = await _service(session).upsert_entity(
        tenant_id=tenant.tenant_id, entity=body.model_dump()
    )
    await session.commit()
    return {"tenant_id": tenant.tenant_id, "entity": entity}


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
    """Re-index the labelled synthetic demo seed + ontology (admin, idempotent)."""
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
    ontology = await _service(session).seed_demo_ontology()
    await session.commit()
    return {
        "triggered_by": admin_user.user_id,
        "report": {"mode": mode, **result, "ontology": ontology},
    }
