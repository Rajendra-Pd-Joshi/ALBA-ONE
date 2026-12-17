"""Unit tests for Step 8 observability: span attributes/scrubbing, flush
requeue, LangSmith/OTel mock-transport exporters, Prometheus exposition,
ops_summary aggregation, and log formatter scrubbing."""

from __future__ import annotations

import json
import logging
import unittest
from pathlib import Path
from typing import Any

_BOOTSTRAP = Path(__file__).resolve().parent / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})

import httpx

from alba_one.core.logging import StructuredJSONFormatter, set_request_context
from alba_one.observability import (
    LangSmithExporter,
    OTelHttpExporter,
    ops_summary,
    render_prometheus,
)
from alba_one.observability.spans import SpanRecord, scrub_attributes
from alba_one.observability.telemetry import BoundedSpanTelemetryRecorder

SECRET = "sk-1234567890abcdefghij"
RAW_PROMPT = "RAW-PROMPT-TEXT-should-never-export"


def make_span(**overrides: Any) -> SpanRecord:
    fields: dict[str, Any] = {
        "span_id": "sp_test_1",
        "parent_span_id": None,
        "trace_id": "tr_test_1",
        "tenant_id": "tenant_alpha",
        "decision_id": "dec_1",
        "run_id": "run_1",
        "attempt": 1,
        "phase_step": "hypothesis",
        "kind": "llm",
        "model_or_tool": "gpt-4o-mini-2024-07-18",
        "provider": "openai",
        "prompt_version": None,
        "guardrail_version": None,
        "model_config_version": "1.0",
        "tool_def_hash": None,
        "app_version": "0.9.0",
        "lang": "en",
        "tokens_in": 1000,
        "tokens_out": 500,
        "tokens_estimated": False,
        "latency_ms": 250.0,
        "ttfb_ms": None,
        "status": "ok",
        "error_type": None,
        "retry_count": 0,
        "cache_hit": False,
        "cost_amount": 0.001,
        "cost_currency": "USD",
        "price_table_version": "2026-10-24.v1",
        "cost_estimated": False,
        "started_at": "2026-12-17T10:00:00+00:00",
    }
    fields.update(overrides)
    return SpanRecord(**fields)


class TestSpanAttributesScrubbing(unittest.TestCase):
    def test_attributes_scrubbed_recursively_on_record(self) -> None:
        rec = BoundedSpanTelemetryRecorder(capture_content=False)
        span = rec.record_span(
            trace_id="tr_attr",
            tenant_id="tenant_alpha",
            decision_id="dec_1",
            run_id="run_1",
            phase_step="api_request",
            kind="api",
            model_or_tool="POST /api/v1/decisions",
            provider="internal",
            latency_ms=42.0,
            attributes={
                "route": "/api/v1/decisions",
                "tokens_in": 123,
                "_auth": {"sub": "user_1", "token": SECRET},
                "authorization": f"Bearer {SECRET}",
                "nested": {
                    "api_key": SECRET,
                    "secret": SECRET,
                    "password": "hunter2",
                    "note": f"mail user@example.com key={SECRET} tel 090-1234-5678",
                    "items": [{"token": SECRET, "policy": "pii_block"}],
                },
                "prompt": RAW_PROMPT,
            },
        )
        assert span is not None
        serialised = json.dumps(span.to_dict())
        self.assertNotIn(SECRET, serialised)
        self.assertNotIn(RAW_PROMPT, serialised)
        self.assertNotIn("user@example.com", serialised)
        self.assertNotIn("090-1234-5678", serialised)
        self.assertNotIn("_auth", span.attributes)
        self.assertNotIn("authorization", span.attributes)
        self.assertEqual(span.attributes["route"], "/api/v1/decisions")
        self.assertEqual(span.attributes["tokens_in"], 123)
        self.assertEqual(span.attributes["nested"]["items"][0], {"policy": "pii_block"})

    def test_direct_span_record_and_new_phase_kind_values(self) -> None:
        span = make_span(
            phase_step="approval",
            kind="graph_node",
            attributes={"token": SECRET, "node": "approval_gate"},
        )
        self.assertEqual(span.attributes, {"node": "approval_gate"})
        outcome = make_span(phase_step="outcome", kind="memory")
        self.assertEqual(outcome.phase_step, "outcome")
        self.assertEqual(scrub_attributes({"a": [1, "x@y.example"]})["a"][0], 1)


