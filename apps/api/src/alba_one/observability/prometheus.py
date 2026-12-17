"""Prometheus text exposition renderer (`observability/prometheus.py`, Step 8).

Renders span aggregates as Prometheus exposition format for a `/metrics`
endpoint. Metric names match `deploy/observability/prometheus-alerts.yaml`:
`alba_one_spans_total` (guardrail block spike), `alba_one_decision_latency_ms_bucket`
(p95 latency), and `alba_one_tenant_daily_cost_usd` /
`alba_one_tenant_daily_cost_limit_usd` (tenant cost near cap).

The renderer is a pure function of the spans passed in (already tenant-scoped
by the caller, or filtered here via `tenant_id`); `counters` optionally carries
recorder health (queue depth, drops, exporter failures) from
`BoundedSpanTelemetryRecorder.counters()`.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from alba_one.observability.spans import SpanRecord, span_guardrail_policy

# Decision end-to-end latency buckets (ms): 100ms .. 60s, plus +Inf.
DECISION_LATENCY_BUCKETS_MS: tuple[float, ...] = (
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10000.0,
    25000.0,
    60000.0,
)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_value(value: float) -> str:
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(float(value))


def _sample(name: str, labels: Mapping[str, str], value: float) -> str:
    if labels:
        rendered = ",".join(
            f'{key}="{_escape_label_value(str(labels[key]))}"' for key in sorted(labels)
        )
        return f"{name}{{{rendered}}} {_format_value(value)}"
    return f"{name} {_format_value(value)}"


def _family(lines: list[str], name: str, help_text: str, metric_type: str) -> None:
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {metric_type}")


def render_prometheus(
    spans: Sequence[SpanRecord],
    *,
    tenant_id: str | None = None,
    daily_cost_limit_usd: float | None = None,
    counters: Mapping[str, Any] | None = None,
) -> str:
    """Render Prometheus exposition text for `spans` (optionally tenant-filtered)."""
    filtered = [s for s in spans if tenant_id is None or s.tenant_id == tenant_id]
    lines: list[str] = []

    # alba_one_spans_total{status,phase_step,kind}
    _family(
        lines, "alba_one_spans_total", "Total spans recorded by status, phase and kind.", "counter"
    )
    span_counts: Counter[tuple[str, str, str]] = Counter(
        (s.status, s.phase_step, s.kind) for s in filtered
    )
    for (status, phase_step, kind), count in sorted(span_counts.items()):
        lines.append(
            _sample(
                "alba_one_spans_total",
                {"status": status, "phase_step": phase_step, "kind": kind},
                count,
            )
        )

    # alba_one_guardrail_blocks_total{policy}
    _family(lines, "alba_one_guardrail_blocks_total", "Guardrail blocks by policy.", "counter")
    policy_counts: Counter[str] = Counter()
    for span in filtered:
        policy = span_guardrail_policy(span)
        if policy is not None:
            policy_counts[policy] += 1
    for policy, count in sorted(policy_counts.items()):
        lines.append(_sample("alba_one_guardrail_blocks_total", {"policy": policy}, count))

    # alba_one_llm_cost_usd_total{model} / alba_one_llm_tokens_total{direction,model}
    _family(
        lines, "alba_one_llm_cost_usd_total", "Priced LLM/tool cost in USD by model.", "counter"
    )
    cost_by_model: dict[str, float] = defaultdict(float)
    tokens_by_direction_model: Counter[tuple[str, str]] = Counter()
    for span in filtered:
        if span.cost_amount is not None:
            cost_by_model[span.model_or_tool] += span.cost_amount
        if span.tokens_in:
            tokens_by_direction_model[("input", span.model_or_tool)] += span.tokens_in
        if span.tokens_out:
            tokens_by_direction_model[("output", span.model_or_tool)] += span.tokens_out
    for model, cost in sorted(cost_by_model.items()):
        lines.append(_sample("alba_one_llm_cost_usd_total", {"model": model}, round(cost, 6)))

    _family(lines, "alba_one_llm_tokens_total", "LLM tokens by direction and model.", "counter")
    for (direction, model), count in sorted(tokens_by_direction_model.items()):
        lines.append(
            _sample(
                "alba_one_llm_tokens_total",
                {"direction": direction, "model": model},
                count,
            )
        )

    # alba_one_cache_hits_total / alba_one_errors_total{kind}
    _family(lines, "alba_one_cache_hits_total", "Spans served from cache.", "counter")
    cache_hits = sum(1 for s in filtered if s.cache_hit or s.status == "cache_hit")
    lines.append(_sample("alba_one_cache_hits_total", {}, cache_hits))

    _family(lines, "alba_one_errors_total", "Error/timeout spans by kind.", "counter")
    error_counts: Counter[str] = Counter(
        s.kind for s in filtered if s.status in ("error", "timeout")
    )
    for kind, count in sorted(error_counts.items()):
        lines.append(_sample("alba_one_errors_total", {"kind": kind}, count))

    # alba_one_decision_latency_ms histogram over per-decision summed latency.
    _family(
        lines,
        "alba_one_decision_latency_ms",
        "Per-decision summed span latency in milliseconds.",
        "histogram",
    )
    latency_by_decision: dict[str, float] = defaultdict(float)
    for span in filtered:
        key = span.decision_id or span.run_id
        latency_by_decision[key] += span.latency_ms
    decision_latencies = list(latency_by_decision.values())
    for bucket in DECISION_LATENCY_BUCKETS_MS:
        cumulative = sum(1 for value in decision_latencies if value <= bucket)
        lines.append(
            _sample(
                "alba_one_decision_latency_ms_bucket",
                {"le": _format_value(bucket)},
                cumulative,
            )
        )
    lines.append(
        _sample(
            "alba_one_decision_latency_ms_bucket",
            {"le": "+Inf"},
            len(decision_latencies),
        )
    )
    lines.append(_sample("alba_one_decision_latency_ms_sum", {}, round(sum(decision_latencies), 2)))
    lines.append(_sample("alba_one_decision_latency_ms_count", {}, len(decision_latencies)))

    # alba_one_tenant_daily_cost_usd{tenant_id} (+ limit gauge when configured).
    # Spans passed in are the caller's daily window; cost is the priced sum.
    _family(
        lines,
        "alba_one_tenant_daily_cost_usd",
        "Tenant priced cost in USD over the rendered window (daily).",
        "gauge",
    )
    cost_by_tenant: dict[str, float] = defaultdict(float)
    tenants_seen: set[str] = set()
    for span in filtered:
        tenants_seen.add(span.tenant_id)
        if span.cost_amount is not None:
            cost_by_tenant[span.tenant_id] += span.cost_amount
    if tenant_id is not None:
        tenants_seen.add(tenant_id)
    for tenant in sorted(tenants_seen):
        lines.append(
            _sample(
                "alba_one_tenant_daily_cost_usd",
                {"tenant_id": tenant},
                round(cost_by_tenant.get(tenant, 0.0), 6),
            )
        )

    if daily_cost_limit_usd is not None:
        _family(
            lines,
            "alba_one_tenant_daily_cost_limit_usd",
            "Configured tenant daily cost limit in USD.",
            "gauge",
        )
        if tenants_seen:
            for tenant in sorted(tenants_seen):
                lines.append(
                    _sample(
                        "alba_one_tenant_daily_cost_limit_usd",
                        {"tenant_id": tenant},
                        daily_cost_limit_usd,
                    )
                )
        else:
            lines.append(_sample("alba_one_tenant_daily_cost_limit_usd", {}, daily_cost_limit_usd))

    # Optional recorder health gauges/counters.
    if counters:
        health_gauges = (
            ("alba_one_telemetry_queue_depth", "queue_depth", "Spans waiting to flush."),
            ("alba_one_telemetry_spans_dropped_total", "spans_dropped", "Spans dropped."),
            (
                "alba_one_telemetry_db_write_failures_total",
                "db_write_failures",
                "Span DB write failures.",
            ),
            (
                "alba_one_telemetry_langsmith_export_failures_total",
                "langsmith_export_failures",
                "LangSmith export failures.",
            ),
            (
                "alba_one_telemetry_otel_export_failures_total",
                "otel_export_failures",
                "OTel export failures.",
            ),
            (
                "alba_one_telemetry_budget_blocked_total",
                "budget_blocked",
                "Budget-cap blocked spans.",
            ),
        )
        for metric_name, counter_key, help_text in health_gauges:
            if counter_key in counters:
                metric_type = "gauge" if counter_key == "queue_depth" else "counter"
                _family(lines, metric_name, help_text, metric_type)
                lines.append(_sample(metric_name, {}, float(counters[counter_key])))

    return "\n".join(lines) + "\n"
