"""Per-tenant + per-user rate-limit dependency (Step 3 wiring)."""

from __future__ import annotations

from fastapi import Depends, Request

from alba_one.cache.rate_limit import build_rate_limiter
from alba_one.core.config import Settings, get_settings
from alba_one.core.error_catalog import AlbaError
from alba_one.core.tenancy import get_user_context
from alba_one.schemas.common import UserContext


async def enforce_rate_limit(
    request: Request,
    user: UserContext = Depends(get_user_context),
    settings: Settings = Depends(get_settings),
) -> None:
    """Consume tenant + user tokens; 429 with Retry-After semantics on excess."""
    if not settings.rate_limit_enabled:
        return
    limiter = build_rate_limiter(settings.redis_url)
    request.app.state.rate_limit_backend = getattr(limiter, "backend", "redis")
    for scope, capacity, rpm, subject in (
        ("tenant", settings.rate_limit_tenant_burst, settings.rate_limit_tenant_rpm, None),
        ("user", settings.rate_limit_user_burst, settings.rate_limit_user_rpm, user.user_id),
    ):
        decision = limiter.check(
            scope=scope,
            tenant_id=user.tenant_id,
            capacity=capacity,
            rpm=rpm,
            subject_id=subject,
        )
        if not decision.allowed:
            raise AlbaError(
                code="RATE_LIMIT_EXCEEDED",
                status_code=429,
                lang=user.language.value,
                params={"retry_after": decision.retry_after_seconds},
            )