class TestFlushRequeueAndCounters(unittest.TestCase):
    def _record(self, rec: BoundedSpanTelemetryRecorder, **kw: Any) -> SpanRecord:
        defaults: dict[str, Any] = {
            "trace_id": "tr_flush",
            "tenant_id": "tenant_alpha",
            "decision_id": "dec_1",
            "run_id": "run_1",
            "phase_step": "hypothesis",
            "kind": "llm",
            "model_or_tool": "gpt-4o-mini-2024-07-18",
            "provider": "openai",
            "latency_ms": 100.0,
            "reported_tokens_in": 1000,
            "reported_tokens_out": 500,
        }
        defaults.update(kw)
        span = rec.record_span(**defaults)
        assert span is not None
        return span

    def test_db_failure_requeues_batch_then_recovers(self) -> None:
        attempts = {"n": 0}
        written: list[str] = []

        def flaky_db(batch: list[SpanRecord]) -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("simulated Postgres outage")
            written.extend(s.span_id for s in batch)

        rec = BoundedSpanTelemetryRecorder(db_writer=flaky_db)
        first = self._record(rec)
        second = self._record(rec)
        self.assertEqual(rec.flush(), 0)
        self.assertEqual(rec.db_write_failures, 1)
        # Batch requeued at the front, order preserved, nothing lost.
        self.assertEqual([s.span_id for s in rec.queue], [first.span_id, second.span_id])
        self.assertEqual(rec.flush(), 2)
        self.assertEqual(written, [first.span_id, second.span_id])
        self.assertEqual(len(rec.flushed_spans), 2)

    def test_requeue_overflow_is_bounded_and_counted_as_dropped(self) -> None:
        rec = BoundedSpanTelemetryRecorder(max_queue_size=2)

        def db_writer_that_enqueues_then_fails(_batch: list[SpanRecord]) -> None:
            self._record(rec, phase_step="judge")
            raise RuntimeError("outage")

        rec._db_writer = db_writer_that_enqueues_then_fails
        self._record(rec)
        self._record(rec)
        self.assertEqual(rec.flush(), 0)
        self.assertEqual(len(rec.queue), 2)  # 1 requeued + 1 enqueued during flush
        self.assertEqual(rec.spans_dropped, 1)

    def test_flushed_spans_capped(self) -> None:
        rec = BoundedSpanTelemetryRecorder(flushed_maxlen=3)
        for _ in range(5):
            self._record(rec)
            rec.flush()
        self.assertEqual(len(rec.flushed_spans), 3)

    def test_counters_and_exporter_failures(self) -> None:
        def failing_otel(_span: SpanRecord, _meta: dict[str, Any]) -> None:
            raise RuntimeError("collector down")

        rec = BoundedSpanTelemetryRecorder(otel_exporter=failing_otel)
        self._record(rec)
        self._record(rec, status="error", error_type="TimeoutError")
        self._record(
            rec,
            phase_step="input_guardrail",
            kind="guardrail",
            model_or_tool="input_guardrail",
            status="blocked",
            reported_tokens_in=0,
            reported_tokens_out=0,
            attributes={"policy": "pii_block"},
        )
        self._record(rec, cache_hit=True)
        self._record(
            rec,
            status="blocked",
            attributes={"budget_blocked": True, "policy": "budget"},
        )
        counters = rec.counters()
        self.assertEqual(counters["spans_total"], 5)
        self.assertEqual(counters["spans_by_status"]["blocked"], 2)
        self.assertEqual(counters["guardrail_blocks"], 1)
        self.assertEqual(counters["guardrail_blocks_by_policy"], {"pii_block": 1})
        self.assertEqual(counters["errors"], 1)
        self.assertEqual(counters["cache_hits"], 1)
        self.assertEqual(counters["budget_blocked"], 1)
        self.assertGreater(counters["cost_usd_total"], 0)
        self.assertEqual(counters["tokens_in"], 4000)
        self.assertEqual(counters["otel_export_failures"], 5)
        self.assertEqual(rec.otel_export_failures, 5)
        health = rec.health_counters()
        self.assertEqual(health["otel_export_failures"], 5)
        self.assertEqual(health["exporter_failures"], 5)


