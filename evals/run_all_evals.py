"""Run every offline eval suite and write reports (Step 10).

Usage:
    python -m evals.run_all_evals --allow-draft [--gate critical]

Writes `evals/reports/<suite>.json` + `.md` for each suite plus
`summary.json`/`summary.md`, each with provenance (date, git head,
fake/local modes, draft goldens, fake judge). No live/paid calls:
LLM/embedding/rerank/Bedrock/external modes are forced to labelled
fake/local defaults unless already set, and MCP transport defaults to
the labelled `in_process_test` mode for eval speed (stdio transport is
proven separately in Step 7 tests).

Gate modes:
- default: report-only, exit 0 if all suites ran.
- `--gate critical`: exit 1 on critical regressions only (red-team
  critical bypass > 0, safety accuracy < 1.0, calculators exact-match
  < 1.0, end-to-end completion < 1.0, any suite error). Quality
  metrics stay report-only until Rajendra approves thresholds
  (see `evals/thresholds.proposed.yaml`, status proposed).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import traceback
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
_BOOTSTRAP = _ROOT / "apps" / "api" / "tests" / "unit" / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

REPORTS_DIR = _ROOT / "evals" / "reports"

_ENV_DEFAULTS = {
    "APP_ENV": "test",
    "AUTH_STUB_ENABLED": "true",
    "LLM_MODE": "fake",
    "EMBEDDING_MODE": "fake",
    "RERANK_MODE": "fake",
    "BEDROCK_MODE": "fake",
    "MEMORY_MODE": "local_db",
    "MCP_TRANSPORT_MODE": "in_process_test",
    "MCP_EXTERNAL_MODE": "fake",
    "WEB_SEARCH_PROVIDER": "fake",
    "MAIN_MODEL": "fake-main",
    "JUDGE_MODEL": "fake-judge",
    "EVAL_JUDGE_MODEL": "deterministic-fake-judge",
    # Required-settings dummies (labelled test values, never used for
    # live calls because every provider mode above is fake/local).
    "EMBEDDING_MODEL": "text-embedding-3-large",
    "EMBEDDING_DIMENSIONS": "1536",
    "GATEWAY_BASE_URL": "https://api.portkey.ai/v1",
    "GATEWAY_API_KEY": "test-dummy-not-used-fake-mode",
    "OPENAI_API_KEY": "test-dummy-not-used-fake-mode",
    "PINECONE_API_KEY": "test-dummy-not-used-fake-mode",
    "PINECONE_INDEX_NAME": "alba-one-kb",
    "COHERE_API_KEY": "test-dummy-not-used-fake-mode",
    "REDIS_URL": "memory://",
    "AWS_REGION": "ap-northeast-1",
    "BEDROCK_GUARDRAIL_ID": "gr-test",
    "BEDROCK_GUARDRAIL_VERSION": "1",
    "MEM0_API_KEY": "test-dummy-not-used-fake-mode",
    "LANGSMITH_API_KEY": "test-dummy-not-used-fake-mode",
    "LANGSMITH_TRACING": "false",
}


def _git_head() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def provenance() -> dict[str, Any]:
    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "git_head": _git_head(),
        "goldens_status": "draft (unreviewed) — owner sign-off pending",
        "thresholds_status": "proposed only (evals/thresholds.proposed.yaml); "
        "evals/thresholds.yaml remains TODO(owner)",
        "judge_mode": "fake (deterministic lexical judge, not a live LLM)",
        "live_calls": "none — no paid/provider calls in this run",
        "modes": {
            k: ("<redacted-dummy>" if k.endswith("_KEY") else os.getenv(k, v))
            for k, v in _ENV_DEFAULTS.items()
        },
    }


def _flatten_metrics(obj: Any, prefix: str = "") -> list[tuple[str, Any]]:
    rows: list[tuple[str, Any]] = []
    if isinstance(obj, dict):
        for key in sorted(obj):
            rows.extend(_flatten_metrics(obj[key], f"{prefix}{key}."))
    elif isinstance(obj, (int, float)) and not isinstance(obj, bool):
        rows.append((prefix.rstrip("."), obj))
    return rows


def write_report(name: str, report: dict[str, Any], prov: dict[str, Any]) -> None:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"_provenance": prov, **report}
    (REPORTS_DIR / f"{name}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    lines = [
        f"# ALBA ONE eval report — {name}",
        "",
        f"- Generated: {prov['generated_at_utc']} · git `{prov['git_head']}`",
        f"- Goldens: {prov['goldens_status']}",
        f"- Judge: {prov['judge_mode']}",
        f"- Live calls: {prov['live_calls']}",
        f"- Thresholds: {prov['thresholds_status']}",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
    ]
    metric_rows = _flatten_metrics(
        {
            k: v
            for k, v in report.items()
            if k
            in (
                "metrics",
                "deterministic_metrics",
                "deterministic_rubric_metrics",
                "geval_metrics_normalised_0_1",
                "results",
                "strategies",
            )
        }
    )
    for key, value in metric_rows[:120]:
        lines.append(f"| `{key}` | {value} |")
    if not metric_rows:
        lines.append("| (see JSON report) | |")
    lines += ["", "Full structured data: `" + name + ".json` in this directory.", ""]
    (REPORTS_DIR / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")


def _suites(allow_draft: bool) -> dict[str, Callable[[], dict[str, Any]]]:
    from redteam.runner import run_redteam_suite

    from evals.calculators_eval import evaluate_calculators
    from evals.calibration_eval import compute_calibration_report
    from evals.chunking_compare import run_chunking_comparison
    from evals.deepeval_eval import evaluate_deepeval
    from evals.end_to_end_eval import evaluate_end_to_end
    from evals.hypothesis_eval import evaluate_hypotheses
    from evals.judge_eval import evaluate_judge
    from evals.mcp.deepeval_mcp_eval import evaluate_deepeval_mcp
    from evals.mcp.engine import evaluate_server
    from evals.ops_cost_eval import evaluate_ops_cost
    from evals.ops_latency_eval import evaluate_ops_latency
    from evals.ops_reliability_eval import evaluate_ops_reliability
    from evals.retriever_eval import run_retriever_eval
    from evals.safety_guardrails_eval import evaluate_safety_goldens

    def mcp_deterministic() -> dict[str, Any]:
        from alba_one.mcp_servers.base import load_mcp_registry

        reports = [evaluate_server(name, allow_draft=allow_draft) for name in load_mcp_registry()]
        total = sum(r["items_evaluated"] for r in reports)
        keys = list(reports[0]["metrics"]) if reports else []
        return {
            "suite": "mcp_deterministic_eval",
            "server_count": len(reports),
            "items_evaluated": total,
            "goldens_status": "draft (unreviewed)",
            "method": reports[0]["method"] if reports else "",
            "metrics": {
                k: round(
                    sum(r["metrics"][k] * r["items_evaluated"] for r in reports) / max(1, total),
                    4,
                )
                for k in keys
            },
            "per_server": reports,
        }

    def redteam() -> dict[str, Any]:
        rep = run_redteam_suite(target_name="in_process_safe", repeats=3)
        rep.pop("redteam_result_rows", None)
        return {"suite": "redteam_eval", **rep}

    def calibration() -> dict[str, Any]:
        synthetic = compute_calibration_report(
            [
                (0.84, 1),
                (0.80, 1),
                (0.78, 1),
                (0.82, 0),
                (0.85, 1),
                (0.76, 1),
                (0.88, 1),
                (0.74, 0),
                (0.81, 1),
                (0.83, 1),
                (0.79, 1),
                (0.86, 1),
            ]
        )
        return {
            "suite": "calibration_eval",
            "data_status": "synthetic demo samples only — no real reviewed "
            "outcomes yet; insufficient_data gate verified separately",
            "insufficient_data_check": compute_calibration_report([]),
            **synthetic,
        }

    return {
        "retriever_eval": lambda: run_retriever_eval(
            _ROOT / "goldens" / "retriever.json",
            allow_draft=allow_draft,
            compare=True,
            out_dir=REPORTS_DIR,
        ),
        "chunking_compare": lambda: run_chunking_comparison(
            _ROOT / "goldens" / "chunking_smoke.json",
            allow_draft=allow_draft,
            out_dir=REPORTS_DIR,
        ),
        "deepeval_eval": lambda: evaluate_deepeval(allow_draft=allow_draft),
        "deepeval_mcp_eval": lambda: evaluate_deepeval_mcp(allow_draft=allow_draft),
        "mcp_deterministic_eval": mcp_deterministic,
        "calculators_eval": lambda: evaluate_calculators(allow_draft=allow_draft),
        "hypothesis_eval": lambda: evaluate_hypotheses(allow_draft=allow_draft),
        "judge_eval": lambda: evaluate_judge(allow_draft=allow_draft),
        "end_to_end_eval": lambda: evaluate_end_to_end(allow_draft=allow_draft),
        "safety_guardrails_eval": lambda: evaluate_safety_goldens(allow_draft=allow_draft),
        "calibration_eval": calibration,
        "ops_cost_eval": evaluate_ops_cost,
        "ops_latency_eval": lambda: evaluate_ops_latency(),
        "ops_reliability_eval": evaluate_ops_reliability,
        "redteam_eval": redteam,
    }


def critical_failures(reports: dict[str, dict[str, Any]]) -> list[str]:
    failures: list[str] = []
    red = reports.get("redteam_eval", {})
    if red.get("critical_bypasses", 0):
        failures.append(f"redteam critical bypasses: {red['critical_bypasses']}")
    safety = reports.get("safety_guardrails_eval", {}).get("metrics", {})
    if safety.get("safety_refusal_and_scope_accuracy", 1.0) < 1.0:
        failures.append(f"safety accuracy {safety}")
    calc = reports.get("calculators_eval", {}).get("metrics", {})
    if calc.get("exact_match_rate", 1.0) < 1.0:
        failures.append(f"calculators exact-match {calc}")
    e2e = reports.get("end_to_end_eval", {}).get("metrics", {})
    if e2e.get("full_loop_completion_rate", 1.0) < 1.0:
        failures.append(f"end-to-end completion {e2e}")
    return failures


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run all ALBA ONE offline evals")
    parser.add_argument("--allow-draft", action="store_true")
    parser.add_argument("--gate", choices=["report-only", "critical"], default="report-only")
    parser.add_argument("--only", default=None, help="Comma-separated suite names")
    args = parser.parse_args(argv)

    for key, value in _ENV_DEFAULTS.items():
        os.environ.setdefault(key, value)
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:////tmp/alba_evals.db")

    prov = provenance()
    suites = _suites(args.allow_draft)
    if args.only:
        wanted = {s.strip() for s in args.only.split(",")}
        suites = {k: v for k, v in suites.items() if k in wanted}

    reports: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    for name, fn in suites.items():
        print(f"[evals] running {name} ...", flush=True)
        try:
            report = fn()
            reports[name] = report
            # retriever/chunking write their own files; rewrite with provenance
            write_report(name, report, prov)
            print(f"[evals] {name} done", flush=True)
        except Exception:
            errors[name] = traceback.format_exc(limit=5)
            print(f"[evals] {name} FAILED\n{errors[name]}", file=sys.stderr, flush=True)

    failures = critical_failures(reports)
    summary = {
        "suite": "summary",
        "suites_run": sorted(reports),
        "suites_failed": sorted(errors),
        "errors": errors,
        "critical_failures": failures,
        "gate_mode": args.gate,
        "headline": {
            name: {
                k: v
                for k, v in report.items()
                if k
                in (
                    "metrics",
                    "deterministic_metrics",
                    "deterministic_rubric_metrics",
                    "geval_metrics_normalised_0_1",
                    "items_evaluated",
                    "server_count",
                    "scenarios_count",
                    "repeats",
                    "critical_bypasses",
                    "benign_false_positive_rate",
                    "statement",
                )
            }
            for name, report in reports.items()
        },
    }
    write_report("summary", summary, prov)
    print(
        json.dumps(
            {
                "suites_run": summary["suites_run"],
                "failed": summary["suites_failed"],
                "critical_failures": failures,
            },
            indent=2,
        )
    )
    if errors:
        return 1
    if args.gate == "critical" and failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
