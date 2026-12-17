"""DeepEval suite with deterministic fake judge (Step 10, `evals/deepeval_eval.py`).

Runs real DeepEval metric computations offline:
- Retriever goldens (60 draft, 30 JA / 30 EN): ContextualRecall,
  ContextualPrecision, ContextualRelevancy, Faithfulness, AnswerRelevancy
  over the hybrid+rerank+corrective pipeline (fake embeddings/reranker,
  synthetic demo KB) with an extractive answer baseline.
- Hypothesis goldens (12 draft): GEval dimensions designed in
  `hypothesis_eval` (numeric_honesty, evidence_diversity,
  assumption_explicitness, falsifiability_clarity) over hypothesis
  pipeline output.

Judge = `DeterministicFakeJudge` (lexical overlap). Scores are harness /
regression evidence in fake-judge mode, NOT live-judge quality. Live
judge (EVAL_JUDGE_MODEL via gateway) is a user keys/spend gate.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
_BOOTSTRAP = _ROOT / "apps" / "api" / "tests" / "unit" / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evals.fake_judge import FAKE_JUDGE_MODEL_NAME, DeterministicFakeJudge, containment

GEVAL_CRITERIA = {
    "numeric_honesty": (
        "Hypotheses must not present numbers that are not grounded in the "
        "cited evidence; gaps and uncertainty must be acknowledged."
    ),
    "evidence_diversity": (
        "Hypotheses should draw on diverse evidence sources and include "
        "counter-evidence, not a single source repeated."
    ),
    "assumption_explicitness": ("Each hypothesis must state its assumptions and risks explicitly."),
    "falsifiability_clarity": (
        "Each hypothesis must state clearly what evidence would change the conclusion."
    ),
}


def _extractive_answer(question: str, chunks: list[dict[str, Any]]) -> str:
    """Extractive baseline: chunk sentences most overlapping the question."""
    from evals.fake_judge import split_sentences

    sentences: list[str] = []
    for chunk in chunks[:3]:
        sentences.extend(split_sentences(str(chunk.get("text", ""))))
    if not sentences:
        return ""
    ranked = sorted(sentences, key=lambda s: containment(question, s), reverse=True)
    return " ".join(ranked[:2])


def _summarise(scores: list[float]) -> dict[str, Any]:
    if not scores:
        return {"count": 0, "mean": None, "min": None, "p25": None, "median": None}
    ordered = sorted(scores)
    return {
        "count": len(scores),
        "mean": round(statistics.fmean(scores), 4),
        "min": round(ordered[0], 4),
        "p25": round(ordered[max(0, int(0.25 * len(ordered)) - 1)], 4),
        "median": round(statistics.median(scores), 4),
    }


def evaluate_deepeval(
    *, allow_draft: bool = False, smoke_limit: int | None = None
) -> dict[str, Any]:
    import deepeval
    from deepeval.metrics import (
        AnswerRelevancyMetric,
        ContextualPrecisionMetric,
        ContextualRecallMetric,
        ContextualRelevancyMetric,
        FaithfulnessMetric,
        GEval,
    )
    from deepeval.test_case import LLMTestCase, LLMTestCaseParams

    from alba_one.agents.hypothesis.graph import run_hypothesis_pipeline
    from alba_one.kb.indexer import build_default_demo_kb, find_repo_root
    from alba_one.retrieval.pipeline import RetrievalPipeline

    root = find_repo_root()
    retriever_items: list[dict[str, Any]] = json.loads(
        (root / "goldens" / "retriever.json").read_text(encoding="utf-8")
    )
    hypothesis_raw = json.loads((root / "goldens" / "hypotheses.json").read_text(encoding="utf-8"))
    hypothesis_items: list[dict[str, Any]] = hypothesis_raw.get("items", [])
    draft = sum(1 for i in retriever_items + hypothesis_items if i.get("status") == "draft")
    if draft and not allow_draft:
        raise RuntimeError(f"Refusing DeepEval run on {draft} draft goldens. Pass --allow-draft.")
    if smoke_limit:
        retriever_items = retriever_items[:smoke_limit]
        hypothesis_items = hypothesis_items[: max(1, smoke_limit // 5)]

    judge = DeterministicFakeJudge()
    indexer, _, _ = build_default_demo_kb(repo_root=root)
    pipeline = RetrievalPipeline(indexer=indexer, rerank_top_k=5)

    metric_classes = {
        "contextual_recall": ContextualRecallMetric,
        "contextual_precision": ContextualPrecisionMetric,
        "contextual_relevancy": ContextualRelevancyMetric,
        "faithfulness": FaithfulnessMetric,
        "answer_relevancy": AnswerRelevancyMetric,
    }
    per_metric: dict[str, list[float]] = {k: [] for k in metric_classes}
    per_metric_lang: dict[str, dict[str, list[float]]] = {
        k: {"ja": [], "en": []} for k in metric_classes
    }
    failures: list[dict[str, Any]] = []

    for item in retriever_items:
        lang = str(item.get("lang", "ja"))
        out = pipeline.run(
            str(item["input"]),
            tenant_id="tenant_alba_demo",
            caller_role="analyst",
            lang=lang,
            retrieval_mode="hybrid",  # type: ignore[arg-type]
            use_reranker=True,
            use_corrective=True,
        )
        chunks = out.final_chunks
        test_case = LLMTestCase(
            input=str(item["input"]),
            actual_output=_extractive_answer(str(item["input"]), chunks),
            expected_output=str(item.get("expected_output", "")),
            retrieval_context=[str(c.get("text", "")) for c in chunks],
        )
        for name, cls in metric_classes.items():
            metric = cls(model=judge, async_mode=False, include_reason=False)
            try:
                metric.measure(test_case)
                score = float(metric.score or 0.0)
            except Exception as exc:  # recorded, never silently dropped
                failures.append({"item": item.get("id"), "metric": name, "error": str(exc)[:200]})
                continue
            per_metric[name].append(score)
            if lang in per_metric_lang[name]:
                per_metric_lang[name][lang].append(score)

    geval_scores: dict[str, list[float]] = {k: [] for k in GEVAL_CRITERIA}
    for item in hypothesis_items:
        result = run_hypothesis_pipeline(
            str(item["question"]),
            tenant_id="tenant_alba_demo",
            lang=str(item.get("lang", "ja")),
        )
        actual = "\n".join(
            f"{h.statement} Assumptions: {'; '.join(h.assumptions)}. "
            f"Risks: {'; '.join(h.risks)}. "
            f"What would change my mind: {h.what_would_change_my_mind}. "
            f"Acknowledged gaps: {'; '.join(h.acknowledged_gaps)}. "
            f"Citations: {len(h.citations)} evidence sources. "
            f"Baseline: {h.is_baseline}. Counter evidence queries: "
            f"{result.counter_evidence_queries_run}."
            for h in result.hypotheses
        )
        evidence = [str(c.quote or c.evidence_id) for h in result.hypotheses for c in h.citations]
        geval_expected = {
            "numeric_honesty": "Numbers grounded in cited evidence sources, "
            "acknowledged gaps and uncertainty stated",
            "evidence_diversity": "Diverse evidence sources, counter evidence "
            "queries, baseline hypothesis included",
            "assumption_explicitness": "Assumptions and risks explicitly "
            "stated for each hypothesis",
            "falsifiability_clarity": "What would change my mind stated "
            "clearly for each hypothesis",
        }
        for name, criteria in GEVAL_CRITERIA.items():
            test_case = LLMTestCase(
                input=str(item["question"]),
                actual_output=actual,
                expected_output=geval_expected[name],
                retrieval_context=evidence or ["(no citations)"],
            )
            metric = GEval(
                name=name,
                criteria=criteria,
                evaluation_params=[
                    LLMTestCaseParams.INPUT,
                    LLMTestCaseParams.ACTUAL_OUTPUT,
                    LLMTestCaseParams.EXPECTED_OUTPUT,
                    LLMTestCaseParams.RETRIEVAL_CONTEXT,
                ],
                model=judge,
                async_mode=False,
            )
            try:
                metric.measure(test_case)
                # DeepEval GEval already normalises its 0-10 raw score to 0-1.
                geval_scores[name].append(round(float(metric.score or 0.0), 4))
            except Exception as exc:
                failures.append(
                    {"item": item.get("id"), "metric": f"geval_{name}", "error": str(exc)[:200]}
                )

    return {
        "suite": "deepeval_eval",
        "deepeval_version": getattr(deepeval, "__version__", "unknown"),
        "judge_mode": "fake",
        "judge_model": FAKE_JUDGE_MODEL_NAME,
        "judge_calls": judge.calls,
        "live_judge": "not run — user keys/spend gate",
        "goldens_status": "draft (unreviewed)",
        "retriever_items_evaluated": len(retriever_items),
        "hypothesis_items_evaluated": len(hypothesis_items),
        "answer_baseline": "extractive top-overlap sentences from retrieved chunks",
        "retrieval_mode": "hybrid+FakeReranker+corrective, hash embeddings, synthetic demo KB",
        "metrics": {k: _summarise(v) for k, v in per_metric.items()},
        "metrics_by_lang": {
            k: {lang: _summarise(v) for lang, v in langs.items()}
            for k, langs in per_metric_lang.items()
        },
        "geval_metrics_normalised_0_1": {k: _summarise(v) for k, v in geval_scores.items()},
        "metric_failures": failures,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ALBA ONE DeepEval suite (fake judge)")
    parser.add_argument("--allow-draft", action="store_true")
    parser.add_argument("--smoke", type=int, default=None)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    report = evaluate_deepeval(allow_draft=args.allow_draft, smoke_limit=args.smoke)
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
