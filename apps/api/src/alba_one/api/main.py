"""FastAPI application entrypoint for ALBA ONE (`alba_one.api.main:app`)."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from alba_one.api.decisions import router as decisions_api_router
from alba_one.api.health import router as health_router
from alba_one.api.kb import router as kb_api_router
from alba_one.api.metrics import router as metrics_router
from alba_one.api.session import router as session_router
from alba_one.api.stubs import (
    chat_router,
    guardrail_events_router,
    kb_router,
)
from alba_one.api.tools import router as tools_router
from alba_one.core.config import get_settings
from alba_one.core.errors import register_exception_handlers
from alba_one.core.health import run_deep_health_check
from alba_one.core.logging import configure_logging, set_request_context
from alba_one.core.startup_checks import enforce_startup_checks


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Run fail-closed startup security checks and health probes before serving traffic."""
    settings = get_settings()
    # Merge settings-derived values so .env-only LLM_MODE/BEDROCK_MODE
    # cannot bypass the fake-in-production startup refusal (Step 5).
    startup_env = dict(os.environ)
    startup_env.setdefault("APP_ENV", settings.app_env)
    startup_env["LLM_MODE"] = settings.llm_mode
    startup_env["BEDROCK_MODE"] = settings.bedrock_mode
    startup_env["EMBEDDING_MODE"] = settings.embedding_mode
    startup_env["RERANK_MODE"] = settings.rerank_mode
    startup_env["VECTOR_STORE_MODE"] = settings.vector_store_mode
    startup_env["MEMORY_MODE"] = settings.memory_mode
    startup_env["LANGSMITH_TRACING"] = str(settings.langsmith_tracing).lower()
    startup_env.setdefault("MEM0_API_KEY", settings.mem0_api_key)
    startup_env.setdefault("LANGSMITH_API_KEY", settings.langsmith_api_key)
    startup_env.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", settings.otel_exporter_otlp_endpoint)
    startup_env["RERANK_FAILURE_POLICY"] = settings.rerank_failure_policy
    startup_env.setdefault("EMBEDDING_MODEL", settings.embedding_model)
    startup_env.setdefault("PINECONE_INDEX_NAME", settings.pinecone_index_name)
    startup_env.setdefault("RERANK_PROVIDER", settings.rerank_provider)
    startup_env.setdefault("GATEWAY_PROVIDER", settings.gateway_provider)
    startup_env.setdefault("GATEWAY_BASE_URL", settings.gateway_base_url)
    startup_report = enforce_startup_checks(startup_env)
    logger = configure_logging(settings.log_level)

    for w in startup_report.warnings:
        logger.warning(w)

    warning = settings.eval_judge_warning()
    if warning:
        logger.warning(warning)

    # Step 3 persistence: create schema only for SQLite local/test (or
    # explicit DATABASE_AUTO_CREATE=true); Postgres schema is Alembic-owned.
    from alba_one.db.session import get_engine, get_session_factory, init_db, is_sqlite_url

    auto_create = settings.database_auto_create
    if auto_create is None:
        auto_create = is_sqlite_url(settings.database_url)
    if auto_create:
        await init_db(get_engine())
    if settings.seed_demo_data_on_startup:
        from alba_one.db.seed import seed_demo_data

        async with get_session_factory()() as session:
            await seed_demo_data(session)
            await session.commit()

    report = await run_deep_health_check(
        settings=settings,
        probe_external_network=settings.startup_ping_enabled,
    )
    app.state.startup_warnings = startup_report.warnings
    logger.info(
        "ALBA ONE startup health check completed",
        extra={"structured_data": {"health_status": report["status"]}},
    )
    yield


def create_app() -> FastAPI:
    """Construct the ALBA ONE FastAPI application with OpenAPI docs disabled in prod by default."""
    raw_env = (os.environ.get("APP_ENV") or "").strip().lower()
    docs_enabled = raw_env in ("development", "test") and (
        os.environ.get("OPENAPI_DOCS_ENABLED", "true").strip().lower() in ("1", "true", "yes")
    )
    app = FastAPI(
        title="ALBA ONE — Decision OS API",
        description="Enterprise Decision OS (意思決定OS) by ALBACONNECT Inc.",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    register_exception_handlers(app)

    cors_origins = [
        o.strip()
        for o in os.environ.get("CORS_ALLOWED_ORIGINS", "http://localhost:3000").split(",")
        if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=os.environ.get("CORS_ALLOW_CREDENTIALS", "true").lower()
        in ("1", "true", "yes"),
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "x-tenant-id",
            "x-trace-id",
            "x-request-id",
        ],
        expose_headers=["x-trace-id", "x-request-id"],
    )

    @app.middleware("http")
    async def attach_trace_and_log(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        ctx = set_request_context(
            trace_id=request.headers.get("x-trace-id"),
            request_id=request.headers.get("x-request-id"),
            tenant_id=request.headers.get("x-tenant-id"),
        )
        started = time.perf_counter()
        response: Response = await call_next(request)
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers["x-trace-id"] = ctx["trace_id"]
        response.headers["x-request-id"] = ctx["request_id"]
        logging.getLogger("alba_one").info(
            f"{request.method} {request.url.path} -> {response.status_code}",
            extra={
                "structured_data": {
                    "status_code": response.status_code,
                    "path": request.url.path,
                    "method": request.method,
                    "duration_ms": duration_ms,
                }
            },
        )
        return response

    app.include_router(health_router)
    app.include_router(kb_api_router)
    app.include_router(tools_router)
    app.include_router(decisions_api_router)
    app.include_router(metrics_router)
    app.include_router(session_router)
    app.include_router(chat_router)
    app.include_router(kb_router)
    app.include_router(guardrail_events_router)
    return app


app = create_app()
