"""Step 8 observability wiring: recorder + exporters from settings.

Spans are persisted to the DB ``spans`` table by the API (repositories);
this recorder additionally exports to LangSmith / OTLP when configured.
Export is best-effort: failures are counted, never raised into a request.
Live LangSmith/OTel calls happen only when real keys/endpoints are
configured (user gate); tests use mock transports.
"""

from __future__ import annotations

from typing import Any

from alba_one.observability.spans import SpanRecord
from alba_one.observability.telemetry import BoundedSpanTelemetryRecorder

_recorder: BoundedSpanTelemetryRecorder | None = None

_PLACEHOLDERS = {"", "replace-with-langsmith-api-key", "test-langsmith-key"}


def build_recorder(settings: Any) -> BoundedSpanTelemetryRecorder:
    """Build recorder with LangSmith/OTel exporters when configured."""
    langsmith_exporter = None
    if getattr(settings, "langsmith_tracing", False) and (
        str(getattr(settings, "langsmith_api_key", "")).strip() not in _PLACEHOLDERS
    ):
        from alba_one.observability.exporters import LangSmithExporter

        langsmith_exporter = LangSmithExporter(
            api_key=str(settings.langsmith_api_key),
            project=str(getattr(settings, "langsmith_project", "alba-one-dev")),
            endpoint=str(
                getattr(settings, "langsmith_endpoint", "https://api.smith.langchain.com")
            ),
            capture_content=bool(getattr(settings, "trace_capture_content", False)),
        )
    otel_exporter = None
    otel_endpoint = str(getattr(settings, "otel_exporter_otlp_endpoint", "") or "").strip()
    if otel_endpoint:
        from alba_one.observability.exporters import OTelHttpExporter

        otel_exporter = OTelHttpExporter(
            endpoint=otel_endpoint,
            service_name=str(getattr(settings, "otel_service_name", "alba-one")),
        )
    return BoundedSpanTelemetryRecorder(
        capture_content=bool(getattr(settings, "trace_capture_content", False)),
        langsmith_exporter=langsmith_exporter,
        otel_exporter=otel_exporter,
    )


def get_recorder(settings: Any | None = None) -> BoundedSpanTelemetryRecorder:
    global _recorder
    if _recorder is None:
        if settings is None:
            from alba_one.core.config import get_settings

            settings = get_settings()
        _recorder = build_recorder(settings)
    return _recorder


def reset_recorder_for_tests() -> None:
    global _recorder
    _recorder = None


def export_spans(settings: Any, span_dicts: list[dict[str, Any]]) -> dict[str, int]:
    """Export already-persisted spans to LangSmith/OTel (best-effort).

    Sampling: TRACE_SAMPLE_RATE < 1 drops a deterministic fraction by
    trace_id hash so a whole trace is kept or dropped together.
    """
    recorder = get_recorder(settings)
    rate = float(getattr(settings, "trace_sample_rate", 1.0) or 1.0)
    exported = 0
    for raw in span_dicts:
        if rate < 1.0:
            bucket = (hash(str(raw.get("trace_id", ""))) % 1000) / 1000.0
            if bucket >= rate:
                continue
        try:
            span = SpanRecord(
                **{k: v for k, v in raw.items() if k in SpanRecord.__dataclass_fields__}
            )
        except Exception:
            continue
        recorder._export_to_langsmith_safely(span)
        otel = getattr(recorder, "_otel_exporter", None)
        if otel is not None:
            try:
                otel(span, {"tags": [f"tenant:{span.tenant_id}"]})
            except Exception:
                recorder.otel_export_failures = getattr(recorder, "otel_export_failures", 0) + 1
        exported += 1
    return {"exported": exported, **recorder.health_counters()}
