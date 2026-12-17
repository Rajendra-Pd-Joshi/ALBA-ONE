"""Calculator golden evaluation (Step 10, `evals/calculators_eval.py`).

Runs every item in `goldens/calculators.json` (draft, unreviewed) against
the deterministic domain calculators and compares status/value/unit/
scenarios/sample_size exactly (float tolerance 1e-6).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
_BOOTSTRAP = _ROOT / "apps" / "api" / "tests" / "unit" / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from alba_one.kb.indexer import find_repo_root
from alba_one.mcp_servers.delivery_planning.calculators.sla_and_cost import (
    calculate_route_cost_scenarios_jpy,
    calculate_sla_breach_probability,
)
from alba_one.mcp_servers.experiment_tracking.calculators.release_tradeoffs import (
    calculate_model_release_tradeoffs,
)
from alba_one.mcp_servers.staffing.calculators.overtime import calculate_overtime_margin
from alba_one.mcp_servers.vessel_allocation.calculators.berth import (
    calculate_berth_ukc_margin,
)

CALCULATORS: dict[str, Callable[..., Any]] = {
    "delivery.sla_breach_empirical": calculate_sla_breach_probability,
    "delivery.route_cost_jpy": calculate_route_cost_scenarios_jpy,
    "staffing.article36_overtime_margin": calculate_overtime_margin,
    "vessel.berth_ukc_margin_m": calculate_berth_ukc_margin,
    "experiment.model_release_delta": calculate_model_release_tradeoffs,
}


def _close(actual: Any, expected: Any) -> bool:
    if isinstance(expected, float) or isinstance(actual, float):
        if actual is None or expected is None:
            return actual is expected
        return abs(float(actual) - float(expected)) <= 1e-6
    return bool(actual == expected)


def evaluate_calculators(*, allow_draft: bool = False) -> dict[str, Any]:
    raw = json.loads(
        (find_repo_root() / "goldens" / "calculators.json").read_text(encoding="utf-8")
    )
    items: list[dict[str, Any]] = raw.get("items", [])
    draft = sum(1 for i in items if i.get("status") == "draft")
    if draft and not allow_draft:
        raise RuntimeError(f"Refusing calculators eval on {draft} draft goldens.")
    rows: list[dict[str, Any]] = []
    passed = 0
    for item in items:
        fn = CALCULATORS[str(item["calculator"])]
        result = fn(**dict(item["inputs"]))
        expected = dict(item["expected"])
        checks: dict[str, bool] = {}
        for key in ("status", "value", "unit", "sample_size", "pct_change"):
            if key in expected:
                actual = getattr(result, key, None)
                if actual is None and isinstance(getattr(result, "inputs", None), dict):
                    actual = result.inputs.get(key)
                checks[key] = _close(actual, expected[key])
        if "scenarios" in expected:
            scenarios = getattr(result, "scenarios", None) or []
            scenario_map = {
                str(getattr(row, "scenario", "")): getattr(row, "value", None) for row in scenarios
            }
            checks["scenarios"] = all(
                _close(scenario_map.get(k), v) for k, v in expected["scenarios"].items()
            )
        if "warning_substring" in expected:
            warnings = " ".join(getattr(result, "warnings", []) or [])
            checks["warning_substring"] = str(expected["warning_substring"]) in warnings
        ok = all(checks.values())
        passed += int(ok)
        rows.append(
            {
                "id": item["id"],
                "calculator": item["calculator"],
                "passed": ok,
                "checks": checks,
                "actual_status": getattr(result, "status", None),
                "actual_value": getattr(result, "value", None),
            }
        )
    return {
        "suite": "calculators_eval",
        "goldens_status": "draft (unreviewed)",
        "items_evaluated": len(items),
        "metrics": {
            "exact_match_rate": round(passed / max(1, len(items)), 4),
            "passed": passed,
        },
        "items": rows,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ALBA ONE calculators golden eval")
    parser.add_argument("--allow-draft", action="store_true")
    args = parser.parse_args(argv)
    print(json.dumps(evaluate_calculators(allow_draft=args.allow_draft), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
