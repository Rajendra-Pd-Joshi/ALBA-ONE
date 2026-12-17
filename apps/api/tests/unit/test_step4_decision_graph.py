"""Step 4 tests: real LangGraph graph, interrupts/resume, SSE.

Graph-level tests use MemorySaver + injected draft generators for the
validate retry/insufficient branches. HTTP tests run the real app against
a temporary SQLite file DB (AsyncSqliteSaver checkpoints in a sibling
file) — restart = brand-new app/graph/saver objects, same files.
Postgres AsyncPostgresSaver is unverified live (no Postgres in VM).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from . import _bootstrap  # noqa: F401
import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from .test_step3_api_persistence import _client, _headers

from alba_one.agents.decision_graph import (
    build_decision_graph,
    clarification_questions,
)
from alba_one.agents.hypothesis.synthesizer import build_default_hypothesis_drafts

INITIAL = {
    "decision_id": "dec_graph_test",
    "tenant_id": "tenant_alba_demo",
    "requester_id": "analyst1",
    "question": "Should we prioritize route TYO-OI-B3 delivery tomorrow?",
    "workflow": "delivery_planning",
    "lang": "en",
}
CFG = {"configurable": {"thread_id": "dec_graph_test"}, "recursion_limit": 50}


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_graph_compiles_with_expected_nodes() -> None:
    graph = build_decision_graph(checkpointer=MemorySaver())
    nodes = set(graph.get_graph().nodes)
    assert {
        "ask",
        "clarify",
        "rewrite",
        "retrieve",
        "hypothesise",
        "validate",
        "judge",
        "hitl",
        "outcome",
        "writeback",
    } <= nodes


def test_clarification_gate() -> None:
    assert clarification_questions("What about it?", lang="en")
    assert clarification_questions("Help?", lang="en")
    assert not clarification_questions(
        "Should we prioritize route TYO-OI-B3 delivery tomorrow?", lang="en"
    )
    assert not clarification_questions("first decision question", lang="en")


def test_clarify_interrupt_and_resume() -> None:
    async def scenario() -> None:
        graph = build_decision_graph(checkpointer=MemorySaver())
        result = await graph.ainvoke({**INITIAL, "question": "What about it?"}, config=CFG)
        assert result["state"] == "clarifying"
        snapshot = await graph.aget_state(CFG)
        interrupts = [i for t in snapshot.tasks for i in t.interrupts]
        assert interrupts[0].value["type"] == "clarification"
        assert interrupts[0].value["questions"]
        result = await graph.ainvoke(
            Command(resume={"answer": "Route TYO-OI-B3 delivery tomorrow, SLA first"}),
            config=CFG,
        )
        assert result["state"] == "awaiting_approval"
        assert result["clarification_answer"].startswith("Route TYO")
        assert [e["node"] for e in result["events"]][:3] == ["ask", "clarify", "rewrite"]

    _run(scenario())


def test_hitl_approve_outcome_writeback_and_reject_edit_branches() -> None:
    async def scenario() -> None:
        # approve -> outcome interrupt -> writeback interrupt -> END
        graph = build_decision_graph(checkpointer=MemorySaver())
        result = await graph.ainvoke(dict(INITIAL), config=CFG)
        assert result["state"] == "awaiting_approval"
        result = await graph.ainvoke(
            Command(resume={"action": "approve", "version": 2}), config=CFG
        )
        assert result["state"] == "approved"
        result = await graph.ainvoke(Command(resume={"outcome_id": "out_1"}), config=CFG)
        assert result["state"] == "outcome_reviewed"
        result = await graph.ainvoke(Command(resume={"status": "written_back"}), config=CFG)
        assert result["phase"] == "decision_asset"
        assert [e["node"] for e in result["events"]] == [
            "ask",
            "rewrite",
            "retrieve",
            "hypothesise",
            "validate",
            "judge",
            "hitl",
            "outcome",
            "writeback",
        ]

        # edit (approve_with_conditions) -> outcome interrupt; reject -> END
        for action, expected in (("edit", "approved_with_conditions"), ("reject", "rejected")):
            cfg = {"configurable": {"thread_id": f"dec_{action}"}, "recursion_limit": 50}
            graph = build_decision_graph(checkpointer=MemorySaver())
            await graph.ainvoke({**INITIAL, "decision_id": f"dec_{action}"}, config=cfg)
            result = await graph.ainvoke(
                Command(resume={"action": action, "version": 2}), config=cfg
            )
            assert result["state"] == expected

        # request_more_evidence loops back to retrieve and a fresh HITL pause
        cfg = {"configurable": {"thread_id": "dec_more"}, "recursion_limit": 50}
        graph = build_decision_graph(checkpointer=MemorySaver())
        await graph.ainvoke({**INITIAL, "decision_id": "dec_more"}, config=cfg)
        result = await graph.ainvoke(
            Command(
                resume={
                    "action": "request_more_evidence",
                    "questions": ["wind risk at Yokohama?"],
                    "version": 2,
                }
            ),
            config=cfg,
        )
        assert result["state"] == "awaiting_approval"
        assert result["evidence_loops_used"] == 1
        assert result["recommendation"]["version"] == 2
        assert [e["node"] for e in result["events"]].count("retrieve") == 2

    _run(scenario())


def test_validate_retry_loop_then_success_and_insufficient_exhausted() -> None:
    async def scenario() -> None:
        calls = {"n": 0}

        def flaky_drafts(question: str, ledger: Any, lang: str, max_options: int) -> list[Any]:
            calls["n"] += 1
            if calls["n"] <= 2:
                return []  # no valid hypothesis -> insufficient_evidence
            return build_default_hypothesis_drafts(
                question, ledger, lang=lang, max_options=max_options
            )

        graph = build_decision_graph(checkpointer=MemorySaver(), draft_generator=flaky_drafts)
        result = await graph.ainvoke(dict(INITIAL), config=CFG)
        assert result["state"] == "awaiting_approval"
        assert result["validation_status"] == "ok"
        assert result["validation_retries"] == 2
        assert [e["node"] for e in result["events"]].count("retrieve") == 3

        # Always insufficient: retries exhaust, judge caps at needs_more_info,
        # human still gets the HITL interrupt (no silent auto-decision).
        graph = build_decision_graph(
            checkpointer=MemorySaver(),
            draft_generator=lambda q, ledger, lang, max_options: [],
            max_evidence_loops=1,
        )
        cfg = {"configurable": {"thread_id": "dec_insufficient"}, "recursion_limit": 50}
        result = await graph.ainvoke({**INITIAL, "decision_id": "dec_insufficient"}, config=cfg)
        assert result["validation_status"] == "insufficient_evidence"
        assert result["recommendation"]["verdict"] == "needs_more_info"
        assert result["state"] == "awaiting_approval"
        assert [e["node"] for e in result["events"]].count("retrieve") == 2

    _run(scenario())


def _create(client: Any, query: str) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/decisions",
        json={"query": query, "workflow_domain": "delivery_planning", "language": "en"},
        headers=_headers("analyst1", "analyst"),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _approve_body(
    decision: dict[str, Any], action: str = "approve", **extra: Any
) -> dict[str, Any]:
    rec = decision["recommendation"]
    return {
        "action": action,
        "rationale": "reviewed",
        "recommendation_id": rec["recommendation_id"],
        "recommendation_hash": rec["recommendation_hash"],
        "expected_version": rec["version"],
        **extra,
    }


def test_http_clarify_flow_and_cross_tenant_denied(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        decision = _create(client, "What about it?")
        assert decision["state"] == "clarifying"
        assert decision["clarification_questions"]
        decision_id = decision["decision_id"]

        other = _headers("analyst2", "analyst", tenant="tenant_other")
        denied = client.post(
            f"/api/v1/decisions/{decision_id}/clarify",
            json={"answer": "Route TYO-OI-B3 tomorrow"},
            headers=other,
        )
        assert denied.status_code == 404

        clarified = client.post(
            f"/api/v1/decisions/{decision_id}/clarify",
            json={"answer": "Route TYO-OI-B3 delivery tomorrow, SLA first"},
            headers=_headers("analyst1", "analyst"),
        )
        assert clarified.status_code == 200, clarified.text
        assert clarified.json()["state"] == "awaiting_approval"
        assert clarified.json()["recommendation"]["recommendation_id"]

        again = client.post(
            f"/api/v1/decisions/{decision_id}/clarify",
            json={"answer": "again"},
            headers=_headers("analyst1", "analyst"),
        )
        assert again.status_code == 409


def test_http_sse_events_order_and_cross_tenant_denied(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        decision = _create(client, "Should we prioritize route TYO-OI-B3 delivery tomorrow?")
        decision_id = decision["decision_id"]

        resp = client.get(
            f"/api/v1/decisions/{decision_id}/events?follow=false",
            headers=_headers("viewer1", "viewer"),
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line[len("data:") :].strip())
            for line in resp.text.splitlines()
            if line.startswith("data:")
        ]
        assert [e["node"] for e in events] == [
            "ask",
            "rewrite",
            "retrieve",
            "hypothesise",
            "validate",
            "judge",
        ]
        assert all(e["schema_version"] == "1.0" for e in events)
        assert all(e["event_type"] == "state_changed" for e in events)
        assert events[-1]["state"] == "awaiting_approval"

        # Last-Event-ID replay resumes after the given event.
        resp2 = client.get(
            f"/api/v1/decisions/{decision_id}/events?follow=false",
            headers={
                **_headers("viewer1", "viewer"),
                "Last-Event-ID": events[2]["event_id"],
            },
        )
        replayed = [
            json.loads(line[len("data:") :].strip())
            for line in resp2.text.splitlines()
            if line.startswith("data:")
        ]
        assert [e["node"] for e in replayed] == ["hypothesise", "validate", "judge"]

        other = _headers("analyst2", "analyst", tenant="tenant_other")
        assert (
            client.get(
                f"/api/v1/decisions/{decision_id}/events?follow=false", headers=other
            ).status_code
            == 404
        )


def test_http_restart_resume_approve_outcome_writeback(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        decision = _create(client, "Should we prioritize route TYO-OI-B3 delivery tomorrow?")
        decision_id = decision["decision_id"]
        assert decision["state"] == "awaiting_approval"

    # Restart: new app + new graph/checkpointer objects, same DB files.
    # The HITL interrupt must resume from the durable checkpoint.
    with _client(tmp_path, monkeypatch) as client:
        fetched = client.get(
            f"/api/v1/decisions/{decision_id}", headers=_headers("viewer1", "viewer")
        ).json()
        approved = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json=_approve_body(fetched),
            headers=_headers("approver1", "approver"),
        )
        assert approved.status_code == 202, approved.text
        assert approved.json()["state"] == "approved"

        hyp_id = fetched["hypotheses"][0]["hypothesis_id"]
        outcome = client.post(
            f"/api/v1/decisions/{decision_id}/outcomes",
            json={
                "actual_kpis": {},
                "hypothesis_outcomes": {hyp_id: {"label": "confirmed", "rationale": "worked"}},
                "variance_reason": "on plan",
            },
            headers=_headers("approver1", "approver"),
        )
        assert outcome.status_code == 201, outcome.text
        writeback = client.post(
            f"/api/v1/outcomes/{outcome.json()['outcome_id']}/write-back",
            json={"statement_ja": "教訓", "statement_en": "Lesson"},
            headers=_headers("steward1", "knowledge_steward"),
        )
        assert writeback.status_code == 200, writeback.text

        final = client.get(
            f"/api/v1/decisions/{decision_id}", headers=_headers("viewer1", "viewer")
        ).json()
        assert final["state"] == "outcome_reviewed"
        assert final["phase"] == "decision_asset"
        assert [e["node"] for e in final["graph_events"]] == [
            "ask",
            "rewrite",
            "retrieve",
            "hypothesise",
            "validate",
            "judge",
            "hitl",
            "outcome",
            "writeback",
        ]


def test_http_request_more_evidence_loops_to_fresh_approval(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client(tmp_path, monkeypatch) as client:
        decision = _create(client, "Should we prioritize route TYO-OI-B3 delivery tomorrow?")
        decision_id = decision["decision_id"]

        more = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json=_approve_body(
                decision,
                action="request_more_evidence",
                questions=["What is the Yokohama wind risk tomorrow?"],
            ),
            headers=_headers("approver1", "approver"),
        )
        assert more.status_code == 202, more.text
        assert more.json()["state"] == "awaiting_approval"

        refreshed = client.get(
            f"/api/v1/decisions/{decision_id}", headers=_headers("viewer1", "viewer")
        ).json()
        assert refreshed["evidence_loops_used"] == 1
        assert refreshed["recommendation"]["version"] == 2

        approved = client.post(
            f"/api/v1/approvals/{decision_id}/decide",
            json=_approve_body(refreshed),
            headers=_headers("approver1", "approver"),
        )
        assert approved.status_code == 202, approved.text
        assert approved.json()["state"] == "approved"
