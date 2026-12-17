"""Clean-approve demo workflow: cold_chain_route_selection.

Route choice for an already-rostered crew (no extra overtime / shift
change) is judged only on verified deterministic criteria (SLA breach
probability + route cost over synthetic seed inputs), so a clean
`recommend_approve` is reachable legitimately. The Article 36 guardrail
demo is untouched: `delivery_planning` still carries the unverified
overtime hard gate and still caps at `needs_more_info`.
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

_BOOTSTRAP = Path(__file__).resolve().parent / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})

from alba_one.agents.hypothesis.ledger import EvidenceLedger
from alba_one.agents.hypothesis.planner import build_round1_plan, build_round2_plan
from alba_one.agents.hypothesis.synthesizer import (
    build_default_hypothesis_drafts,
    validate_and_repair_hypotheses,
)
from alba_one.agents.judge.comparison import build_comparison_table, load_decision_criteria
from alba_one.agents.judge.judge import run_decision_judge
from alba_one.mcp_servers.calculator_handlers import CALCULATOR_TOOL_HANDLERS

TENANT = "tenant_alba_demo"
QUESTION = (
    "Using the synthetic demo data, for tomorrow's TYO-OI-B3 cold-chain shipment "
    "to Nagoya, with the crew already rostered and no extra overtime or shift "
    "change planned, should we use priority berth TYO-B3 with refrigerated "
    "dispatch, reroute via the Nagoya bypass, or keep the status quo? Judge "
    "only on SLA breach probability and route cost."
)
WORKFLOW = "cold_chain_route_selection"


def _ledger(workflow: str) -> EvidenceLedger:
    ledger = EvidenceLedger(tenant_id=TENANT)
    ledger.add_kb_chunk(
        chunk_id="chk_seed",
        text="Cold-chain SLA delivery berth route evidence (synthetic demo data).",
        tenant_id=TENANT,
    )
    for call in build_round1_plan(QUESTION, tenant_id=TENANT, lang="en", workflow=workflow):
        handler = CALCULATOR_TOOL_HANDLERS.get((call.mcp_server, call.tool_name))
        if handler is None:
            continue
        ledger.add_mcp_envelope(
            {
                "mcp_server": call.mcp_server,
                "tool_name": call.tool_name,
                "data": handler(dict(call.arguments)),
                "tool_call_id": f"tc_{call.tool_name}_{call.arguments.get('option_id', '')}",
            },
            arguments=dict(call.arguments),
        )
    return ledger


def _judge(workflow: str):
    ledger = _ledger(workflow)
    drafts = build_default_hypothesis_drafts(QUESTION, ledger, lang="en")
    status, hyps, _report = validate_and_repair_hypotheses(drafts, ledger, run_tenant_id=TENANT)
    assert status == "ok", status
    return run_decision_judge(
        decision_id="dec_route_selection_test",
        tenant_id=TENANT,
        workflow=workflow,
        hypotheses=hyps,
        ledger=ledger,
        lang="en",
        proposed_verdict="recommend_approve",
        leading_option_id="H1",
    )


class TestRouteSelectionCleanApprove(unittest.TestCase):
    def test_criteria_have_no_article36_and_delivery_keeps_it(self) -> None:
        _by, criteria = load_decision_criteria(WORKFLOW)
        ids = [c.id for c in criteria]
        self.assertEqual(ids, ["sla_breach_probability", "route_cost_jpy", "reversibility"])
        self.assertNotIn("article36_overtime_margin", ids)
        _by2, delivery = load_decision_criteria("delivery_planning")
        self.assertIn("article36_overtime_margin", [c.id for c in delivery])

    def test_planner_skips_staffing_and_regulatory_only_for_route_selection(self) -> None:
        r1 = build_round1_plan(QUESTION, tenant_id=TENANT, lang="en", workflow=WORKFLOW)
        tools = {(c.mcp_server, c.tool_name) for c in r1}
        self.assertNotIn(("staffing", "calculate_overtime_margin"), tools)
        self.assertNotIn(("vessel_allocation", "calculate_berth_ukc_margin"), tools)
        r2 = build_round2_plan(
            QUESTION,
            EvidenceLedger(tenant_id=TENANT),
            tenant_id=TENANT,
            lang="en",
            workflow=WORKFLOW,
        )
        self.assertTrue(any(c.is_counter_evidence_query for c in r2))
        self.assertNotIn("regulatory_jp", {c.mcp_server for c in r2})
        # Default workflow unchanged: overtime + berth still gathered.
        r1_default = build_round1_plan(QUESTION, tenant_id=TENANT, lang="en")
        tools_default = {(c.mcp_server, c.tool_name) for c in r1_default}
        self.assertIn(("staffing", "calculate_overtime_margin"), tools_default)
        self.assertIn(("vessel_allocation", "calculate_berth_ukc_margin"), tools_default)

    def test_distinct_option_numbers_and_h1_passes_hard_limit(self) -> None:
        ledger = _ledger(WORKFLOW)
        drafts = build_default_hypothesis_drafts(QUESTION, ledger, lang="en")
        _status, hyps, _report = validate_and_repair_hypotheses(
            drafts, ledger, run_tenant_id=TENANT
        )
        reviewed_by, criteria = load_decision_criteria(WORKFLOW)
        table = build_comparison_table(
            hyps, ledger, criteria, workflow=WORKFLOW, weights_reviewed_by=reviewed_by
        )
        sla = {r.hypothesis_id: r.cells["sla_breach_probability"].value for r in table.rows}
        cost = {r.hypothesis_id: r.cells["route_cost_jpy"].value for r in table.rows}
        self.assertEqual(sla, {"H1": 0.0, "H2": 0.5, "H_BASELINE": 0.2})
        self.assertEqual(cost, {"H1": 141000.0, "H2": 149400.0, "H_BASELINE": 116000.0})
        h1 = next(r for r in table.rows if r.hypothesis_id == "H1")
        self.assertTrue(h1.cells["sla_breach_probability"].hard_constraint_passed)
        self.assertTrue(h1.all_hard_constraints_passed)
        # No overtime text in the fake drafts when it was never gathered.
        self.assertNotIn("overtime", drafts[0].rationale.lower())
        self.assertNotIn("Article 36", " ".join(drafts[0].risks))

    def test_baseline_alias_reads_h_baseline_calculator_run(self) -> None:
        # Live LLMs may label the baseline BASELINE while its calculator
        # profile is tagged H_BASELINE; the row must not show "missing".
        ledger = _ledger(WORKFLOW)
        drafts = build_default_hypothesis_drafts(QUESTION, ledger, lang="en")
        _status, hyps, _report = validate_and_repair_hypotheses(
            drafts, ledger, run_tenant_id=TENANT
        )
        hyps = [replace(h, hypothesis_id="BASELINE") if h.is_baseline else h for h in hyps]
        reviewed_by, criteria = load_decision_criteria(WORKFLOW)
        table = build_comparison_table(
            hyps, ledger, criteria, workflow=WORKFLOW, weights_reviewed_by=reviewed_by
        )
        baseline = next(r for r in table.rows if r.hypothesis_id == "BASELINE")
        self.assertEqual(baseline.cells["sla_breach_probability"].value, 0.2)
        self.assertEqual(baseline.cells["route_cost_jpy"].value, 116000.0)

    def test_clean_recommend_approve_no_gates(self) -> None:
        out = _judge(WORKFLOW)
        self.assertEqual(out.verdict, "recommend_approve")
        self.assertEqual(out.gates_applied, [])
        self.assertIsNone(out.verdict_overridden_by_rule)
        self.assertEqual(out.leading_option_id, "H1")

    def test_article36_delivery_case_still_withholds(self) -> None:
        out = _judge("delivery_planning")
        self.assertEqual(out.verdict, "needs_more_info")
        self.assertTrue(
            any("article36_overtime_margin" in g for g in out.gates_applied),
            out.gates_applied,
        )


if __name__ == "__main__":
    unittest.main()
