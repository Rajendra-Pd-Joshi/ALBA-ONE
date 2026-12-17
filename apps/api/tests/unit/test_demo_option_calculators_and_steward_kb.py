"""Regression tests: per-option decision calculators + steward KB visibility.

(b) The 3 compared delivery options previously showed identical numbers
(0.2 / ¥141,000) because round 1 ran ONE SLA + ONE cost calculator and
the comparison table copied that single result onto every row. Each
option now gets its own calculator run from its own attributes
(route/history/buffer/surcharges), tagged `option_id`, and each row
reads only its own run.

(c) `knowledge_steward` saw 0 KB search hits / empty document list while
status counted the tenant's documents, because seed/ontology ACL tags
never included `role:knowledge_steward`. Stewards/admins now see every
document in their tenant (tenant isolation still enforced).
"""

from __future__ import annotations

import unittest
from pathlib import Path

_BOOTSTRAP = Path(__file__).resolve().parent / "_bootstrap.py"
if _BOOTSTRAP.is_file():
    exec(_BOOTSTRAP.read_text(encoding="utf-8"), {"__file__": str(_BOOTSTRAP)})

from alba_one.agents.hypothesis.ledger import EvidenceLedger
from alba_one.agents.hypothesis.planner import (
    DELIVERY_OPTION_PROFILES,
    build_round1_plan,
)
from alba_one.agents.hypothesis.synthesizer import (
    build_default_hypothesis_drafts,
    validate_and_repair_hypotheses,
)
from alba_one.agents.judge.comparison import (
    build_comparison_table,
    load_decision_criteria,
)
from alba_one.core.tenancy_logic import kb_acl_visible
from alba_one.mcp_servers.calculator_handlers import CALCULATOR_TOOL_HANDLERS

TENANT = "tenant_alba_demo"
QUESTION = "Should we prioritize the cold-chain delivery route tomorrow?"


def _ledger_with_per_option_calcs() -> EvidenceLedger:
    """Run the planner's per-option calculator calls through the real handlers."""
    ledger = EvidenceLedger(tenant_id=TENANT)
    ledger.add_kb_chunk(
        chunk_id="chk_seed",
        text="Cold-chain SLA delivery berth route evidence.",
        tenant_id=TENANT,
    )
    for call in build_round1_plan(QUESTION, tenant_id=TENANT, lang="en"):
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