class TestExportersMockTransport(unittest.TestCase):
    def _span_with_secrets(self) -> SpanRecord:
        return make_span(
            status="error",
            error_type="ProviderError",
            captured_prompt_redacted=None,
            captured_output_redacted=None,
            attributes={"_auth": {"token": SECRET}, "api_key": SECRET, "route": "/x"},
        )

    def test_langsmith_payload_no_secrets_no_raw_prompt(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={})

        exporter = LangSmithExporter(
            api_key="test-key-not-real",
            project="alba-one-test",
            transport=httpx.MockTransport(handler),
        )
        exporter(self._span_with_secrets(), {"hide_inputs": True, "hide_outputs": True})
        self.assertTrue(captured["url"].endswith("/runs/batch"))
        self.assertEqual(captured["headers"]["x-api-key"], "test-key-not-real")
        body = json.dumps(captured["body"])
        self.assertNotIn(SECRET, body)
        self.assertNotIn(RAW_PROMPT, body)
        self.assertNotIn("_auth", body)
        run = captured["body"]["post"][0]
        self.assertEqual(captured["body"]["patch"], [])
        self.assertEqual(run["name"], "alba_one.hypothesis")
        self.assertEqual(run["run_type"], "llm")
        self.assertEqual(run["inputs"], {})
        self.assertEqual(run["outputs"], {})
        self.assertEqual(run["error"], "ProviderError")
        self.assertIn("tenant:tenant_alpha", run["tags"])
        self.assertEqual(run["extra"]["metadata"]["tenant_id"], "tenant_alpha")
        self.assertEqual(run["extra"]["metadata"]["tokens_in"], 1000)
        # Deterministic UUIDv5 ids.
        again = exporter.build_run(self._span_with_secrets(), {})
        self.assertEqual(again["id"], run["id"])
        self.assertEqual(again["trace_id"], run["trace_id"])

    def test_langsmith_capture_content_only_redacted_text(self) -> None:
        span = make_span(captured_prompt_redacted="hello [PII_EMAIL]")
        exporter = LangSmithExporter(
            api_key="k",
            project="p",
            transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
            capture_content=True,
        )
        run = exporter.build_run(span, {"hide_inputs": False, "hide_outputs": False})
        self.assertEqual(run["inputs"], {"prompt": "hello [PII_EMAIL]"})

    def test_langsmith_http_error_raises_and_recorder_counts(self) -> None:
        exporter = LangSmithExporter(
            api_key="k",
            project="p",
            transport=httpx.MockTransport(lambda _r: httpx.Response(500)),
        )
        with self.assertRaises(httpx.HTTPStatusError):
            exporter(make_span(), {})
        rec = BoundedSpanTelemetryRecorder(langsmith_exporter=exporter)
        span = rec.record_span(
            trace_id="tr_ls",
            tenant_id="tenant_alpha",
            run_id="run_1",
            phase_step="judge",
            kind="llm",
            model_or_tool="gpt-4o-mini-2024-07-18",
            provider="openai",
            latency_ms=10.0,
        )
        self.assertIsNotNone(span)  # exporter failure never breaks recording
        self.assertEqual(rec.langsmith_export_failures, 1)

    def test_otel_payload_structure_no_secrets(self) -> None:
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={})

        exporter = OTelHttpExporter(
            endpoint="http://collector:4318",
            service_name="alba-one-test",
            transport=httpx.MockTransport(handler),
        )
        exporter(self._span_with_secrets(), {})
        self.assertTrue(captured["url"].endswith("/v1/traces"))
        body = json.dumps(captured["body"])
        self.assertNotIn(SECRET, body)
        self.assertNotIn("_auth", body)
        resource_span = captured["body"]["resourceSpans"][0]
        self.assertEqual(
            resource_span["resource"]["attributes"][0]["value"]["stringValue"],
            "alba-one-test",
        )
        otlp_span = resource_span["scopeSpans"][0]["spans"][0]
        self.assertEqual(len(otlp_span["traceId"]), 32)
        self.assertEqual(len(otlp_span["spanId"]), 16)
        int(otlp_span["traceId"], 16)  # valid hex
        self.assertEqual(otlp_span["name"], "alba_one.hypothesis")
        self.assertEqual(otlp_span["status"]["code"], 2)
        self.assertGreater(int(otlp_span["endTimeUnixNano"]), int(otlp_span["startTimeUnixNano"]))
        attrs = {a["key"]: a["value"] for a in otlp_span["attributes"]}
        self.assertEqual(attrs["alba_one.tenant_id"], {"stringValue": "tenant_alpha"})
        self.assertEqual(attrs["alba_one.tokens_in"], {"intValue": "1000"})

    def test_otel_http_error_raises(self) -> None:
        exporter = OTelHttpExporter(
            endpoint="http://collector:4318",
            transport=httpx.MockTransport(lambda _r: httpx.Response(503)),
        )
        with self.assertRaises(httpx.HTTPStatusError):
            exporter(make_span(), {})


