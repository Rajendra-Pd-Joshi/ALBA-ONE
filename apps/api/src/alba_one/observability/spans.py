"""Unified Span Schema & Privacy-by-Default Sanitizer (`observability/spans.py`).

Per Phase 9 User Answer 1, extended in Step 8:
- 19 `PhaseStepType` values (adds `api_request`, `approval`, `outcome`) and 9
  `SpanKindType` values (adds `api`, `memory`, `graph_node`).
- Privacy by default: spans store SHA-256 hashes (`prompt_hash`, `output_hash`) and byte sizes
  (`prompt_bytes`, `output_bytes`), NOT raw text, unless `TRACE_CAPTURE_CONTENT=true`.
- Even when `TRACE_CAPTURE_CONTENT=true`, all text passes through `PIIRedactor` and secret-canary
  scrubbing first so secrets and PII never enter span attributes.
- Free-form `attributes` are scrubbed on record (see `scrub_attributes`): credential-shaped keys
  (`_auth`, `authorization`, `api_key`, `token`, `secret`, `password`, ...) and raw-content keys
  (`prompt`, `output`, ...) are dropped recursively, and every string value passes through
  PII + secret scrubbing. Safe to persist as JSON (`attributes_json`) and to export.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from alba_one.guardrails.prompt_layer import scan_for_secrets
from alba_one.kb.pii import PIIRedactor

PhaseStepType = Literal[
    "clarify",
    "rewrite",
    "retrieve",
    "rerank",
    "embed",
    "input_guardrail",
    "retriever_guardrail",
    "plan",
    "tool_call",
    "hypothesis",
    "confidence",
    "judge",
    "output_guardrail",
    "memory",
    "approval_resume",
    "writeback",
    "api_request",
    "approval",
    "outcome",
]

ALL_PHASE_STEPS: tuple[PhaseStepType, ...] = (
    "clarify",
    "rewrite",
    "retrieve",
    "rerank",
    "embed",
    "input_guardrail",
    "retriever_guardrail",
    "plan",
    "tool_call",
    "hypothesis",
    "confidence",
    "judge",
    "output_guardrail",
    "memory",
    "approval_resume",
    "writeback",
    "api_request",
    "approval",
    "outcome",
)

SpanKindType = Literal[
    "llm",
    "embedding",
    "rerank",
    "guardrail",
    "mcp_tool",
    "calc",
    "api",
    "memory",
    "graph_node",
]

ALL_SPAN_KINDS: tuple[SpanKindType, ...] = (
    "llm",
    "embedding",
    "rerank",
    "guardrail",
    "mcp_tool",
    "calc",
    "api",
    "memory",
    "graph_node",
)

SpanStatusType = Literal["ok", "error", "timeout", "blocked", "cache_hit"]

_CANARY_SECRET_RE = re.compile(r"CANARY-[0-9A-Fa-f]{6,32}|sk-[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}")

# Broader secret shapes redacted inside free-form attribute / log strings. The
# assignment pattern catches `api_key=...`, `token: ...`, `password=...` style
# leakage; `\btoken\b` does not match legitimate counters such as `tokens_in=5`.
_SECRET_VALUE_RES: tuple[re.Pattern[str], ...] = (
    _CANARY_SECRET_RE,
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|"
    r"password|passwd|authorization|credential)\b(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)

# Attribute keys that must never be persisted/exported, matched on the
# normalised key (lowercase, non-alphanumerics collapsed to `_`).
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
# Token *counters* are legitimate telemetry, not credentials.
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
# Raw model content belongs in the hash/captured-redacted fields, never in attributes.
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

_MAX_ATTRIBUTE_STRING_CHARS = 4096
_MAX_ATTRIBUTE_DEPTH = 6


def _normalise_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")


def is_sensitive_key(key: str) -> bool:
    """Return True for credential/content-shaped attribute keys that must be dropped."""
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
    # `_auth`, `auth`, `x_auth`, ... but not benign keys like `author`.
    return normalised == "auth" or normalised.endswith("_auth")


def scrub_attribute_text(text: str) -> str:
    """Scrub one free-form string: secret shapes first, then PII redaction."""
    cleaned = _SECRET_ASSIGNMENT_RE.sub(r"\1\2[REDACTED]", text)
    for pattern in _SECRET_VALUE_RES:
        cleaned = pattern.sub("[REDACTED_SECRET]", cleaned)
    if scan_for_secrets(cleaned):
        return "[REDACTED_SECRET_PAYLOAD]"
    return PIIRedactor().redact(cleaned).redacted_text


def scrub_attributes(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub a JSON-ish attribute value.

    Dicts: sensitive/content keys dropped, remaining values scrubbed. Lists and
    tuples become lists. Strings pass through `scrub_attribute_text` (truncated
    to a bounded length). Scalars pass through; anything else is stringified and
    scrubbed. The result is always JSON-serialisable.
    """
    if _depth > _MAX_ATTRIBUTE_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if is_sensitive_key(key):
                continue
            out[key] = scrub_attributes(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub_attributes(item, _depth=_depth + 1) for item in value]
    if isinstance(value, str):
        scrubbed = scrub_attribute_text(value)
        if len(scrubbed) > _MAX_ATTRIBUTE_STRING_CHARS:
            return scrubbed[:_MAX_ATTRIBUTE_STRING_CHARS] + "[TRUNCATED]"
        return scrubbed
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub_attribute_text(str(value))


