"""End-to-End Decision OS Orchestrator (`agents/workflow.py`).

Connects the complete ALBA ONE core loop:
  Ask -> Clarify -> Retrieve -> Hypothesise (Phase 6) -> Judge (Phase 7)
  -> Human Approval (`awaiting_approval` -> `approval_recorded_resume_pending` -> `approved*`)
  -> Outcome Review (`outcome_reviewed`) -> Steward Write-Back (`decision_asset`).
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from alba_one.agents.decision_state import DecisionStateType, transition_decision_state
from alba_one.agents.hitl.service import HITLApprovalService
from alba_one.agents.hypothesis.graph import (
    HypothesisRunResult,
    run_hypothesis_pipeline,
    run_hypothesis_pipeline_async,
)
from alba_one.agents.hypothesis.ledger import EvidenceLedger
from alba_one.agents.judge.judge import run_decision_judge
from alba_one.agents.outcomes.service import OutcomeAndWriteBackService


class DecisionOSWorkflowService:
    """End-to-end stateful service coordinating Hypotheses, Judge, HITL Outbox, and Outcomes."""

    def __init__(
        self,
        *,
        hitl_service: HITLApprovalService | None = None,
        outcomes_service: OutcomeAndWriteBackService | None = None,
    ) -> None:
        self.hitl = hitl_service or HITLApprovalService()
        self.outcomes = outcomes_service or OutcomeAndWriteBackService()
        self.decisions: dict[str, dict[str, Any]] = self.hitl.decisions

    async def create_decision_async(
        self,
        *,
        question: str,
        tenant_id: str,
        requester_id: str,
        workflow: str = "delivery_planning",
        lang: str = "ja",
        proposed_verdict: str = "recommend_approve",
    ) -> dict[str, Any]:
        """Async decision creation for the FastAPI path (no nested ``asyncio.run``)."""
        hyp_run = await run_hypothesis_pipeline_async(question, tenant_id=tenant_id, lang=lang)
        return self._finalize_decision(
            hyp_run=hyp_run,
            question=question,
            tenant_id=tenant_id,
            requester_id=requester_id,
            workflow=workflow,
            lang=lang,
            proposed_verdict=proposed_verdict,
        )

    def create_decision(
        self,
        *,
        question: str,
        tenant_id: str,
        requester_id: str,
        workflow: str = "delivery_planning",
        lang: str = "ja",
        proposed_verdict: str = "recommend_approve",
    ) -> dict[str, Any]:
        """Synchronous decision creation for CLI/tests (no running event loop).

        HTTP handlers must use :meth:`create_decision_async`; calling this from
        a running event loop raises via ``asyncio.run`` in the hypothesis
        pipeline, which is exactly the Step 1 POST /decisions 500.
        """
        hyp_run = run_hypothesis_pipeline(question, tenant_id=tenant_id, lang=lang)
        return self._finalize_decision(
            hyp_run=hyp_run,
            question=question,
            tenant_id=tenant_id,
            requester_id=requester_id,
            workflow=workflow,
            lang=lang,
            proposed_verdict=proposed_verdict,
        )

    def _finalize_decision(
        self,
        *,
        hyp_run: HypothesisRunResult,
        question: str,
        tenant_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        proposed_verdict: str,
    ) -> dict[str, Any]:
        """Judge + register a gathered hypothesis run, pausing at ``awaiting_approval``."""
        decision_id = f"dec_{uuid.uuid4().hex[:10]}"
        state: DecisionStateType = "draft"
        state, _ = transition_decision_state(state, "gathering")
        state, _ = transition_decision_state(state, "hypotheses_ready")

        ledger = EvidenceLedger(tenant_id=tenant_id)
        stored_calcs: dict[str, dict[str, Any]] = {}
        for item_dict in hyp_run.ledger_items:
            ledger.register_item(
                tenant_id=item_dict["tenant_id"],
                source_type=item_dict["source_type"],
                source_id=item_dict["source_id"],
                tool_call_id=item_dict.get("tool_call_id"),
                url=item_dict.get("url"),
                retrieved_at=item_dict.get("retrieved_at"),
                external=bool(item_dict.get("external", False)),
                raw_text=item_dict["raw_text"],
                structured_data=item_dict.get("structured_data", {}),
            )
            if item_dict["source_type"] == "calculator_result":
                data = item_dict.get("structured_data", {})
                fid = str(data.get("formula_id") or item_dict["source_id"])
                option_id = data.get("option_id") or (data.get("inputs") or {}).get("option_id")
                if option_id:
                    stored_calcs[f"{fid}:{option_id}"] = data
                    stored_calcs[f"{item_dict['source_id']}:{option_id}"] = data
                    if option_id != "H1" and fid in stored_calcs:
                        continue
                stored_calcs[fid] = data
                stored_calcs[item_dict["source_id"]] = data

        judge_rec = run_decision_judge(
            decision_id=decision_id,
            tenant_id=tenant_id,
            workflow=workflow,
            hypotheses=hyp_run.hypotheses,
            ledger=ledger,
            lang=lang,
            proposed_verdict=proposed_verdict,  # type: ignore[arg-type]
        )
        state, _ = transition_decision_state(state, "recommended")
        state, _ = transition_decision_state(state, "awaiting_approval")

        now_utc = datetime.now(UTC)
        record: dict[str, Any] = {
            "decision_id": decision_id,
            "tenant_id": tenant_id,
            "requester_id": requester_id,
            "question": question,
            "workflow": workflow,
            "lang": lang,
            "state": state,
            "version": 1,
            "evidence_loops_used": 0,
            "hypotheses": [h.to_dict() for h in hyp_run.hypotheses],
            "recommendation": judge_rec.to_dict(),
            "stored_calculators": stored_calcs,
            "tracked_conditions": [],
            "approval_due_at": (now_utc + timedelta(hours=24)).isoformat(),
            "outcome_review_due_at": (now_utc + timedelta(days=14)).isoformat(),
            "created_at": now_utc.isoformat(),
        }
        self.hitl.register_decision_for_approval(record)
        return record


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint: `uv run python -m alba_one.agents.workflow "<question>" --lang en|ja`."""
    parser = argparse.ArgumentParser(
        description="ALBA ONE Phase 7 End-to-End Decision Judge & HITL CLI"
    )
    parser.add_argument("question", help="Decision question in Japanese or English")
    parser.add_argument("--workflow", default="model_release")
    parser.add_argument("--lang", default="en", choices=["ja", "en"])
    parser.add_argument("--tenant", default="tenant_alba_demo")
    args = parser.parse_args(argv)

    svc = DecisionOSWorkflowService()
    rec = svc.create_decision(
        question=args.question,
        tenant_id=args.tenant,
        requester_id="usr_requester_01",
        workflow=args.workflow,
        lang=args.lang,
    )
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