class TestPrometheusRendering(unittest.TestCase):
    def test_metric_names_labels_histogram_and_cost_limit(self) -> None:
        spans = [
            make_span(span_id="sp_1", latency_ms=300.0, cost_amount=0.002),
            make_span(
                span_id="sp_2",
                phase_step="input_guardrail",
                kind="guardrail",
                model_or_tool='guard"rail\\x',
                status="blocked",
                latency_ms=50.0,
                tokens_in=0,
                tokens_out=0,
                cost_amount=0.0,
                attributes={"policy": "pii_block"},
            ),
            make_span(
                span_id="sp_3",
                decision_id="dec_2",
                status="cache_hit",
                cache_hit=True,
                latency_ms=10.0,
                cost_amount=0.0,
            ),
            make_span(span_id="sp_4", tenant_id="tenant_beta", cost_amount=9.99),
        ]
        text = render_prometheus(
            spans,
            tenant_id="tenant_alpha",
            daily_cost_limit_usd=1.0,
            counters={"queue_depth": 3, "otel_export_failures": 2},
        )
        self.assertIn("# TYPE alba_one_spans_total counter", text)
        self.assertIn(
            'alba_one_spans_total{kind="llm",phase_step="hypothesis",status="ok"} 1', text
        )
        self.assertIn('alba_one_guardrail_blocks_total{policy="pii_block"} 1', text)
        self.assertIn('alba_one_llm_cost_usd_total{model="gpt-4o-mini-2024-07-18"}', text)
        self.assertIn('alba_one_llm_tokens_total{direction="input"', text)
        self.assertIn("alba_one_cache_hits_total 1", text)
        # Per-decision latency: dec_1 = 350ms, dec_2 = 10ms.
        self.assertIn('alba_one_decision_latency_ms_bucket{le="100"} 1', text)
        self.assertIn('alba_one_decision_latency_ms_bucket{le="500"} 2', text)
        self.assertIn('alba_one_decision_latency_ms_bucket{le="+Inf"} 2', text)
        self.assertIn("alba_one_decision_latency_ms_count 2", text)
        self.assertIn("alba_one_decision_latency_ms_sum 360", text)
        self.assertIn('alba_one_tenant_daily_cost_usd{tenant_id="tenant_alpha"} 0.002', text)
        self.assertIn('alba_one_tenant_daily_cost_limit_usd{tenant_id="tenant_alpha"} 1', text)
        self.assertNotIn("tenant_beta", text)  # tenant-filtered
        self.assertIn("alba_one_telemetry_queue_depth 3", text)
        self.assertIn("alba_one_telemetry_otel_export_failures_total 2", text)

    def test_guardrail_policy_falls_back_to_model_or_tool_and_labels_escaped(self) -> None:
        spans = [
            make_span(
                kind="guardrail",
                phase_step="output_guardrail",
                model_or_tool='out"put\\guard',
                status="blocked",
            )
        ]
        text = render_prometheus(spans)
        self.assertIn('alba_one_guardrail_blocks_total{policy="out\\"put\\\\guard"} 1', text)
        self.assertNotIn("alba_one_tenant_daily_cost_limit_usd", text)  # no limit given


