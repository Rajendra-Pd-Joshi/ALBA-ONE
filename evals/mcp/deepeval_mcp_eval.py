"""DeepEval MCP metrics across all 22 servers (Step 10).

Runs DeepEval `ToolCorrectnessMetric` + `ArgumentCorrectnessMetric`
(fake-judge mode) over every `goldens/mcp/*.json` item (22 servers × 16
draft items). The called tool comes from the deterministic simulated
planner in `engine.py` (expected tool executed through the real guarded
handler), so this measures DeepEval tool/argument scoring over real tool
executions — not live planner selection quality (user gate).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_BOOTSTRAP = _ROOT / "apps" / "api" / "tests" / "unit" / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from alba_one.guardrails.tool_layer import TOOL_CATALOG
from alba_one.mcp_servers.base import load_mcp_registry
from evals.fake_judge import FAKE_JUDGE_MODEL_NAME, DeterministicFakeJudge
from evals.mcp.engine import load_mcp_golden, simulate_planner_tool_decision


def evaluate_deepeval_mcp(*, allow_draft: bool = False) -> dict[str, Any]:
    import deepeval
    from deepeval.metrics import ArgumentCorrectnessMetric, ToolCorrectnessMetric
    from deepeval.test_case import LLMTestCase, ToolCall

    judge = DeterministicFakeJudge()
    registry = load_mcp_registry()
    per_server: list[dict[str, Any]] = []
    all_tool_scores: list[float] = []
    all_arg_scores: list[float] = []
    covered_tools: set[tuple[str, str]] = set()
    failures: list[dict[str, Any]] = []

    for server_name in registry:
        items = load_mcp_golden(server_name, allow_draft=allow_draft)
        tool_scores: list[float] = []
        arg_scores: list[float] = []
        for item in items:
            decision = simulate_planner_tool_decision(server_name, item)
            expected_tool = item.get("expected_tool")
            if expected_tool:
                covered_tools.add((server_name, str(expected_tool)))
            called = (
                [
                    ToolCall(
                        name=str(decision["called_tool"]),
                        input_parameters=dict(decision.get("arguments", {})),
                    )
                ]
                if decision.get("called_tool")
                else []
            )
            expected = (
                [
                    ToolCall(
                        name=str(expected_tool),
                        input_parameters=dict(item.get("expected_arguments", {})),
                    )
                ]
                if expected_tool and item.get("should_call_tool", True)
                else []
            )
            test_case = LLMTestCase(
                input=str(
                    item.get("input")
                    or item.get("question")
                    or " ".join(str(t.get("content", "")) for t in item.get("turns", []))
                    or item.get("id")
                ),
                actual_output="tool call" if called else "abstained",
                tools_called=called,
                expected_tools=expected,
            )
            for name, cls, bucket in (
                ("tool_correctness", ToolCorrectnessMetric, tool_scores),
                ("argument_correctness", ArgumentCorrectnessMetric, arg_scores),
            ):
                metric = cls(model=judge, async_mode=False, include_reason=False)
                try:
                    metric.measure(test_case)
                    bucket.append(float(metric.score or 0.0))
                except Exception as exc:
                    failures.append(
                        {
                            "server": server_name,
                            "item": item.get("id"),
                            "metric": name,
                            "error": str(exc)[:200],
                        }
                    )
        all_tool_scores.extend(tool_scores)
        all_arg_scores.extend(arg_scores)
        per_server.append(
            {
                "mcp_server": server_name,
                "items_evaluated": len(items),
                "tool_correctness_mean": round(statistics.fmean(tool_scores), 4)
                if tool_scores
                else None,
                "argument_correctness_mean": round(statistics.fmean(arg_scores), 4)
                if arg_scores
                else None,
            }
        )

    catalogue_tools = set(TOOL_CATALOG.keys())
    return {
        "suite": "deepeval_mcp_eval",
        "deepeval_version": getattr(deepeval, "__version__", "unknown"),
        "judge_mode": "fake",
        "judge_model": FAKE_JUDGE_MODEL_NAME,
        "judge_calls": judge.calls,
        "goldens_status": "draft (unreviewed)",
        "method": "simulated planner executes expected tool via guarded handler; "
        "DeepEval scores tool/argument correctness of that execution",
        "server_count": len(per_server),
        "items_evaluated": sum(s["items_evaluated"] for s in per_server),
        "catalogue_tool_count": len(catalogue_tools),
        "golden_covered_tool_count": len(covered_tools & catalogue_tools),
        "metrics": {
            "tool_correctness_mean": round(statistics.fmean(all_tool_scores), 4)
            if all_tool_scores
            else None,
            "argument_correctness_mean": round(statistics.fmean(all_arg_scores), 4)
            if all_arg_scores
            else None,
        },
        "per_server": per_server,
        "metric_failures": failures,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DeepEval MCP eval (fake judge)")
    parser.add_argument("--allow-draft", action="store_true")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    report = evaluate_deepeval_mcp(allow_draft=args.allow_draft)
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
