"""Real LangGraph decision graph (Step 4).

Compiled ``StateGraph`` for the main ALBA ONE decision flow:

    ask -> clarify (interrupt, only when needed) -> rewrite/route -> retrieve
        -> hypothesise -> validate --(insufficient, loops left)--> retrieve
                          validate --(ok / partial / exhausted)--> judge
        -> HITL approval (interrupt)
             |-- request_more_evidence --> retrieve (approver questions)
             |-- reject ----------------> END
             |-- approve / approve_with_conditions (edit)
                                    --> outcome (interrupt)
                                    --> writeback (interrupt) -> END

Nodes call the existing deterministic planner / synthesizer / validator /
judge logic (LLM wiring is Step 5) — there is no parallel fake pipeline.
State is plain JSON-serializable data so checkpoints survive process
restart. Checkpointer selection by ``DATABASE_URL``:

- ``postgresql...`` -> ``AsyncPostgresSaver`` (production; unverified live
  in the dev VM, which has no Postgres)
- ``sqlite.../<file>`` -> ``AsyncSqliteSaver`` on a sibling
  ``<file>.checkpoints.sqlite`` (local/test; restart-proven in tests;
  separate file avoids SQLite write-lock contention with the app DB)
- ``:memory:`` / anything else -> ``MemorySaver`` (labelled, not durable)

``thread_id == decision_id``. Resume uses ``Command(resume=...)``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict, cast
from urllib.parse import unquote, urlparse

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from alba_one.agents.hypothesis.ledger import EvidenceLedger, GapRecord
from alba_one.agents.hypothesis.planner import (
    HypothesisGatheringBudgets,
    build_round1_plan,
    build_round2_plan,
    execute_gathering_round,
)
from alba_one.agents.hypothesis.synthesizer import (
    build_default_hypothesis_drafts,
    validate_and_repair_hypotheses,
)
from alba_one.agents.hypothesis.validator import (
    LLMCitationDraft,
    LLMHypothesisDraft,
    ResolvedEvidenceCitation,
    ValidatedHypothesis,
)
from alba_one.agents.judge.judge import run_decision_judge

MAX_EVIDENCE_LOOPS = 2

ToolExecutor = Callable[[str, str, dict[str, Any]], dict[str, Any]]
DraftGenerator = Callable[[str, EvidenceLedger, str, int], list[LLMHypothesisDraft]]


class DecisionGraphState(TypedDict, total=False):
    """Typed, checkpoint-serializable graph state (JSON values only)."""

    decision_id: str
    tenant_id: str
    requester_id: str
    question: str
    workflow: str
    lang: str
    proposed_verdict: str
    state: str
    phase: str
    version: int
    evidence_loops_used: int
    validation_retries: int
    validation_retry_pending: bool
    clarification_questions: list[str]
    clarification_answer: str
    rewritten_query: str
    route: str
    ledger_items: list[dict[str, Any]]
    gaps: list[dict[str, Any]]
    total_tool_calls: int
    draft_hypotheses: list[dict[str, Any]]
    hypotheses: list[dict[str, Any]]
    validation_status: str
    validation_report: dict[str, Any]
    recommendation: dict[str, Any]
    stored_calculators: dict[str, dict[str, Any]]
    approval: dict[str, Any]
    outcome_result: dict[str, Any]
    writeback_result: dict[str, Any]
    tracked_conditions: list[dict[str, Any]]
    events: list[dict[str, Any]]
    created_at: str
    approval_due_at: str
    outcome_review_due_at: str


def _event(state: DecisionGraphState, node: str, phase: str) -> dict[str, Any]:
    """SSE-compatible progress event (frontend ``sse.ts`` contract, schema 1.0)."""
    return {
        "schema_version": "1.0",
        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
        "decision_id": state.get("decision_id", ""),
        "event_type": "state_changed",
        "state": state.get("state", "draft"),
        "node": node,
        "phase": phase,
        "timestamp": datetime.now(UTC).isoformat(),
    }


def _with_event(
    graph_state: DecisionGraphState, node: str, phase: str, **updates: Any
) -> dict[str, Any]:
    merged: DecisionGraphState = {**graph_state, **updates}  # type: ignore[typeddict-item]
    events = [*graph_state.get("events", []), _event(merged, node, phase)]
    return {**updates, "events": events, "phase": phase}


_UNRESOLVED_REF = re.compile(
    r"\b(it|this|that|them|those)\b|これ|それ|あれ|この件|その件", re.IGNORECASE
)
_NAMED_ENTITY = re.compile(r"[A-Z]{2,}[-_][A-Z0-9-]+|\bv\d+\.\d+\b|[A-Z][a-z]+ [A-Z][a-z]+")


def clarification_questions(question: str, *, lang: str) -> list[str]:
    """Deterministic clarify gate: too little content or unresolved reference.

    A question needs clarification when it has fewer than 3 meaningful
    tokens (EN words / JA characters) or refers to ``it/this/that``
    (これ/それ/あれ) without naming an entity. Everything else proceeds —
    the deterministic planner/judge handle normal decision questions.
    """
    q = question.strip()
    tokens = [t for t in re.split(r"\s+", q) if t.strip("?？。.!,")]
    if " " in q:
        meaningful = len(tokens)
    elif re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", q):
        meaningful = len(q.strip("?？。.!,"))
    else:
        meaningful = len(tokens)  # single EN word carries no decision object
    needs = meaningful < 3 or (bool(_UNRESOLVED_REF.search(q)) and not _NAMED_ENTITY.search(q))
    if not needs:
        return []
    if lang == "ja":
        return [
            "対象となる業務・案件・設備を具体的に教えてください。",
            "判断の期限と、優先すべき条件（コスト・納期・安全など）は何ですか？",
        ]
    return [
        "Which business process, case, or asset is this decision about?",
        "What is the deadline, and which criteria matter most (cost, delivery, safety)?",
    ]


def _ledger_from_state(state: DecisionGraphState) -> EvidenceLedger:
    ledger = EvidenceLedger(tenant_id=state["tenant_id"])
    for item in state.get("ledger_items", []):
        ledger.register_item(
            tenant_id=str(item["tenant_id"]),
            source_type=item["source_type"],
            source_id=str(item["source_id"]),
            tool_call_id=item.get("tool_call_id"),
            url=item.get("url"),
            retrieved_at=item.get("retrieved_at"),
            external=bool(item.get("external", False)),
            raw_text=str(item["raw_text"]),
            structured_data=dict(item.get("structured_data", {})),
        )
    for gap in state.get("gaps", []):
        ledger.gaps.append(
            GapRecord(
                gap_id=str(gap["gap_id"]),
                round_num=int(gap["round_num"]),
                mcp_server=str(gap["mcp_server"]),
                tool_name=str(gap["tool_name"]),
                reason=str(gap["reason"]),
                is_counter_evidence_query=bool(gap.get("is_counter_evidence_query", False)),
            )
        )
    ledger.total_tool_calls = int(state.get("total_tool_calls", 0))
    return ledger


def _hypotheses_from_state(state: DecisionGraphState) -> list[ValidatedHypothesis]:
    out: list[ValidatedHypothesis] = []
    for h in state.get("hypotheses", []):
        out.append(
            ValidatedHypothesis(
                hypothesis_id=str(h["hypothesis_id"]),
                option_label=str(h["option_label"]),
                is_baseline=bool(h["is_baseline"]),
                statement=str(h["statement"]),
                stance=h["stance"],
                rationale=str(h["rationale"]),
                assumptions=list(h.get("assumptions", [])),
                risks=list(h.get("risks", [])),
                what_would_change_my_mind=str(h.get("what_would_change_my_mind", "")),
                citations=[ResolvedEvidenceCitation(**c) for c in h.get("citations", [])],
                acknowledged_gaps=list(h.get("acknowledged_gaps", [])),
                depends_on_external=bool(h.get("depends_on_external", False)),
                confidence_score=float(h.get("confidence_score", 0.80)),
            )
        )
    return out


def build_decision_graph(
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    tool_executor: ToolExecutor | None = None,
    draft_generator: DraftGenerator | None = None,
    max_evidence_loops: int = MAX_EVIDENCE_LOOPS,
    budgets: HypothesisGatheringBudgets | None = None,
) -> Any:
    """Compile the main decision StateGraph with real conditional routing."""
    active_budgets = budgets or HypothesisGatheringBudgets()

    def ask(state: DecisionGraphState) -> dict[str, Any]:
        questions = clarification_questions(state["question"], lang=state.get("lang", "ja"))
        now = datetime.now(UTC)
        return _with_event(
            state,
            "ask",
            "clarifying" if questions else "gathering",
            state="clarifying" if questions else "gathering",
            clarification_questions=questions,
            version=int(state.get("version", 1)),
            evidence_loops_used=int(state.get("evidence_loops_used", 0)),
            validation_retries=0,
            created_at=state.get("created_at") or now.isoformat(),
            approval_due_at=state.get("approval_due_at") or (now + timedelta(hours=24)).isoformat(),
            outcome_review_due_at=state.get("outcome_review_due_at")
            or (now + timedelta(days=14)).isoformat(),
        )

    def clarify(state: DecisionGraphState) -> dict[str, Any]:
        answer = interrupt(
            {
                "type": "clarification",
                "decision_id": state["decision_id"],
                "questions": state.get("clarification_questions", []),
            }
        )
        text = str(answer.get("answer", "")) if isinstance(answer, dict) else str(answer)
        return _with_event(
            state,
            "clarify",
            "gathering",
            state="gathering",
            clarification_answer=text,
            question=f"{state['question']}\nClarification: {text}".strip(),
        )

    def rewrite_route(state: DecisionGraphState) -> dict[str, Any]:
        workflow = state.get("workflow", "delivery_planning")
        extra = {
            "delivery_planning": "delivery route SLA cold-chain berth staffing constraints",
            "staffing": "staffing shift qualification overtime Article 36 constraints",
            "vessel_allocation": "vessel berth ETA draft priority cargo constraints",
            "model_release": "model release benchmark regression latency readiness",
        }.get(workflow, "decision criteria constraints evidence")
        rewritten = f"{state['question'].strip()} [{workflow}: {extra}]"
        return _with_event(state, "rewrite", "gathering", rewritten_query=rewritten, route=workflow)

    async def retrieve(state: DecisionGraphState) -> dict[str, Any]:
        ledger = _ledger_from_state(state)
        # Fresh gathering budget per retrieve visit; prior evidence is kept.
        ledger.round1_calls = 0
        ledger.round2_calls = 0
        ledger.total_tool_calls = 0
        ledger.budget_exhausted = False
        ledger.budget_exhausted_reason = None
        question = state.get("rewritten_query") or state["question"]
        approval = state.get("approval") or {}
        if approval.get("action") == "request_more_evidence" and approval.get("questions"):
            question = (
                question
                + " Approver questions: "
                + "; ".join(str(q) for q in approval["questions"])
            )
        tenant_id = state["tenant_id"]
        lang = state.get("lang", "ja")
        r1 = build_round1_plan(question, tenant_id=tenant_id, lang=lang)
        await execute_gathering_round(1, r1, ledger, active_budgets, tool_executor=tool_executor)
        r2 = build_round2_plan(question, ledger, tenant_id=tenant_id, lang=lang)
        if not ledger.budget_exhausted:
            await execute_gathering_round(
                2, r2, ledger, active_budgets, tool_executor=tool_executor
            )
        return _with_event(
            state,
            "retrieve",
            "gathering",
            state="gathering",
            ledger_items=[it.to_dict() for it in ledger.items()],
            gaps=[g.to_dict() for g in ledger.gaps],
            total_tool_calls=int(state.get("total_tool_calls", 0)) + ledger.total_tool_calls,
        )

    def hypothesise(state: DecisionGraphState) -> dict[str, Any]:
        ledger = _ledger_from_state(state)
        if draft_generator is not None:
            drafts = draft_generator(
                state["question"], ledger, state.get("lang", "ja"), active_budgets.max_options
            )
        else:
            drafts = build_default_hypothesis_drafts(
                state["question"],
                ledger,
                lang=state.get("lang", "ja"),
                max_options=active_budgets.max_options,
            )
        return _with_event(
            state,
            "hypothesise",
            "hypotheses_ready",
            state="hypotheses_ready",
            draft_hypotheses=[asdict(d) for d in drafts],
        )

    def validate(state: DecisionGraphState) -> dict[str, Any]:
        ledger = _ledger_from_state(state)
        drafts = [
            LLMHypothesisDraft(
                hypothesis_id=str(d["hypothesis_id"]),
                option_label=str(d["option_label"]),
                is_baseline=bool(d["is_baseline"]),
                statement=str(d["statement"]),
                stance=d["stance"],
                rationale=str(d["rationale"]),
                assumptions=list(d.get("assumptions", [])),
                risks=list(d.get("risks", [])),
                what_would_change_my_mind=str(d.get("what_would_change_my_mind", "")),
                citations=[
                    LLMCitationDraft(
                        evidence_id=str(c["evidence_id"]),
                        quote=c.get("quote"),
                        locator=c.get("locator"),
                    )
                    for c in d.get("citations", [])
                ],
                acknowledged_gaps=list(d.get("acknowledged_gaps", [])),
                depends_on_external=bool(d.get("depends_on_external", False)),
            )
            for d in state.get("draft_hypotheses", [])
        ]
        status, valid, report = validate_and_repair_hypotheses(
            drafts, ledger, run_tenant_id=state["tenant_id"]
        )
        retries = int(state.get("validation_retries", 0))
        retry_pending = status == "insufficient_evidence" and retries < max_evidence_loops
        if retry_pending:
            retries += 1
        return _with_event(
            state,
            "validate",
            "hypotheses_ready",
            validation_status=status,
            validation_report=report.to_dict(),
            hypotheses=[h.to_dict() for h in valid],
            validation_retries=retries,
            validation_retry_pending=retry_pending,
        )

    def judge(state: DecisionGraphState) -> dict[str, Any]:
        ledger = _ledger_from_state(state)
        stored_calcs: dict[str, dict[str, Any]] = {}
        for item in state.get("ledger_items", []):
            if item.get("source_type") == "calculator_result":
                data = dict(item.get("structured_data", {}))
                stored_calcs[str(data.get("formula_id") or item["source_id"])] = data
                stored_calcs[str(item["source_id"])] = data
        insufficient = state.get("validation_status") == "insufficient_evidence"
        proposed = (
            "needs_more_info"
            if insufficient
            else state.get("proposed_verdict", "recommend_approve")
        )
        rec = run_decision_judge(
            decision_id=state["decision_id"],
            tenant_id=state["tenant_id"],
            workflow=state.get("workflow", "delivery_planning"),
            hypotheses=_hypotheses_from_state(state),
            ledger=ledger,
            lang=state.get("lang", "ja"),
            proposed_verdict=cast("Any", proposed),
            version=int(state.get("version", 1)),
        )
        return _with_event(
            state,
            "judge",
            "awaiting_approval",
            state="awaiting_approval",
            recommendation=rec.to_dict(),
            stored_calculators=stored_calcs,
        )

    def hitl(state: DecisionGraphState) -> dict[str, Any]:
        approval = interrupt(
            {
                "type": "hitl_approval",
                "decision_id": state["decision_id"],
                "recommendation": state.get("recommendation", {}),
            }
        )
        approval = dict(approval) if isinstance(approval, dict) else {"action": str(approval)}
        action = str(approval.get("action", ""))
        if action == "edit":  # approver edits conditions == approve_with_conditions
            action = "approve_with_conditions"
            approval["action"] = action
        state_map = {
            "approve": "approved",
            "approve_with_conditions": "approved_with_conditions",
            "reject": "rejected",
            "request_more_evidence": "needs_evidence",
        }
        updates: dict[str, Any] = {
            "approval": approval,
            "state": state_map.get(action, state.get("state", "awaiting_approval")),
        }
        if approval.get("version") is not None:
            updates["version"] = int(approval["version"])
        if action == "request_more_evidence":
            updates["evidence_loops_used"] = int(state.get("evidence_loops_used", 0)) + 1
            updates["validation_retries"] = 0
        if approval.get("tracked_conditions"):
            updates["tracked_conditions"] = list(approval["tracked_conditions"])
        return _with_event(state, "hitl", str(updates["state"]), **updates)

    def outcome(state: DecisionGraphState) -> dict[str, Any]:
        result = interrupt({"type": "outcome_review", "decision_id": state["decision_id"]})
        result = dict(result) if isinstance(result, dict) else {"outcome": str(result)}
        return _with_event(
            state, "outcome", "outcome_reviewed", state="outcome_reviewed", outcome_result=result
        )

    def writeback(state: DecisionGraphState) -> dict[str, Any]:
        result = interrupt({"type": "steward_writeback", "decision_id": state["decision_id"]})
        result = dict(result) if isinstance(result, dict) else {"status": str(result)}
        return _with_event(
            state,
            "writeback",
            "decision_asset",
            state="outcome_reviewed",
            writeback_result=result,
        )

    def route_after_ask(state: DecisionGraphState) -> str:
        return "clarify" if state.get("clarification_questions") else "rewrite"

    def route_after_validate(state: DecisionGraphState) -> str:
        # validate sets retry_pending only while evidence loops remain;
        # exhausted insufficient-evidence runs fall through to the judge,
        # which caps the verdict at needs_more_info for the human.
        return "retrieve" if state.get("validation_retry_pending") else "judge"

    def route_after_hitl(state: DecisionGraphState) -> str:
        action = str((state.get("approval") or {}).get("action", ""))
        if action == "request_more_evidence":
            return "retrieve"
        if action == "reject":
            return END
        return "outcome"

    graph = StateGraph(DecisionGraphState)
    graph.add_node("ask", ask)
    graph.add_node("clarify", clarify)
    graph.add_node("rewrite", rewrite_route)
    graph.add_node("retrieve", retrieve)
    graph.add_node("hypothesise", hypothesise)
    graph.add_node("validate", validate)
    graph.add_node("judge", judge)
    graph.add_node("hitl", hitl)
    graph.add_node("outcome", outcome)
    graph.add_node("writeback", writeback)
    graph.add_edge(START, "ask")
    graph.add_conditional_edges("ask", route_after_ask, ["clarify", "rewrite"])
    graph.add_edge("clarify", "rewrite")
    graph.add_edge("rewrite", "retrieve")
    graph.add_edge("retrieve", "hypothesise")
    graph.add_edge("hypothesise", "validate")
    graph.add_conditional_edges("validate", route_after_validate, ["retrieve", "judge"])
    graph.add_edge("judge", "hitl")
    graph.add_conditional_edges("hitl", route_after_hitl, ["retrieve", "outcome", END])
    graph.add_edge("outcome", "writeback")
    graph.add_edge("writeback", END)
    return graph.compile(checkpointer=checkpointer)


def record_from_graph_state(state: dict[str, Any]) -> dict[str, Any]:
    """Project graph state to the Step 3 decision record shape."""
    return {
        "decision_id": state["decision_id"],
        "tenant_id": state["tenant_id"],
        "requester_id": state["requester_id"],
        "question": state["question"],
        "workflow": state.get("workflow", "delivery_planning"),
        "lang": state.get("lang", "ja"),
        "state": state.get("state", "draft"),
        "phase": state.get("phase", ""),
        "version": int(state.get("version", 1)),
        "evidence_loops_used": int(state.get("evidence_loops_used", 0)),
        "hypotheses": state.get("hypotheses", []),
        "recommendation": state.get("recommendation", {}),
        "stored_calculators": state.get("stored_calculators", {}),
        "tracked_conditions": state.get("tracked_conditions", []),
        "clarification_questions": state.get("clarification_questions", []),
        "clarification_answer": state.get("clarification_answer", ""),
        "validation_status": state.get("validation_status", ""),
        "graph_events": state.get("events", []),
        "graph_thread_id": state["decision_id"],
        "approval_due_at": state.get("approval_due_at"),
        "outcome_review_due_at": state.get("outcome_review_due_at"),
        "created_at": state.get("created_at"),
    }


def interrupt_payload(result: dict[str, Any]) -> dict[str, Any] | None:
    interrupts = result.get("__interrupt__") or []
    if not interrupts:
        return None
    value = interrupts[0].value
    return dict(value) if isinstance(value, dict) else {"value": value}


def _sqlite_path(database_url: str) -> str | None:
    parsed = urlparse(database_url)
    if parsed.scheme not in ("sqlite", "sqlite+aiosqlite"):
        return None
    path = unquote(parsed.path)
    if not path or path == "/:memory:" or ":memory:" in database_url:
        return None
    # sqlite:////abs/path -> path=/abs/path ; sqlite:///rel -> /rel (relative)
    base = (
        path
        if database_url.startswith(("sqlite:////", "sqlite+aiosqlite:////"))
        else path.lstrip("/")
    )
    return f"{base}.checkpoints.sqlite"


@asynccontextmanager
async def open_checkpointer(
    database_url: str,
) -> AsyncIterator[BaseCheckpointSaver[Any]]:
    """Yield the durable checkpointer for the configured database."""
    if database_url.startswith(("postgresql", "postgres://")):
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        conn = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        if conn.startswith("postgres://"):
            conn = "postgresql://" + conn[len("postgres://") :]
        async with AsyncPostgresSaver.from_conn_string(conn) as saver:
            await saver.setup()
            yield saver
        return
    sqlite_file = _sqlite_path(database_url)
    if sqlite_file:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        async with AsyncSqliteSaver.from_conn_string(sqlite_file) as saver:
            await saver.setup()
            yield saver
        return
    yield MemorySaver()


def _config(decision_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": decision_id}, "recursion_limit": 50}


async def _attach_interrupt(graph: Any, decision_id: str, result: dict[str, Any]) -> dict[str, Any]:
    """langgraph 0.2 ainvoke omits __interrupt__; read it from the snapshot."""
    if result.get("__interrupt__"):
        return result
    snapshot = await graph.aget_state(_config(decision_id))
    interrupts = [i for task in snapshot.tasks for i in task.interrupts]
    if interrupts:
        result = {**result, "__interrupt__": interrupts}
    return result


async def run_decision_graph(initial: DecisionGraphState, *, database_url: str) -> dict[str, Any]:
    """Start a decision thread; returns state at first interrupt (or END)."""
    async with open_checkpointer(database_url) as saver:
        graph = build_decision_graph(checkpointer=saver)
        result = await graph.ainvoke(initial, config=_config(initial["decision_id"]))
        result = await _attach_interrupt(graph, initial["decision_id"], dict(result))
    return result


async def resume_decision_graph(
    decision_id: str, resume_payload: dict[str, Any], *, database_url: str
) -> dict[str, Any]:
    """Resume a paused thread with ``Command(resume=...)`` (restart-safe)."""
    async with open_checkpointer(database_url) as saver:
        graph = build_decision_graph(checkpointer=saver)
        result = await graph.ainvoke(Command(resume=resume_payload), config=_config(decision_id))
        result = await _attach_interrupt(graph, decision_id, dict(result))
    return result


async def graph_thread_exists(decision_id: str, *, database_url: str) -> bool:
    async with open_checkpointer(database_url) as saver:
        graph = build_decision_graph(checkpointer=saver)
        snapshot = await graph.aget_state(_config(decision_id))
    return bool(snapshot.values)
