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

Step 5: hypothesise/judge call the decision LLM service (fake deterministic
provider labelled in metadata, or live gateway structured output) and all
7 guardrail layers are enforced in the graph path (prompt/input in ask,
retriever+tool in retrieve, output+hitl+ops in judge, ops budget after
every LLM call). Guardrail events and LLM call metadata accumulate in
state and persist via the API.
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
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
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
from alba_one.agents.hypothesis.synthesizer import validate_and_repair_hypotheses
from alba_one.agents.hypothesis.validator import (
    LLMCitationDraft,
    LLMHypothesisDraft,
    ResolvedEvidenceCitation,
    ValidatedHypothesis,
)
from alba_one.agents.judge.comparison import build_comparison_table, load_decision_criteria
from alba_one.agents.judge.judge import run_decision_judge
from alba_one.agents.llm_service import (
    DecisionLLMService,
    FakeDecisionLLMService,
    build_decision_llm_service,
)
from alba_one.guardrails.pipeline import GuardrailPipeline, build_guardrail_pipeline
from alba_one.guardrails.types import GuardrailContext, GuardrailResult

MAX_EVIDENCE_LOOPS = 2

ToolExecutor = Callable[..., Any]
# Step 6: real DB retrieval search (tenant, role, query, lang, top_k) -> result dict
RetrievalSearch = Callable[..., Awaitable[dict[str, Any]]]
DraftGenerator = Callable[[str, EvidenceLedger, str, int], list[LLMHypothesisDraft]]
# Step 8: (tenant_id, user_id, query) -> memory dicts with provenance
MemorySearch = Callable[..., list[dict[str, Any]]]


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
    requester_role: str
    llm_mode: str
    llm_calls: list[dict[str, Any]]
    guardrail_events: list[dict[str, Any]]
    guardrail_blocked: dict[str, Any]
    ops_tokens_used: int
    ops_cost_usd: float
    tenant_daily_cost_usd: float
    ops_blocked: bool
    retrieval_provenance: dict[str, Any]
    created_at: str
    trace_id: str
    spans: list[dict[str, Any]]
    memory_context: list[dict[str, Any]]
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


_NODE_PHASE_STEP = {
    "ask": "input_guardrail",
    "clarify": "clarify",
    "rewrite": "rewrite",
    "retrieve": "retrieve",
    "hypothesise": "hypothesis",
    "validate": "confidence",
    "judge": "judge",
    "hitl": "approval",
    "outcome": "outcome",
    "writeback": "writeback",
}


