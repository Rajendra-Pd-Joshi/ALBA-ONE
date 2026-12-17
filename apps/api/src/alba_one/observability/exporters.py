"""LangSmith & OpenTelemetry HTTP span exporters (`observability/exporters.py`, Step 8).

Config-wire only: both exporters are plain callables `(span, meta) -> None`
matching `BoundedSpanTelemetryRecorder`'s exporter slots. They perform one
synchronous HTTP POST per span through an injectable `httpx.BaseTransport`
(tests pass `httpx.MockTransport`; production passes `None` for the real
network transport) and raise on HTTP >= 400 — the recorder catches and counts
exporter failures, so an exporter outage never breaks a request.

Privacy: raw prompt/output text is never exported. Inputs/outputs are `{}` unless
content capture is enabled (`capture_content=True` on the exporter, or the
recorder's meta does not hide them) *and* the span carries captured redacted
text; even then only the already PII/secret-scrubbed captured text is sent.
Span `attributes` are already scrubbed on record; metadata exported here is an
explicit allow-list (tenant/decision/model/tokens/cost/status), never the raw
attribute dict, so `_auth`/secret-shaped values cannot leak through export.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from alba_one.observability.spans import SpanRecord, scrub_attributes

# Deterministic namespace so re-exporting the same span maps to the same run id.
_UUID_NAMESPACE = uuid.UUID("6f1f0f3a-3f6d-4b7d-9f2a-a1ba0e000001")

_RUN_TYPE_BY_KIND: dict[str, str] = {
    "llm": "llm",
    "mcp_tool": "tool",
    "calc": "tool",
    "embedding": "chain",
    "rerank": "chain",
    "guardrail": "chain",
    "api": "chain",
    "memory": "chain",
    "graph_node": "chain",
}


def _parse_started_at(span: SpanRecord) -> datetime:
    try:
        parsed = datetime.fromisoformat(span.started_at.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return datetime.now(UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _span_times(span: SpanRecord) -> tuple[datetime, datetime]:
    start = _parse_started_at(span)
    return start, start + timedelta(milliseconds=max(0.0, span.latency_ms))


def _captured_inputs_outputs(
    span: SpanRecord, meta: dict[str, Any], *, capture_content: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    hide_inputs = bool(meta.get("hide_inputs", not capture_content))
    hide_outputs = bool(meta.get("hide_outputs", not capture_content))
    inputs: dict[str, Any] = {}
    outputs: dict[str, Any] = {}
    if capture_content and not hide_inputs and span.captured_prompt_redacted:
        inputs = {"prompt": span.captured_prompt_redacted}
    if capture_content and not hide_outputs and span.captured_output_redacted:
        outputs = {"output": span.captured_output_redacted}
    return inputs, outputs


def _metadata(span: SpanRecord) -> dict[str, Any]:
    """Allow-listed, scrubbed metadata shared by both exporters."""
    raw: dict[str, Any] = {
        "tenant_id": span.tenant_id,
        "decision_id": span.decision_id,
        "run_id": span.run_id,
        "trace_id": span.trace_id,
        "span_id": span.span_id,
        "phase_step": span.phase_step,
        "kind": span.kind,
        "model_or_tool": span.model_or_tool,
        "provider": span.provider,
        "status": span.status,
        "tokens_in": span.tokens_in,
        "tokens_out": span.tokens_out,
        "cost_usd": span.cost_amount,
        "cost_currency": span.cost_currency,
        "cache_hit": span.cache_hit,
        "retry_count": span.retry_count,
        "latency_ms": span.latency_ms,
        "app_version": span.app_version,
    }
    scrubbed = scrub_attributes(raw)
    return scrubbed if isinstance(scrubbed, dict) else {}


class LangSmithExporter:
    """POST one LangSmith run per span to `{endpoint}/runs/batch`.

    Run/trace ids are UUIDv5 derivations of the span/trace ids, so retries and
    re-exports are idempotent. Raises `httpx.HTTPStatusError` on HTTP >= 400.
    """

    def __init__(
        self,
        api_key: str,
        project: str,
        endpoint: str = "https://api.smith.langchain.com",
        transport: httpx.BaseTransport | None = None,
        capture_content: bool = False,
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._api_key = api_key
        self.project = project
        self.endpoint = endpoint.rstrip("/")
        self.capture_content = capture_content
        self._timeout_seconds = timeout_seconds
        self._client = httpx.Client(transport=transport, timeout=timeout_seconds, trust_env=False)

    def build_run(self, span: SpanRecord, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = meta or {}
        start, end = _span_times(span)
        inputs, outputs = _captured_inputs_outputs(span, meta, capture_content=self.capture_content)
        run: dict[str, Any] = {
            "id": str(uuid.uuid5(_UUID_NAMESPACE, f"span:{span.span_id}")),
            "trace_id": str(uuid.uuid5(_UUID_NAMESPACE, f"trace:{span.trace_id}")),
            "name": f"alba_one.{span.phase_step}",
            "run_type": _RUN_TYPE_BY_KIND.get(span.kind, "chain"),
            "session_name": self.project,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "inputs": inputs,
            "outputs": outputs,
            "extra": {"metadata": _metadata(span)},
            "tags": [
                f"tenant:{span.tenant_id}",
                f"decision:{span.decision_id or 'none'}",
                f"phase:{span.phase_step}",
                f"kind:{span.kind}",
            ],
        }
        if span.parent_span_id:
            run["parent_run_id"] = str(uuid.uuid5(_UUID_NAMESPACE, f"span:{span.parent_span_id}"))
        if span.status in ("error", "timeout", "blocked"):
            run["error"] = span.error_type or span.status
        return run

    def __call__(self, span: SpanRecord, meta: dict[str, Any]) -> None:
        payload = {"post": [self.build_run(span, meta)], "patch": []}
        response = self._client.post(
            f"{self.endpoint}/runs/batch",
            json=payload,
            headers={"x-api-key": self._api_key, "Content-Type": "application/json"},
        )
        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"LangSmith export failed with HTTP {response.status_code}",
                request=response.request,
                response=response,
            )


def _otlp_attributes(span: SpanRecord) -> list[dict[str, Any]]:
    values: dict[str, Any] = {
        "alba_one.tenant_id": span.tenant_id,
        "alba_one.decision_id": span.decision_id or "",
        "alba_one.run_id": span.run_id,
        "alba_one.phase_step": span.phase_step,
        "alba_one.kind": span.kind,
        "alba_one.model_or_tool": span.model_or_tool,
        "alba_one.provider": span.provider,
        "alba_one.status": span.status,
        "alba_one.tokens_in": span.tokens_in,
        "alba_one.tokens_out": span.tokens_out,
        "alba_one.cache_hit": span.cache_hit,
        "alba_one.retry_count": span.retry_count,
    }
    if span.cost_amount is not None:
        values["alba_one.cost_usd"] = span.cost_amount
    scrubbed = scrub_attributes(values)
    attrs: list[dict[str, Any]] = []
    if not isinstance(scrubbed, dict):
        return attrs
    for key in sorted(scrubbed):
        value = scrubbed[key]
        if isinstance(value, bool):
            otlp_value: dict[str, Any] = {"boolValue": value}
        elif isinstance(value, int):
            otlp_value = {"intValue": str(value)}
        elif isinstance(value, float):
            otlp_value = {"doubleValue": value}
        else:
            otlp_value = {"stringValue": str(value)}
        attrs.append({"key": key, "value": otlp_value})
    return attrs


class OTelHttpExporter:
    """POST one OTLP/JSON span per span to `{endpoint}/v1/traces`.

    Trace/span ids are deterministic hex digests (32/16 hex chars) of the
    internal trace/span ids. Raises `httpx.HTTPStatusError` on HTTP >= 400.
    """

    def __init__(
        self,
        endpoint: str,
        service_name: str = "alba-one",
        transport: httpx.BaseTransport | None = None,
        *,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.service_name = service_name
        self._timeout_seconds = timeout_seconds
        self._client = httpx.Client(transport=transport, timeout=timeout_seconds, trust_env=False)

    @staticmethod
    def trace_id_hex(trace_id: str) -> str:
        return hashlib.sha256(trace_id.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def span_id_hex(span_id: str) -> str:
        return hashlib.sha256(span_id.encode("utf-8")).hexdigest()[:16]

    def build_payload(self, span: SpanRecord, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        start, end = _span_times(span)
        status_code = 2 if span.status in ("error", "timeout", "blocked") else 1
        otlp_span: dict[str, Any] = {
            "traceId": self.trace_id_hex(span.trace_id),
            "spanId": self.span_id_hex(span.span_id),
            "name": f"alba_one.{span.phase_step}",
            "kind": 1,  # SPAN_KIND_INTERNAL
            "startTimeUnixNano": str(int(start.timestamp() * 1_000_000_000)),
            "endTimeUnixNano": str(int(end.timestamp() * 1_000_000_000)),
            "attributes": _otlp_attributes(span),
            "status": {"code": status_code},
        }
        if span.parent_span_id:
            otlp_span["parentSpanId"] = self.span_id_hex(span.parent_span_id)
        if status_code == 2:
            otlp_span["status"]["message"] = span.error_type or span.status
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {
                                "key": "service.name",
                                "value": {"stringValue": self.service_name},
                            }
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "alba_one.observability"},
                            "spans": [otlp_span],
                        }
                    ],
                }
            ]
        }

    def __call__(self, span: SpanRecord, meta: dict[str, Any]) -> None:
        response = self._client.post(
            f"{self.endpoint}/v1/traces",
            json=self.build_payload(span, meta),
            headers={"Content-Type": "application/json"},
        )
        if response.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"OTLP export failed with HTTP {response.status_code}",
                request=response.request,
                response=response,
            )
