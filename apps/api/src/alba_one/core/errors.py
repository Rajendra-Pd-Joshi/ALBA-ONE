"""FastAPI exception handlers: one consistent bilingual error envelope.

Every error response (Step 3) has the shape::

    {"error": {"code", "message", "message_ja", "message_en", "trace_id"},
     "detail": {"message_ja", "message_en"}}

``detail`` is kept because the web client parses ``detail.message_ja/en``
(apps/web/src/lib/api/api.ts); ``error`` is the canonical envelope.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from alba_one.core.error_catalog import AlbaError
from alba_one.core.logging import trace_id_var

_STATUS_CODES: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "UNAUTHORIZED",
    404: "NOT_FOUND",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMIT_EXCEEDED",
}


def error_envelope(
    *,
    code: str,
    message_en: str,
    message_ja: str | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    ja = message_ja or message_en
    return {
        "error": {
            "code": code,
            "message": message_en,
            "message_ja": ja,
            "message_en": message_en,
            "trace_id": trace_id,
        },
        "detail": {"message_ja": ja, "message_en": message_en},
    }


def register_exception_handlers(app: FastAPI) -> None:
    """Attach bilingual JSON exception handlers to the FastAPI application."""

    @app.exception_handler(AlbaError)
    async def handle_alba_error(request: Request, exc: AlbaError) -> JSONResponse:
        trace_id = trace_id_var.get() or request.headers.get("x-trace-id", "unknown")
        content = exc.to_dict(trace_id=trace_id)
        err = content["error"]
        content["detail"] = {"message_ja": err["message_ja"], "message_en": err["message_en"]}
        return JSONResponse(status_code=exc.status_code, content=content)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        trace_id = trace_id_var.get() or request.headers.get("x-trace-id", "unknown")
        detail = exc.detail
        if isinstance(detail, dict):
            message_en = str(detail.get("message_en") or detail.get("message") or exc.status_code)
            message_ja = str(detail.get("message_ja") or message_en)
        else:
            message_en = str(detail)
            message_ja = message_en
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(
                code=_STATUS_CODES.get(exc.status_code, "HTTP_ERROR"),
                message_en=message_en,
                message_ja=message_ja,
                trace_id=trace_id,
            ),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        trace_id = trace_id_var.get() or request.headers.get("x-trace-id", "unknown")
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(p) for p in first.get("loc", []) if p != "body")
        message_en = (
            f"Validation failed{f' at {loc}' if loc else ''}: {first.get('msg', 'invalid')}"
        )
        content = error_envelope(code="VALIDATION_ERROR", message_en=message_en, trace_id=trace_id)
        content["error"]["validation_errors"] = [
            {"loc": [str(p) for p in e.get("loc", [])], "msg": str(e.get("msg", ""))}
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content=content)
