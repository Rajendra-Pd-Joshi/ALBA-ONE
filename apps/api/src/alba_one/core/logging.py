"""Structured JSON logging with `trace_id`, `request_id`, and `tenant_id` contextvars.

Step 8 scrubbing: the message, exception text, and `structured_data` are
scrubbed before rendering — credential-shaped keys (`_auth`, `authorization`,
`api_key`, `token`, `secret`, `password`, ...) are dropped recursively and
string values pass through secret-shape + PII redaction, so a stray
`logger.info(..., extra={"structured_data": {"_auth": ...}})` or a secret in
an exception message cannot reach log storage.

Import note: `core.logging` must stay importable before everything else, so it
does NOT import `observability.spans` / `kb.pii` / `guardrails.prompt_layer`
at module level (`kb.pii` itself is stdlib-only, but the `kb` package
`__init__` pulls the indexer/embedder chain, and `guardrails` pulls its
pipeline). The PII redactor and secret scanner are imported lazily on first
use and cached; if that import ever fails, local regex fallbacks still scrub
emails, JP phone/postal/MyNumber patterns, and known secret shapes. The
formatter never raises.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="")
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")
tenant_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("tenant_id", default="")

# --- Scrubbing (kept in sync with observability.spans.scrub_attributes) ---

_SENSITIVE_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "auth",
        "authorization",
        "api_key",
        "apikey",
        "x_api_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "cookie",
        "set_cookie",
        "credential",
        "credentials",
        "private_key",
    }
)
_SAFE_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "tokens",
        "tokens_in",
        "tokens_out",
        "token_count",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "max_tokens",
    }
)
_CONTENT_KEYS: frozenset[str] = frozenset(
    {
        "prompt",
        "raw_prompt",
        "prompt_text",
        "output",
        "raw_output",
        "output_text",
        "completion",
        "input_text",
        "messages",
    }
)

_SECRET_VALUE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"CANARY-[0-9A-Fa-f]{6,32}|sk-[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|"
    r"password|passwd|authorization|credential)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)
# Local PII fallbacks, used only if the lazy PIIRedactor import fails.
_FALLBACK_PII_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[PII_EMAIL]"),
    (re.compile(r"(?<!\d)\d{4}[-\s]\d{4}[-\s]\d{4}(?!\d)"), "[PII_MYNUMBER]"),
    (re.compile(r"(?:(?:\+81[-\s]?|0)\d{1,4}[-\s()（）]\d{1,4}[-\s()（）]\d{3,4})"), "[PII_PHONE]"),
    (re.compile(r"〒\s*\d{3}-\d{4}"), "[PII_POSTAL_JP]"),
)

_pii_redact: Callable[[str], str] | None = None
_scan_for_secrets: Callable[[str], list[str]] | None = None
_lazy_scrubbers_tried: bool = False


def _load_lazy_scrubbers() -> None:
    """Import PIIRedactor/scan_for_secrets once, lazily; failures keep fallbacks."""
    global _pii_redact, _scan_for_secrets, _lazy_scrubbers_tried
    if _lazy_scrubbers_tried:
        return
    _lazy_scrubbers_tried = True
    try:
        from alba_one.kb.pii import PIIRedactor

        redactor = PIIRedactor()
        _pii_redact = lambda text: redactor.redact(text).redacted_text  # noqa: E731
    except Exception:
        _pii_redact = None
    try:
        from alba_one.guardrails.prompt_layer import scan_for_secrets

        _scan_for_secrets = scan_for_secrets
    except Exception:
        _scan_for_secrets = None


def _normalise_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")


def _is_sensitive_key(key: str) -> bool:
    normalised = _normalise_key(key)
    if normalised in _SAFE_TOKEN_KEYS:
        return False
    if normalised in _SENSITIVE_EXACT_KEYS or normalised in _CONTENT_KEYS:
        return True
    segments = normalised.split("_")
    if any(seg in ("secret", "password", "passwd", "authorization") for seg in segments):
        return True
    if "credential" in segments or "credentials" in segments:
        return True
    if "api_key" in normalised or normalised.endswith("apikey"):
        return True
    if segments and (segments[0] == "token" or segments[-1] == "token"):
        return True
    return normalised == "auth" or normalised.endswith("_auth")


def scrub_log_text(text: str) -> str:
    """Scrub one log string: secret shapes/assignments first, then PII."""
    cleaned = _SECRET_ASSIGNMENT_RE.sub(r"\1\2[REDACTED]", text)
    for pattern in _SECRET_VALUE_RES:
        cleaned = pattern.sub("[REDACTED_SECRET]", cleaned)
    _load_lazy_scrubbers()
    if _scan_for_secrets is not None and _scan_for_secrets(cleaned):
        return "[REDACTED_SECRET_PAYLOAD]"
    if _pii_redact is not None:
        return _pii_redact(cleaned)
    for pattern, replacement in _FALLBACK_PII_RES:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def scrub_log_data(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub structured log data (drop sensitive keys, scrub strings)."""
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        return {
            str(key): scrub_log_data(item, _depth=_depth + 1)
            for key, item in value.items()
            if not _is_sensitive_key(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [scrub_log_data(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        return scrub_log_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_log_text(str(value))


def set_request_context(
    *,
    trace_id: str | None = None,
    request_id: str | None = None,
    tenant_id: str | None = None,
) -> dict[str, str]:
    """Bind trace_id, request_id, and tenant_id to the current async context."""
    resolved_trace = trace_id or trace_id_var.get() or f"tr_{uuid.uuid4().hex[:16]}"
    resolved_req = request_id or request_id_var.get() or f"req_{uuid.uuid4().hex[:12]}"
    resolved_tenant = tenant_id if tenant_id is not None else tenant_id_var.get()
    trace_id_var.set(resolved_trace)
    request_id_var.set(resolved_req)
    tenant_id_var.set(resolved_tenant)
    return {
        "trace_id": resolved_trace,
        "request_id": resolved_req,
        "tenant_id": resolved_tenant,
    }


class StructuredJSONFormatter(logging.Formatter):
    """Formats Python log records as single-line JSON objects with trace & tenant metadata.

    Message, `structured_data` (including `duration_ms`/`status` passthrough),
    and exception text are scrubbed of secrets/PII before rendering.
    """

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = scrub_log_text(record.getMessage())
        except Exception:
            message = "[REDACTED_LOG_MESSAGE]"
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "trace_id": trace_id_var.get() or None,
            "request_id": request_id_var.get() or None,
            "tenant_id": tenant_id_var.get() or None,
        }
        extra_fields = getattr(record, "structured_data", None)
        if isinstance(extra_fields, dict):
            try:
                scrubbed = scrub_log_data(extra_fields)
            except Exception:
                scrubbed = {}
            if isinstance(scrubbed, dict):
                payload.update(scrubbed)
        if record.exc_info:
            try:
                payload["exception"] = scrub_log_text(self.formatException(record.exc_info))
            except Exception:
                payload["exception"] = "[REDACTED_EXCEPTION]"
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO") -> logging.Logger:
    """Configure root/application logger with `StructuredJSONFormatter`."""
    logger = logging.getLogger("alba_one")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(StructuredJSONFormatter())
    logger.addHandler(handler)
    logger.propagate = False
    return logger