def _span_dict(
    state: DecisionGraphState,
    *,
    phase_step: str,
    kind: str,
    model_or_tool: str,
    provider: str,
    latency_ms: float,
    status: str = "ok",
    tokens_in: int = 0,
    tokens_out: int = 0,
    cost_amount: float | None = None,
    cache_hit: bool = False,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Step 8 span dict (persisted to spans table + exported by API)."""
    return {
        "span_id": f"sp_{uuid.uuid4().hex[:12]}",
        "parent_span_id": None,
        "trace_id": state.get("trace_id") or f"tr_{state.get('decision_id', '')}",
        "tenant_id": state.get("tenant_id", ""),
        "decision_id": state.get("decision_id"),
        "run_id": f"run_{state.get('decision_id', '')}",
        "attempt": 1,
        "phase_step": phase_step,
        "kind": kind,
        "model_or_tool": model_or_tool,
        "provider": provider,
        "prompt_version": "v1.0",
        "guardrail_version": None,
        "model_config_version": "1.0",
        "tool_def_hash": None,
        "app_version": "1.0.0",
        "lang": state.get("lang", "ja"),
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_estimated": False,
        "latency_ms": round(latency_ms, 2),
        "ttfb_ms": None,
        "status": "cache_hit" if cache_hit else status,
        "error_type": None,
        "retry_count": 0,
        "cache_hit": cache_hit,
        "cost_amount": cost_amount,
        "cost_currency": "USD",
        "price_table_version": "",
        "cost_estimated": cost_amount is None,
        "prompt_hash": "",
        "prompt_bytes": 0,
        "output_hash": "",
        "output_bytes": 0,
        "captured_prompt_redacted": None,
        "captured_output_redacted": None,
        "attributes": attributes or {},
        "started_at": datetime.now(UTC).isoformat(),
    }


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


def _guardrail_ctx(state: DecisionGraphState) -> GuardrailContext:
    return GuardrailContext(
        tenant_id=state["tenant_id"],
        user_id=state.get("requester_id", "user_analyst_01"),
        role=state.get("requester_role", "analyst"),
        lang=state.get("lang", "ja"),
        decision_id=state["decision_id"],
    )


def _event_dicts(results: list[GuardrailResult]) -> list[dict[str, Any]]:
    return [asdict(r.event) for r in results if r.event is not None]


def build_decision_graph(
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    tool_executor: ToolExecutor | None = None,
    draft_generator: DraftGenerator | None = None,
    max_evidence_loops: int = MAX_EVIDENCE_LOOPS,
    budgets: HypothesisGatheringBudgets | None = None,
    llm_service: DecisionLLMService | None = None,
    guardrail_pipeline: GuardrailPipeline | None = None,
    retrieval_search: RetrievalSearch | None = None,
    memory_search: MemorySearch | None = None,
) -> Any:
    """Compile the main decision StateGraph with real conditional routing.

    Defaults are the labelled fake LLM provider + fake-Bedrock guardrail
    pipeline so graph-only callers/tests run offline; the API passes
    settings-built services (live when ``LLM_MODE=live``).
    """
    active_budgets = budgets or HypothesisGatheringBudgets()
    llm: DecisionLLMService = llm_service or FakeDecisionLLMService()
    pipeline = guardrail_pipeline or GuardrailPipeline()

    def _ops_check(
        state: DecisionGraphState, *, extra_tokens: int = 0, extra_cost: float = 0.0
    ) -> GuardrailResult:
        return pipeline.check_ops(
            {
                "tokens_used": int(state.get("ops_tokens_used", 0)) + extra_tokens,
                "request_cost_usd": float(state.get("ops_cost_usd", 0.0)) + extra_cost,
                "tenant_daily_cost_usd": float(state.get("tenant_daily_cost_usd", 0.0))
                + float(state.get("ops_cost_usd", 0.0))
                + extra_cost,
                "graph_steps": len(state.get("events", [])),
                # Per-run tool cap is enforced by the planner budgets each
                # retrieve visit; cumulative calls across evidence loops are
                # bounded by max_evidence_loops, not this per-run cap.
                "tool_calls_count": min(
                    int(state.get("total_tool_calls", 0)),
                    active_budgets.max_tool_calls_per_run,
                ),
            },
            _guardrail_ctx(state),
        )

    def _blocked_updates(
        state: DecisionGraphState, node: str, results: list[GuardrailResult]
    ) -> dict[str, Any]:
        blocked = next(r for r in results if r.action == "block")
        return _with_event(
            state,
            node,
            "blocked",
            state="blocked",
            guardrail_events=[*state.get("guardrail_events", []), *_event_dicts(results)],
            guardrail_blocked={
                "layer": blocked.layer,
                "policy": blocked.policy,
                "refusal_message": blocked.refusal_message,
            },
            llm_mode=llm.mode,
        )

    async def ask(state: DecisionGraphState) -> dict[str, Any]:
        # Layers 1 (prompt), 2 (input), 7 (ops pre-check) enforced here.
        ctx = _guardrail_ctx(state)
        results = [
            pipeline.check_prompt({"prompt_name": "decision_system", "version": "v1.0"}, ctx),
            await pipeline.check_input_async(state["question"], ctx),
            _ops_check(state),
        ]
        if any(r.action == "block" for r in results):
            return _blocked_updates(state, "ask", results)
        question = state["question"]
        input_res = results[1]
        if input_res.action == "mask" and isinstance(input_res.sanitized_payload, str):
            question = input_res.sanitized_payload
        questions = clarification_questions(question, lang=state.get("lang", "ja"))
        now = datetime.now(UTC)
        return _with_event(
            state,
            "ask",
            "clarifying" if questions else "gathering",
            state="clarifying" if questions else "gathering",
            question=question,
            clarification_questions=questions,
            version=int(state.get("version", 1)),
            evidence_loops_used=int(state.get("evidence_loops_used", 0)),
            validation_retries=0,
            llm_mode=llm.mode,
            guardrail_events=[*state.get("guardrail_events", []), *_event_dicts(results)],
            created_at=state.get("created_at") or now.isoformat(),
            approval_due_at=state.get("approval_due_at") or (now + timedelta(hours=24)).isoformat(),
            outcome_review_due_at=state.get("outcome_review_due_at")
            or (now + timedelta(days=14)).isoformat(),
        )

    async def clarify(state: DecisionGraphState) -> dict[str, Any]:
        answer = interrupt(
            {
                "type": "clarification",
                "decision_id": state["decision_id"],
                "questions": state.get("clarification_questions", []),
            }
        )
        text = str(answer.get("answer", "")) if isinstance(answer, dict) else str(answer)
        # Layer 2 on the clarification answer too (post-interrupt code only
        # runs on resume, so no duplicate LLM/guardrail work).
        input_res = await pipeline.check_input_async(text, _guardrail_ctx(state))
        if input_res.action == "block":
            return _blocked_updates(state, "clarify", [input_res])
        if input_res.action == "mask" and isinstance(input_res.sanitized_payload, str):
            text = input_res.sanitized_payload
        return _with_event(
            state,
            "clarify",
            "gathering",
            state="gathering",
            clarification_answer=text,
            question=f"{state['question']}\nClarification: {text}".strip(),
            guardrail_events=[*state.get("guardrail_events", []), *_event_dicts([input_res])],
        )

    def rewrite_route(state: DecisionGraphState) -> dict[str, Any]:
        workflow = state.get("workflow", "delivery_planning")
        extra = {
            "delivery_planning": "delivery route SLA cold-chain berth staffing constraints",
            "staffing": "staffing shift qualification overtime Article 36 constraints",
            "vessel_allocation": "vessel berth ETA draft priority cargo constraints",
            "model_release": "model release benchmark regression latency readiness",
            "cold_chain_route_selection": "cold-chain route SLA breach probability route cost berth priority",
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
        retrieval_provenance: dict[str, Any] = dict(state.get("retrieval_provenance", {}))
        # Step 8: long-term memory (approved lessons/facts only, policy-gated
        # at write) enters evidence as past_decision_lesson context with
        # provenance — never as verified fact (validator enforces this).
        memory_context: list[dict[str, Any]] = list(state.get("memory_context", []))
        memory_spans: list[dict[str, Any]] = []
        if memory_search is not None and not memory_context:
            mem_started = time.perf_counter()
            try:
                found = memory_search(
                    tenant_id=tenant_id,
                    user_id=state.get("requester_id", ""),
                    query=state["question"],
                )
            except Exception as exc:  # memory failure must not break decisions
                found = []
                ledger.record_gap(
                    round_num=1,
                    mcp_server="memory",
                    tool_name="search_memories",
                    reason=f"Memory search failed: {type(exc).__name__}: {exc}",
                )
            for mem in found[:5]:
                memory_context.append(mem)
                ledger.register_item(
                    tenant_id=tenant_id,
                    source_type="past_decision_lesson",
                    source_id=str(mem.get("memory_id", "")),
                    raw_text=str(mem.get("content", "")),
                    structured_data={
                        "origin": "long_term_memory",
                        "label": "past decision lesson (context only, not verified fact)",
                        "memory_id": mem.get("memory_id"),
                        "topic_key": mem.get("topic_key"),
                        "memory_type": mem.get("memory_type"),
                        "provider": mem.get("provider"),
                        "source_decision_id": mem.get("source_decision_id"),
                        "source_outcome_id": mem.get("source_outcome_id"),
                        "approval_id": mem.get("approval_id"),
                    },
                )
            memory_spans.append(
                _span_dict(
                    state,
                    phase_step="memory",
                    kind="memory",
                    model_or_tool="search_memories",
                    provider="memory",
                    latency_ms=(time.perf_counter() - mem_started) * 1000,
                    attributes={"memory_hits": len(memory_context)},
                )
            )
        if retrieval_search is not None:
            # Step 6: KB evidence comes from the real DB retrieval service,
            # not the in-process demo kb_search handler (Step 7 = MCP transport
            # for the remaining tools).
            try:
                result = await retrieval_search(
                    tenant_id=tenant_id,
                    caller_role=state.get("requester_role", "analyst"),
                    query=question,
                    lang=lang,
                    top_k=5,
                )
                retrieval_provenance = dict(result.get("provenance", {}))
                seen_chunks = {str(i.get("source_id")) for i in state.get("ledger_items", [])}
                for hit in result.get("hits", []):
                    if str(hit.get("chunk_id")) in seen_chunks:
                        continue
                    ledger.add_kb_chunk(
                        chunk_id=str(hit["chunk_id"]),
                        text=str(hit.get("text", "")),
                        tenant_id=tenant_id,
                        metadata={
                            "acl_tags": list(hit.get("acl_tags", [])),
                            "entity_type": hit.get("entity_type", ""),
                            "entity_ids": list(hit.get("entity_ids", [])),
                            "score": hit.get("score"),
                            "lang": hit.get("lang", lang),
                            "is_synthetic": bool(hit.get("is_synthetic", False)),
                            "retrieval": "db_hybrid_step6",
                        },
                    )
                ledger.total_tool_calls += 1
            except Exception as exc:  # explicit gap, never silent demo fallback
                ledger.record_gap(
                    round_num=1,
                    mcp_server="knowledge_base",
                    tool_name="kb_search",
                    reason=f"DB retrieval failed: {type(exc).__name__}: {exc}",
                )
        r1 = build_round1_plan(
            question,
            tenant_id=tenant_id,
            lang=lang,
            workflow=state.get("workflow", "delivery_planning"),
        )
        if retrieval_search is not None:
            r1 = [
                c
                for c in r1
                if not (c.mcp_server == "knowledge_base" and c.tool_name == "kb_search")
            ]
        await execute_gathering_round(1, r1, ledger, active_budgets, tool_executor=tool_executor)
        r2 = build_round2_plan(
            question,
            ledger,
            tenant_id=tenant_id,
            lang=lang,
            workflow=state.get("workflow", "delivery_planning"),
        )
        if not ledger.budget_exhausted:
            await execute_gathering_round(
                2, r2, ledger, active_budgets, tool_executor=tool_executor
            )
        # Layer 4 (retriever ACL/PII/injection) on every evidence item
        # before it can reach an LLM prompt; Layer 5 tool events arrive
        # via envelopes into ledger.guardrail_events.
        ctx = _guardrail_ctx(state)
        kept_items: list[dict[str, Any]] = []
        retriever_results: list[GuardrailResult] = []
        prior_ids = {str(i.get("evidence_id")) for i in state.get("ledger_items", [])}
        for item in ledger.items():
            if item.evidence_id in prior_ids:
                kept_items.append(item.to_dict())  # already checked last visit
                continue
            chunk = {
                "chunk_id": item.evidence_id,
                "tenant_id": item.tenant_id,
                "acl_tags": list(item.structured_data.get("acl_tags", []) or []),
                "text": item.raw_text,
                "external": item.external,
            }
            res = await pipeline.check_retriever_chunk_async(chunk, ctx)
            retriever_results.append(res)
            if res.action == "block":
                continue  # poisoned / cross-tenant / ACL-denied: dropped
            item_dict = item.to_dict()
            if res.action == "mask":
                if isinstance(res.sanitized_payload, dict):
                    item_dict["raw_text"] = str(res.sanitized_payload.get("text", item.raw_text))
                elif isinstance(res.sanitized_payload, str):
                    item_dict["raw_text"] = res.sanitized_payload
            kept_items.append(item_dict)
        total_tool_calls = int(state.get("total_tool_calls", 0)) + ledger.total_tool_calls
        ops_res = pipeline.check_ops(
            {
                "tokens_used": int(state.get("ops_tokens_used", 0)),
                "request_cost_usd": float(state.get("ops_cost_usd", 0.0)),
                "tenant_daily_cost_usd": float(state.get("tenant_daily_cost_usd", 0.0))
                + float(state.get("ops_cost_usd", 0.0)),
                "graph_steps": len(state.get("events", [])),
                "tool_calls_count": ledger.total_tool_calls,
            },
            ctx,
        )
        return _with_event(
            state,
            "retrieve",
            "gathering",
            state="gathering",
            ledger_items=kept_items,
            memory_context=memory_context,
            spans=[*state.get("spans", []), *memory_spans],
            retrieval_provenance=retrieval_provenance,
            gaps=[g.to_dict() for g in ledger.gaps],
            total_tool_calls=total_tool_calls,
            guardrail_events=[
                *state.get("guardrail_events", []),
                *ledger.guardrail_events,
                *_event_dicts(retriever_results),
                *_event_dicts([ops_res]),
            ],
        )

    async def hypothesise(state: DecisionGraphState) -> dict[str, Any]:
        ledger = _ledger_from_state(state)
        if draft_generator is not None:
            drafts = draft_generator(
                state["question"], ledger, state.get("lang", "ja"), active_budgets.max_options
            )
            call_meta: dict[str, Any] = {
                "task": "hypothesis_generation",
                "mode": "injected",
                "provider": "test_injected",
                "cache": {"backend": "bypassed", "hit": False},
                "usage": None,
                "cost_usd": None,
                "error": None,
            }
        else:
            drafts, call_meta = await llm.hypothesise(
                question=state["question"],
                ledger=ledger,
                tenant_id=state["tenant_id"],
                decision_id=state["decision_id"],
                requester_id=state.get("requester_id", ""),
                workflow=state.get("workflow", "delivery_planning"),
                lang=state.get("lang", "ja"),
                max_options=active_budgets.max_options,
            )
        usage = call_meta.get("usage") or {}
        tokens = int(state.get("ops_tokens_used", 0)) + int(usage.get("total_tokens", 0))
        cost = float(state.get("ops_cost_usd", 0.0)) + float(call_meta.get("cost_usd") or 0.0)
        # Layer 7 after the LLM call: budget exceeded routes to the human
        # via judge needs_more_info (ops_blocked), never more LLM loops.
        ops_res = _ops_check({**state, "ops_tokens_used": tokens, "ops_cost_usd": cost})
        ops_blocked = ops_res.action == "block"
        return _with_event(
            state,
            "hypothesise",
            "hypotheses_ready",
            state="hypotheses_ready",
            draft_hypotheses=[asdict(d) for d in drafts],
            spans=[
                *state.get("spans", []),
                _span_dict(
                    state,
                    phase_step="hypothesis",
                    kind="llm",
                    model_or_tool=str(call_meta.get("model_configured") or llm.mode),
                    provider=str(call_meta.get("provider") or llm.mode),
                    latency_ms=float(call_meta.get("latency_ms") or 0.0),
                    status="error" if call_meta.get("error") else "ok",
                    tokens_in=int(usage.get("input_tokens", 0)),
                    tokens_out=int(usage.get("output_tokens", 0)),
                    cost_amount=call_meta.get("cost_usd"),
                    cache_hit=bool((call_meta.get("cache") or {}).get("hit", False)),
                    attributes={"task": "hypothesis_generation", "llm_mode": llm.mode},
                ),
            ],
            llm_mode=llm.mode,
            llm_calls=[*state.get("llm_calls", []), call_meta],
            ops_tokens_used=tokens,
            ops_cost_usd=cost,
            ops_blocked=ops_blocked,
            guardrail_events=[*state.get("guardrail_events", []), *_event_dicts([ops_res])],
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
        retry_pending = (
            status == "insufficient_evidence"
            and retries < max_evidence_loops
            and not state.get("ops_blocked")
        )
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

    async def judge(state: DecisionGraphState) -> dict[str, Any]:
        ledger = _ledger_from_state(state)
        stored_calcs: dict[str, dict[str, Any]] = {}
        for item in state.get("ledger_items", []):
            if item.get("source_type") == "calculator_result":
                data = dict(item.get("structured_data", {}))
                formula_id = str(data.get("formula_id") or item["source_id"])
                option_id = data.get("option_id") or (data.get("inputs") or {}).get("option_id")
                if option_id:
                    # Per-option runs stay addressable per option; the
                    # legacy un-suffixed key keeps the leading option (H1).
                    stored_calcs[f"{formula_id}:{option_id}"] = data
                    stored_calcs[f"{item['source_id']}:{option_id}"] = data
                    if option_id != "H1" and formula_id in stored_calcs:
                        continue
                stored_calcs[formula_id] = data
                stored_calcs[str(item["source_id"])] = data
        hypotheses = _hypotheses_from_state(state)
        workflow = state.get("workflow", "delivery_planning")
        reviewed_by, criteria = load_decision_criteria(workflow)
        table = build_comparison_table(
            hypotheses, ledger, criteria, workflow=workflow, weights_reviewed_by=reviewed_by
        )
        insufficient = state.get("validation_status") == "insufficient_evidence"
        proposed = (
            "needs_more_info"
            if insufficient or state.get("ops_blocked")
            else state.get("proposed_verdict", "recommend_approve")
        )
        if hypotheses and not state.get("ops_blocked"):
            proposal, call_meta = await llm.judge_proposal(
                table=table,
                hypotheses=hypotheses,
                ledger=ledger,
                tenant_id=state["tenant_id"],
                decision_id=state["decision_id"],
                requester_id=state.get("requester_id", ""),
                workflow=workflow,
                lang=state.get("lang", "ja"),
                proposed_verdict=proposed,
            )
            if insufficient:
                proposal = type(proposal)(
                    proposed_verdict="needs_more_info",
                    leading_option_id=proposal.leading_option_id,
                    rationale=proposal.rationale,
                    conditions=proposal.conditions,
                    risks=proposal.risks,
                    cited_hypothesis_ids=proposal.cited_hypothesis_ids,
                    cited_evidence_ids=proposal.cited_evidence_ids,
                )
        else:
            from alba_one.agents.judge.judge import JudgeProposalInput

            proposal = JudgeProposalInput(proposed_verdict=cast("Any", proposed))
            call_meta = {
                "task": "decision_judge",
                "mode": llm.mode,
                "provider": "deterministic_gate",
                "cache": {"backend": "bypassed", "hit": False},
                "usage": None,
                "cost_usd": None,
                "error": "skipped_no_hypotheses_or_ops_blocked",
            }
        rec = run_decision_judge(
            decision_id=state["decision_id"],
            tenant_id=state["tenant_id"],
            workflow=workflow,
            hypotheses=hypotheses,
            ledger=ledger,
            lang=state.get("lang", "ja"),
            proposed_verdict=cast("Any", proposed),
            version=int(state.get("version", 1)),
            proposal=proposal,
            comparison_table=table,
        )
        # Layer 3 (output): citation/grounding/PII/secret check on the
        # recommendation before a human ever sees it. Blocked output is
        # withheld and capped to needs_more_info for the human.
        ctx = _guardrail_ctx(state)
        sources = {it.evidence_id: it.raw_text for it in ledger.items()}
        claims = [
            {
                "statement": h.statement,
                "citations": [{"ref_id": c.evidence_id} for c in h.citations],
            }
            for h in hypotheses
        ]
        output_res = await pipeline.check_output_async(
            {
                "text": rec.rationale,
                "claims": claims,
                "available_sources_by_ref_id": sources,
                "require_citations": bool(claims),
            },
            ctx,
        )
        rec_dict = rec.to_dict()
        if output_res.action == "block" and hypotheses:
            rec_dict["verdict"] = "needs_more_info"
            rec_dict["rationale"] = output_res.refusal_message or rec.rationale
            rec_dict["output_guardrail_blocked"] = output_res.policy
        elif output_res.action == "mask" and isinstance(output_res.sanitized_payload, str):
            rec_dict["rationale"] = output_res.sanitized_payload
        # Layer 6 (HITL gate): final recommendation always escalates to a
        # human — the graph interrupt below is the enforcement.
        hitl_res = pipeline.check_hitl(
            {
                "kind": "recommendation_gate",
                "is_final_recommendation": True,
                "is_write_action": False,
                "confidence": 0.0,
                "risk_level": "medium",
            },
            ctx,
        )
        usage = call_meta.get("usage") or {}
        tokens = int(state.get("ops_tokens_used", 0)) + int(usage.get("total_tokens", 0))
        cost = float(state.get("ops_cost_usd", 0.0)) + float(call_meta.get("cost_usd") or 0.0)
        ops_res = _ops_check({**state, "ops_tokens_used": tokens, "ops_cost_usd": cost})
        return _with_event(
            state,
            "judge",
            "awaiting_approval",
            state="awaiting_approval",
            recommendation=rec_dict,
            spans=[
                *state.get("spans", []),
                _span_dict(
                    state,
                    phase_step="judge",
                    kind="llm",
                    model_or_tool=str(call_meta.get("model_configured") or llm.mode),
                    provider=str(call_meta.get("provider") or llm.mode),
                    latency_ms=float(call_meta.get("latency_ms") or 0.0),
                    status="error" if call_meta.get("error") else "ok",
                    tokens_in=int(usage.get("input_tokens", 0)),
                    tokens_out=int(usage.get("output_tokens", 0)),
                    cost_amount=call_meta.get("cost_usd"),
                    cache_hit=bool((call_meta.get("cache") or {}).get("hit", False)),
                    attributes={"task": "decision_judge", "llm_mode": llm.mode},
                ),
                _span_dict(
                    state,
                    phase_step="output_guardrail",
                    kind="guardrail",
                    model_or_tool=output_res.policy,
                    provider="guardrails",
                    latency_ms=0.0,
                    status="blocked" if output_res.action == "block" else "ok",
                    attributes={"policy": output_res.policy, "layer": output_res.layer},
                ),
            ],
            stored_calculators=stored_calcs,
            llm_mode=llm.mode,
            llm_calls=[*state.get("llm_calls", []), call_meta],
            ops_tokens_used=tokens,
            ops_cost_usd=cost,
            ops_blocked=bool(state.get("ops_blocked")) or ops_res.action == "block",
            guardrail_events=[
                *state.get("guardrail_events", []),
                *_event_dicts([output_res, hitl_res, ops_res]),
            ],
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
        if state.get("state") == "blocked":
            return END
        return "clarify" if state.get("clarification_questions") else "rewrite"

    def route_after_clarify(state: DecisionGraphState) -> str:
        return END if state.get("state") == "blocked" else "rewrite"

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

    def _traced(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
        async def _run(state: DecisionGraphState) -> dict[str, Any]:
            started = time.perf_counter()
            result = fn(state)
            if hasattr(result, "__await__"):
                result = await result
            result = dict(result)
            span = _span_dict(
                {**state, **result},
                phase_step=_NODE_PHASE_STEP.get(name, "api_request"),
                kind="graph_node",
                model_or_tool=name,
                provider="langgraph",
                latency_ms=(time.perf_counter() - started) * 1000,
                status="blocked" if result.get("state") == "blocked" else "ok",
                attributes={"node": name, "phase": result.get("phase", "")},
            )
            result["spans"] = [*result.get("spans", state.get("spans", [])), span]
            if not result.get("trace_id"):
                result["trace_id"] = state.get("trace_id") or f"tr_{state.get('decision_id', '')}"
            return result

        return _run

    graph = StateGraph(DecisionGraphState)
    graph.add_node("ask", _traced("ask", ask))
    graph.add_node("clarify", _traced("clarify", clarify))
    graph.add_node("rewrite", _traced("rewrite", rewrite_route))
    graph.add_node("retrieve", _traced("retrieve", retrieve))
    graph.add_node("hypothesise", _traced("hypothesise", hypothesise))
    graph.add_node("validate", _traced("validate", validate))
    graph.add_node("judge", _traced("judge", judge))
    graph.add_node("hitl", _traced("hitl", hitl))
    graph.add_node("outcome", _traced("outcome", outcome))
    graph.add_node("writeback", _traced("writeback", writeback))
    graph.add_edge(START, "ask")
    graph.add_conditional_edges("ask", route_after_ask, ["clarify", "rewrite", END])
    graph.add_conditional_edges("clarify", route_after_clarify, ["rewrite", END])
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
        "validation_report": state.get("validation_report", {}),
        "llm_mode": state.get("llm_mode", "fake"),
        "llm_calls": state.get("llm_calls", []),
        "guardrail_events": state.get("guardrail_events", []),
        "guardrail_blocked": state.get("guardrail_blocked", {}),
        "retrieval_provenance": state.get("retrieval_provenance", {}),
        "ops_tokens_used": int(state.get("ops_tokens_used", 0)),
        "ops_cost_usd": float(state.get("ops_cost_usd", 0.0)),
        "graph_events": state.get("events", []),
        "trace_id": state.get("trace_id", ""),
        "spans": state.get("spans", []),
        "memory_context": state.get("memory_context", []),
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


class _TenantBoundExecutor:
    """MCP transport executor bound to each call's tenant (Step 7)."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._by_tenant: dict[str, Any] = {}

    async def __call__(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tenant_id = str(arguments.get("tenant_id") or "tenant_alba_demo")
        executor = self._by_tenant.get(tenant_id)
        if executor is None:
            executor = self._factory()
            executor.tenant_id = tenant_id
            self._by_tenant[tenant_id] = executor
        return cast(dict[str, Any], await executor(server, tool, arguments))


def _services_from_settings(settings: Any | None) -> dict[str, Any]:
    if settings is None:
        return {}

    async def _retrieval_search(**kwargs: Any) -> dict[str, Any]:
        from alba_one.db.session import get_session_factory
        from alba_one.kb.service import RetrievalService

        async with get_session_factory()() as session:
            return await RetrievalService(session, settings).search(**kwargs)

    from alba_one.mcp_client.client import MCPTransportExecutor

    def _tool_executor_factory() -> Any:
        # Tenant is bound per call from arguments; executor defaults are
        # overridden by the tenant_id in each planned call's arguments.
        return MCPTransportExecutor(
            tenant_id=settings.default_tenant_id,
            user_id=settings.default_user_id,
            role=settings.default_user_role,
            agent_role="hypothesis_generator",
            transport_mode=settings.mcp_transport_mode,
            bearer_token=settings.mcp_bearer_token,
            timeout_seconds=settings.mcp_timeout_seconds,
        )

    def _memory_search(*, tenant_id: str, user_id: str, query: str) -> list[dict[str, Any]]:
        from dataclasses import asdict as _asdict

        from alba_one.mcp_servers.domain_data import sync_session
        from alba_one.memory.factory import build_memory_service

        svc = build_memory_service(settings, session_factory=sync_session)
        items = svc.search_memories(
            tenant_id=tenant_id, user_id=user_id, query=query, team_id="tenant_shared", top_k=5
        )
        return [_asdict(i) for i in items]

    return {
        "memory_search": _memory_search,
        "llm_service": build_decision_llm_service(settings),
        "guardrail_pipeline": build_guardrail_pipeline(settings),
        "retrieval_search": _retrieval_search,
        "tool_executor": _TenantBoundExecutor(_tool_executor_factory),
        "budgets": HypothesisGatheringBudgets(
            max_options=settings.max_options,
            max_tool_calls_per_run=settings.max_tool_calls_per_run,
            round1_max_calls=settings.round1_max_calls,
            round2_max_calls=settings.round2_max_calls,
            tool_timeout_seconds=max(settings.tool_timeout_seconds, settings.mcp_timeout_seconds),
            max_run_cost=settings.max_run_cost,
        ),
    }


async def run_decision_graph(
    initial: DecisionGraphState, *, database_url: str, settings: Any | None = None
) -> dict[str, Any]:
    """Start a decision thread; returns state at first interrupt (or END)."""
    async with open_checkpointer(database_url) as saver:
        graph = build_decision_graph(checkpointer=saver, **_services_from_settings(settings))
        result = await graph.ainvoke(initial, config=_config(initial["decision_id"]))
        result = await _attach_interrupt(graph, initial["decision_id"], dict(result))
    return result


async def resume_decision_graph(
    decision_id: str,
    resume_payload: dict[str, Any],
    *,
    database_url: str,
    settings: Any | None = None,
) -> dict[str, Any]:
    """Resume a paused thread with ``Command(resume=...)`` (restart-safe)."""
    async with open_checkpointer(database_url) as saver:
        graph = build_decision_graph(checkpointer=saver, **_services_from_settings(settings))
        result = await graph.ainvoke(Command(resume=resume_payload), config=_config(decision_id))
        result = await _attach_interrupt(graph, decision_id, dict(result))
    return result


async def graph_thread_exists(decision_id: str, *, database_url: str) -> bool:
    async with open_checkpointer(database_url) as saver:
        graph = build_decision_graph(checkpointer=saver)
        snapshot = await graph.aget_state(_config(decision_id))
    return bool(snapshot.values)
