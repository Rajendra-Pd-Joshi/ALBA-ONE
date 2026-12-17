"""Session/memory read endpoints for the Step 9 web UI.

``GET /api/v1/me`` is how the Next.js server session (OIDC or labelled
dev-stub) learns the caller's tenant, role and permissions from the
backend — the browser never sees tokens. ``GET /api/v1/memory`` lists
tenant memory items with decision/outcome provenance for the Quality /
Outcome pages. Both are tenant-scoped and permission-gated.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from alba_one.core.config import get_settings
from alba_one.core.tenancy import get_tenant_context, get_user_context, require_permission
from alba_one.db import repositories as repo
from alba_one.db.session import get_db_session
from alba_one.schemas.api import MemoryListResponse, MeResponse
from alba_one.schemas.common import TenantContext, UserContext

router = APIRouter(tags=["session", "memory"])


@router.get("/api/v1/me", response_model=MeResponse)
async def get_me_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(get_user_context),
) -> dict[str, Any]:
    settings = get_settings()
    return {
        "tenant_id": tenant.tenant_id,
        "tenant_name": tenant.tenant_name,
        "user_id": user.user_id,
        "role": user.role.value,
        "language": user.language.value,
        "permissions": list(user.permissions),
        "mfa_verified": user.mfa_verified,
        # dev_stub is refused in staging/production by startup checks;
        # the UI labels it explicitly when present.
        "auth_mode": "dev_stub" if settings.auth_stub_enabled else "oidc",
    }


@router.get("/api/v1/memory", response_model=MemoryListResponse)
async def list_memory_endpoint(
    tenant: TenantContext = Depends(get_tenant_context),
    user: UserContext = Depends(require_permission("outcomes:read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    items = await repo.list_memory_items(session, tenant_id=tenant.tenant_id)
    return {
        "tenant_id": tenant.tenant_id,
        "user_id": user.user_id,
        "memory_mode": get_settings().memory_mode,
        "items": items,
    }
