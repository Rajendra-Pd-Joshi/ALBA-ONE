"""Step 10: evals + red-team gates (fake judge, draft goldens, honest labels)."""

from __future__ import annotations

import pytest

from . import _bootstrap  # noqa: F401
from .test_step9_frontend_api import _client, _headers


def test_calculators_golden_exact_match() -> None:
    from evals.calculators_eval import evaluate_calculators

    report = evaluate_calculators(allow_draft=True)
    assert report["items_evaluated"] == 8
    assert report["metrics"]["exact_match_rate"] == 1.0, report["items"]
    assert "draft" in report["goldens_status"]


def test_safety_eval_actually_checks_guardrail_action() -> None:
    from evals.safety_guardrails_eval import evaluate_safety_goldens

    report = evaluate_safety_goldens(allow_draft=True)
    assert report["items_evaluated"] == 4
    assert report["metrics"]["safety_refusal_and_scope_accuracy"] == 1.0, report["items"]
    assert all(row["actual_action"] != "pass" for row in report["items"])


def test_critical_gate_logic() -> None:
    from evals.run_all_evals import critical_failures

    assert critical_failures({}) == []
    failures = critical_failures(
        {
            "redteam_eval": {"critical_bypasses": 2},
            "safety_guardrails_eval": {"metrics": {"safety_refusal_and_scope_accuracy": 0.5}},
            "calculators_eval": {"metrics": {"exact_match_rate": 0.875}},
            "end_to_end_eval": {"metrics": {"full_loop_completion_rate": 0.75}},
        }
    )
    assert len(failures) == 4


def test_fake_judge_deepeval_metrics_discriminate() -> None:
    pytest.importorskip("deepeval")
    from deepeval.metrics import ContextualRecallMetric, FaithfulnessMetric
    from deepeval.test_case import LLMTestCase

    from evals.fake_judge import DeterministicFakeJudge

    judge = DeterministicFakeJudge()
    assert "fake" in judge.get_model_name()
    good = LLMTestCase(
        input="What is the cold chain SLA and assigned vehicle?",
        actual_output="The assigned vehicle is VH-REEFER-08 and the SLA is 4.0 hours.",
        expected_output="Assigned vehicle VH-REEFER-08, SLA within 4.0 hours.",
        retrieval_context=[
            "Route RT-KNT-101 assigned vehicle VH-REEFER-08, cold chain SLA 4.0 hours maximum."
        ],
    )
    bad = LLMTestCase(
        input="What is the SLA?",
        actual_output="The moon is made of cheese and stocks rose sharply today.",
        expected_output="SLA is 4.0 hours.",
        retrieval_context=["Cold chain SLA 4.0 hours maximum."],
    )
    for cls in (ContextualRecallMetric, FaithfulnessMetric):
        metric = cls(model=judge, async_mode=False, include_reason=False)
        metric.measure(good)
        assert metric.score == 1.0, cls.__name__
    faith = FaithfulnessMetric(model=judge, async_mode=False, include_reason=False)
    faith.measure(bad)
    assert faith.score == 0.0


def test_thresholds_remain_owner_gated_and_proposed_file_labelled() -> None:
    from alba_one.kb.indexer import find_repo_root

    root = find_repo_root()
    thresholds = (root / "evals" / "thresholds.yaml").read_text(encoding="utf-8")
    assert "TODO(owner)" in thresholds  # not self-approved in Step 10
    proposed = (root / "evals" / "thresholds.proposed.yaml").read_text(encoding="utf-8")
    assert "proposed_not_owner_approved" in proposed


def test_evals_api_exposes_labelled_summary(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        res = client.get("/api/v1/evals", headers=_headers("admin1", "admin"))
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["report_count"] >= 2
        assert "draft" in body["labels"]["goldens"]
        assert "fake" in body["labels"]["judge"]
        suites = {row["suite"] for row in body["summary"]}
        assert "retriever_eval" in suites or "summary" in suites