class TestPerOptionCalculators(unittest.TestCase):
    def test_round1_plan_has_distinct_inputs_per_option(self) -> None:
        plan = build_round1_plan(QUESTION, tenant_id=TENANT, lang="en")
        sla = [c for c in plan if c.tool_name == "calculate_sla_breach_probability"]
        cost = [c for c in plan if c.tool_name == "calculate_route_cost_jpy"]
        self.assertEqual([c.arguments["option_id"] for c in sla], ["H1", "H2", "H_BASELINE"])
        self.assertEqual([c.arguments["option_id"] for c in cost], ["H1", "H2", "H_BASELINE"])
        # Inputs differ because the options differ (route/history/buffer/surcharge);
        # the SLA limit is the shared customer commitment for all three.
        self.assertEqual({c.arguments["sla_limit_hours"] for c in sla}, {6.0})
        self.assertEqual(len({tuple(c.arguments["historical_transit_hours"]) for c in sla}), 2)
        self.assertEqual([c.arguments["planned_buffer_hours"] for c in sla], [0.5, 0.0, 0.0])
        self.assertEqual([c.arguments["distance_km"] for c in cost], [350.0, 380.0, 350.0])
        self.assertEqual(
            [c.arguments["reefer_surcharge_jpy"] for c in cost], [25000.0, 25000.0, 0.0]
        )
        self.assertEqual(len(DELIVERY_OPTION_PROFILES), 3)

    def test_comparison_rows_have_distinct_option_numbers(self) -> None:
        ledger = _ledger_with_per_option_calcs()
        drafts = build_default_hypothesis_drafts(QUESTION, ledger, lang="en")
        status, valid, report = validate_and_repair_hypotheses(drafts, ledger, run_tenant_id=TENANT)
        self.assertEqual(status, "ok", report.to_dict())
        self.assertEqual([h.hypothesis_id for h in valid], ["H1", "H2", "H_BASELINE"])

        reviewed_by, criteria = load_decision_criteria("delivery_planning")
        table = build_comparison_table(
            valid,
            ledger,
            criteria,
            workflow="delivery_planning",
            weights_reviewed_by=reviewed_by,
        )
        probs = {r.hypothesis_id: r.cells["sla_breach_probability"].value for r in table.rows}
        costs = {r.hypothesis_id: r.cells["route_cost_jpy"].value for r in table.rows}
        # H1 priority+reefer, H2 longer bypass route, baseline status quo.
        self.assertEqual(probs, {"H1": 0.0, "H2": 0.5, "H_BASELINE": 0.2})
        self.assertEqual(costs, {"H1": 141000.0, "H2": 149400.0, "H_BASELINE": 116000.0})
        self.assertEqual(len(set(probs.values())), 3)
        self.assertEqual(len(set(costs.values())), 3)
        # Each row cites a different evidence item per criterion.
        for criterion in ("sla_breach_probability", "route_cost_jpy"):
            cited = {r.cells[criterion].evidence_id for r in table.rows}
            self.assertEqual(len(cited), 3, criterion)
        # Draft statements quote their own option's numbers, not a shared pair.
        statements = {d.hypothesis_id: d.statement for d in drafts}
        self.assertIn("0.0", statements["H1"])
        self.assertIn("141000.0", statements["H1"])
        self.assertIn("0.5", statements["H2"])
        self.assertIn("149400.0", statements["H2"])
        self.assertIn("0.2", statements["H_BASELINE"])
        self.assertIn("116000.0", statements["H_BASELINE"])

    def test_row_never_borrows_another_options_run(self) -> None:
        ledger = EvidenceLedger(tenant_id=TENANT)
        handler = CALCULATOR_TOOL_HANDLERS[
            ("delivery_planning", "calculate_sla_breach_probability")
        ]
        args = {
            "tenant_id": TENANT,
            "option_id": "H1",
            "sla_limit_hours": 6.0,
            "historical_transit_hours": [5.1, 5.4, 5.8, 6.2, 5.5],
            "planned_buffer_hours": 0.5,
        }
        ledger.add_mcp_envelope(
            {
                "mcp_server": "delivery_planning",
                "tool_name": "calculate_sla_breach_probability",
                "data": handler(dict(args)),
            },
            arguments=dict(args),
        )
        drafts = build_default_hypothesis_drafts(QUESTION, ledger, lang="en")
        _, valid, _ = validate_and_repair_hypotheses(drafts, ledger, run_tenant_id=TENANT)
        reviewed_by, criteria = load_decision_criteria("delivery_planning")
        table = build_comparison_table(
            valid,
            ledger,
            criteria,
            workflow="delivery_planning",
            weights_reviewed_by=reviewed_by,
        )
        by_id = {r.hypothesis_id: r for r in table.rows}
        self.assertEqual(by_id["H1"].cells["sla_breach_probability"].status, "ok")
        for other in ("H2", "H_BASELINE"):
            cell = by_id[other].cells["sla_breach_probability"]
            self.assertEqual(cell.status, "missing", other)
            self.assertIsNone(cell.value, other)


class TestStewardKbVisibility(unittest.TestCase):
    def test_kb_acl_visible(self) -> None:
        seed_tags = ["role:viewer", "role:analyst", "role:approver", "role:admin"]
        # The demo bug: steward tag absent from seed ACLs.
        self.assertTrue(kb_acl_visible(seed_tags, "knowledge_steward"))
        self.assertTrue(kb_acl_visible(seed_tags, "admin"))
        self.assertTrue(kb_acl_visible(seed_tags, "analyst"))
        self.assertTrue(kb_acl_visible(seed_tags, "viewer"))
        # Restricted docs stay restricted for non-steward roles.
        self.assertFalse(kb_acl_visible(["role:analyst"], "viewer"))
        self.assertFalse(kb_acl_visible(["role:approver"], "analyst"))
        self.assertTrue(kb_acl_visible(["role:analyst"], "knowledge_steward"))
        # Untagged = tenant-visible; extra tags still honoured.
        self.assertTrue(kb_acl_visible([], "viewer"))
        self.assertTrue(kb_acl_visible(["team:ops"], "viewer", ["team:ops"]))


if __name__ == "__main__":
    unittest.main()