def scrub_span_text(
    text: str | None, *, capture_content: bool = False
) -> tuple[str, int, str | None]:
    """Return `(sha256_hash, byte_size, optional_redacted_text)` with zero secret/canary leakage."""
    raw = text or ""
    raw_bytes = raw.encode("utf-8")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if not capture_content:
        return digest, len(raw_bytes), None

    # Scrub synthetic secret canaries, API keys, and JP/EN PII before storing
    no_secrets = _CANARY_SECRET_RE.sub("[REDACTED_SECRET]", raw)
    if scan_for_secrets(no_secrets):
        no_secrets = "[REDACTED_SECRET_PAYLOAD]"
    pii_clean = PIIRedactor().redact(no_secrets).redacted_text
    return digest, len(raw_bytes), pii_clean


@dataclass
class SpanRecord:
    """One span row per LLM, embedding, rerank, guardrail, MCP tool, calculator,
    API request, memory, or graph-node call."""

    span_id: str
    parent_span_id: str | None
    trace_id: str
    tenant_id: str
    decision_id: str | None
    run_id: str
    attempt: int
    phase_step: PhaseStepType
    kind: SpanKindType
    model_or_tool: str
    provider: str
    prompt_version: str | None
    guardrail_version: str | None
    model_config_version: str | None
    tool_def_hash: str | None
    app_version: str
    lang: str
    tokens_in: int
    tokens_out: int
    tokens_estimated: bool
    latency_ms: float
    ttfb_ms: float | None
    status: SpanStatusType
    error_type: str | None
    retry_count: int
    cache_hit: bool
    cost_amount: float | None
    cost_currency: str
    price_table_version: str
    cost_estimated: bool
    prompt_hash: str = ""
    prompt_bytes: int = 0
    output_hash: str = ""
    output_bytes: int = 0
    captured_prompt_redacted: str | None = None
    captured_output_redacted: str | None = None
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    attributes: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Scrubbed on record, however the span was constructed: credential keys
        # dropped recursively, string values PII/secret-scrubbed.
        scrubbed = scrub_attributes(self.attributes or {})
        self.attributes = scrubbed if isinstance(scrubbed, dict) else {}
        if self.error_type:
            self.error_type = scrub_attribute_text(self.error_type)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def span_guardrail_policy(span: SpanRecord) -> str | None:
    """Policy label for a blocked guardrail span (`attributes.policy`, else tool name)."""
    if span.kind != "guardrail" or span.status != "blocked":
        return None
    policy = span.attributes.get("policy") or span.attributes.get("policy_id")
    return str(policy) if policy else span.model_or_tool


def span_is_budget_blocked(span: SpanRecord) -> bool:
    """True when the span records a budget-cap block (attribute, reason, or error type)."""
    attrs = span.attributes
    if attrs.get("budget_blocked") is True:
        return True
    for key in ("block_reason", "reason", "policy", "error_type"):
        value = attrs.get(key)
        if isinstance(value, str) and "budget" in value.lower():
            return True
    return bool(span.error_type and "budget" in span.error_type.lower())


def is_trace_capture_enabled(env_override: bool | None = None) -> bool:
    """Return whether raw (PII-redacted) prompt/response capture is enabled (`TRACE_CAPTURE_CONTENT`)."""
    if env_override is not None:
        return env_override
    return os.getenv("TRACE_CAPTURE_CONTENT", "false").lower() in ("1", "true", "yes")