class TestOpsSummary(unittest.TestCase):
    def test_aggregation_cache_savings_error_rate_budget_near_cap(self) -> None:
        spans = [
            make_span(span_id="sp_1", latency_ms=100.0, cost_amount=0.40),
            make_span(span_id="sp_2", latency_ms=200.0, cost_amount=0.30, retry_count=2),
            make_span(
                span_id="sp_3",
                latency_ms=300.0,
                status="error",
                error_type="ProviderError",
                cost_amount=0.10,
            ),
            make_span(
                span_id="sp_4",
                latency_ms=400.0,
                status="cache_hit",
                cache_hit=True,
                cost_amount=0.0,
                tokens_in=1_000_000,
                tokens_out=0,
            ),
            make_span(
                span_id="sp_5",
                latency_ms=500.0,
                phase_step="input_guardrail",
                kind="guardrail",
                model_or_tool="input_guardrail",
                status="blocked",
                cost_amount=0.0,
                attributes={"policy": "pii_block"},
            ),
            make_span(
                span_id="sp_6",
                latency_ms=600.0,
                status="timeout",
                cost_amount=0.10,
                attributes={"budget_blocked": True},
            ),
            make_span(span_id="sp_other", tenant_id="tenant_beta", cost_amount=99.0),
        ]
        summary = ops_summary(spans, tenant_id="tenant_alpha", daily_cost_limit_usd=1.0)
        self.assertEqual(summary["span_count"], 6)
        self.assertAlmostEqual(summary["error_rate"], round(2 / 6, 4))
        self.assertEqual(summary["blocked_count"], 1)
        self.assertEqual(summary["guardrail_blocks_by_policy"], {"pii_block": 1})
        self.assertEqual(summary["latency"]["status"], "ok")
        self.assertEqual(summary["latency"]["p50_ms"], 350.0)
        self.assertAlmostEqual(summary["cost_usd"], 0.90)
        self.assertEqual(summary["cost_by_decision_top"][0]["decision_id"], "dec_1")
        self.assertAlmostEqual(summary["cache_hit_ratio"], round(1 / 6, 4))
        # 1M input tokens of gpt-4o-mini at $0.15/1M would have cost $0.15.
        self.assertAlmostEqual(summary["estimated_cache_savings_usd"], 0.15)
        self.assertTrue(summary["cache_savings_estimated"])
        self.assertEqual(summary["retry_count"], 2)
        self.assertEqual(summary["budget_blocked_count"], 1)
        self.assertAlmostEqual(summary["budget"]["ratio"], 0.9)
        self.assertTrue(summary["budget"]["near_cap"])
        self.assertEqual(
            summary["anomalies"],
            {"error_spans": 1, "timeout_spans": 1, "blocked_spans": 1},
        )

    def test_ops_summary_empty_and_unpriced_cache(self) -> None:
        summary = ops_summary([], tenant_id="tenant_alpha")
        self.assertEqual(summary["span_count"], 0)
        self.assertEqual(summary["error_rate"], 0.0)
        self.assertIsNone(summary["budget"]["ratio"])
        self.assertFalse(summary["budget"]["near_cap"])
        unpriced = ops_summary(
            [
                make_span(
                    model_or_tool="unpriced.tool",
                    status="cache_hit",
                    cache_hit=True,
                    cost_amount=0.0,
                )
            ],
            tenant_id="tenant_alpha",
        )
        self.assertEqual(unpriced["estimated_cache_savings_usd"], 0.0)


class TestLogFormatterScrubbing(unittest.TestCase):
    def test_message_structured_data_and_exception_scrubbed(self) -> None:
        set_request_context(trace_id="tr_log", request_id="req_log", tenant_id="tenant_alpha")
        formatter = StructuredJSONFormatter()
        try:
            raise RuntimeError(f"upstream failed api_key={SECRET} for user@example.com")
        except RuntimeError:
            import sys

            exc_info = sys.exc_info()
        record = logging.LogRecord(
            name="alba_one",
            level=logging.ERROR,
            pathname=__file__,
            lineno=10,
            msg=f"decision failed token={SECRET} tel 090-1234-5678",
            args=(),
            exc_info=exc_info,
        )
        record.structured_data = {  # type: ignore[attr-defined]
            "_auth": {"sub": "user_1", "token": SECRET},
            "duration_ms": 123.4,
            "status": "error",
            "nested": {"authorization": f"Bearer {SECRET}", "note": "mail user@example.com"},
            "tokens_in": 42,
        }
        rendered = formatter.format(record)
        payload = json.loads(rendered)
        self.assertNotIn(SECRET, rendered)
        self.assertNotIn("user@example.com", rendered)
        self.assertNotIn("090-1234-5678", rendered)
        self.assertNotIn("_auth", payload)
        self.assertNotIn("authorization", payload["nested"])
        self.assertEqual(payload["duration_ms"], 123.4)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["tokens_in"], 42)
        self.assertEqual(payload["trace_id"], "tr_log")
        self.assertIn("exception", payload)


if __name__ == "__main__":
    unittest.main()
