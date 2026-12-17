"""Decision LLM service seam (Step 5): fake deterministic vs live gateway.

One interface for the graph's hypothesise/judge nodes:

- ``FakeDecisionLLMService`` (``LLM_MODE=fake``, local/test): existing
  deterministic synthesizer + judge proposal defaults. Every call is
  labelled ``mode="fake"`` / ``provider="deterministic"`` in decision
  metadata — never presented as a live LLM call. Forbidden in
  staging/production by startup checks.
- ``LiveDecisionLLMService`` (``LLM_MODE=live``): versioned prompts from
  ``prompts/`` (decision_system + task prompt), ChatOpenAI-compatible
  gateway (Portkey/Bifrost/TensorZero/Mesh/OpenAI/OpenRouter via
  ``GATEWAY_*`` env), structured output with Pydantic schema validation,
  tenant/task/prompt-version metadata headers, fallback chain, timeout /
  retries (gateway factory), exact-match cache (tenant-keyed, HITL and
  side-effecting calls excluded by construction), one citation-repair
  call, and fail-closed errors (no silent fake substitution).

Live proof requires user-supplied keys + spend approval; this module is
exercised locally with a stub structured runnable in tests.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from alba_one.agents.hypothesis.ledger import EvidenceLedger
from alba_one.agents.hypothesis.synthesizer import build_default_hypothesis_drafts
from alba_one.agents.hypothesis.validator import (
    LLMCitationDraft,
    LLMHypothesisDraft,
    ValidatedHypothesis,
    validate_single_hypothesis,
)
from alba_one.agents.judge.comparison import ComparisonTable
from alba_one.agents.judge.judge import JudgeProposalInput
from alba_one.cache.llm_cache import ExactMatchLLMCache, build_llm_cache
from alba_one.core.config import Settings
from alba_one.core.pricing import calculate_llm_cost_usd
from alba_one.gateway.routing import GatewayCallMetadata
from alba_one.guardrails.prompt_layer import load_versioned_prompt

PROMPT_VERSION = "v1.0"
SCHEMA_VERSION = "schema1"


class CitationDraftOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    quote: str | None = None
    locator: str | None = None


class HypothesisDraftOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypothesis_id: str
    option_label: str
    is_baseline: bool
    statement: str
    stance: Literal["support", "oppose", "neutral"]
    rationale: str
    assumptions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    what_would_change_my_mind: str = ""
    citations: list[CitationDraftOut] = Field(default_factory=list)
    acknowledged_gaps: list[str] = Field(default_factory=list)
    depends_on_external: bool = False


class HypothesisSetOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypotheses: list[HypothesisDraftOut] = Field(min_length=1)


class JudgeProposalOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposed_verdict: Literal[
        "recommend_approve",
        "recommend_approve_with_conditions",
        "recommend_reject",
        "needs_more_info",
    ]
    leading_option_id: str | None = None
    rationale: str = ""
    conditions: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    cited_hypothesis_ids: list[str] = Field(default_factory=list)
    cited_evidence_ids: list[str] = Field(default_factory=list)


def _call_meta(
    *,
    task: str,
    mode: str,
    provider: str,
    model_role: str,
    model_configured: str | None,
    prompt_name: str,
    cache_backend: str = "bypassed",
    cache_hit: bool = False,
    repair_attempted: bool = False,
    usage: dict[str, Any] | None = None,
    cost_usd: float | None = None,
    latency_ms: float = 0.0,
    error: str | None = None,
    model_reported: str | None = None,
    prompt_sha256: str | None = None,
) -> dict[str, Any]:
    return {
        "call_id": f"llm_{uuid.uuid4().hex[:12]}",
        "task": task,
        "mode": mode,
        "provider": provider,
        "model_role": model_role,
        "model_configured": model_configured,
        "model_reported": model_reported,
        "prompt_name": prompt_name,
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": prompt_sha256,
        "structured_schema": SCHEMA_VERSION,
        "cache": {"backend": cache_backend, "hit": cache_hit},
        "repair_attempted": repair_attempted,
        "usage": usage,
        "cost_usd": cost_usd,
        "latency_ms": round(latency_ms, 2),
        "error": error,
    }


class DecisionLLMService(Protocol):
    mode: str

    async def hypothesise(
        self,
        *,
        question: str,
        ledger: EvidenceLedger,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        max_options: int,
    ) -> tuple[list[LLMHypothesisDraft], dict[str, Any]]: ...

    async def judge_proposal(
        self,
        *,
        table: ComparisonTable,
        hypotheses: list[ValidatedHypothesis],
        ledger: EvidenceLedger,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        proposed_verdict: str,
    ) -> tuple[JudgeProposalInput, dict[str, Any]]: ...


class FakeDecisionLLMService:
    """Deterministic local/test provider, explicitly labelled fake."""

    mode = "fake"

    async def hypothesise(
        self,
        *,
        question: str,
        ledger: EvidenceLedger,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        max_options: int,
    ) -> tuple[list[LLMHypothesisDraft], dict[str, Any]]:
        drafts = build_default_hypothesis_drafts(
            question, ledger, lang=lang, max_options=max_options
        )
        return drafts, _call_meta(
            task="hypothesis_generation",
            mode="fake",
            provider="deterministic",
            model_role="main",
            model_configured=None,
            prompt_name="hypothesis_generator",
        )

    async def judge_proposal(
        self,
        *,
        table: ComparisonTable,
        hypotheses: list[ValidatedHypothesis],
        ledger: EvidenceLedger,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        proposed_verdict: str,
    ) -> tuple[JudgeProposalInput, dict[str, Any]]:
        proposal = JudgeProposalInput(proposed_verdict=proposed_verdict)  # type: ignore[arg-type]
        return proposal, _call_meta(
            task="decision_judge",
            mode="fake",
            provider="deterministic",
            model_role="judge",
            model_configured=None,
            prompt_name="decision_judge",
        )


# Factory: (metadata, schema, model_role) -> runnable with ainvoke(messages)
StructuredFactory = Callable[[GatewayCallMetadata, Any, str], Any]


def _drafts_from_out(out: HypothesisSetOut, *, max_options: int) -> list[LLMHypothesisDraft]:
    drafts = [
        LLMHypothesisDraft(
            hypothesis_id=h.hypothesis_id,
            option_label=h.option_label,
            is_baseline=h.is_baseline,
            statement=h.statement,
            stance=h.stance,
            rationale=h.rationale,
            assumptions=list(h.assumptions),
            risks=list(h.risks),
            what_would_change_my_mind=h.what_would_change_my_mind,
            citations=[
                LLMCitationDraft(evidence_id=c.evidence_id, quote=c.quote, locator=c.locator)
                for c in h.citations
            ],
            acknowledged_gaps=list(h.acknowledged_gaps),
            depends_on_external=h.depends_on_external,
        )
        for h in out.hypotheses
    ]
    # Code-enforced shape: unique ids, at most max_options, exactly one
    # baseline kept first among baselines (extras demoted, not dropped).
    seen: set[str] = set()
    unique: list[LLMHypothesisDraft] = []
    for d in drafts:
        if d.hypothesis_id in seen:
            continue
        seen.add(d.hypothesis_id)
        unique.append(d)
    baselines = [d for d in unique if d.is_baseline]
    if len(baselines) > 1:
        fixed: list[LLMHypothesisDraft] = []
        kept = False
        for d in unique:
            if d.is_baseline and kept:
                d = LLMHypothesisDraft(
                    **{**asdict(d), "is_baseline": False, "citations": list(d.citations)}
                )
            elif d.is_baseline:
                kept = True
            fixed.append(d)
        unique = fixed
    return unique[: max(2, max_options)]


class LiveDecisionLLMService:
    """Live gateway provider. Fail-closed: errors never substitute fake."""

    mode = "live"

    def __init__(
        self,
        settings: Settings,
        *,
        cache: ExactMatchLLMCache | None = None,
        cache_backend: str = "unavailable",
        structured_factory: StructuredFactory | None = None,
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._cache_backend = cache_backend
        self._factory = structured_factory
        self._prompts: dict[str, str] = {}
        for name in ("decision_system", "hypothesis_generator", "decision_judge"):
            self._prompts[name] = load_versioned_prompt(name, PROMPT_VERSION)

    def _runnable(self, metadata: GatewayCallMetadata, schema: Any, model_role: str) -> Any:
        if self._factory is not None:
            return self._factory(metadata, schema, model_role)
        from alba_one.gateway.llm import create_structured_chat_model

        return create_structured_chat_model(
            metadata=metadata, schema=schema, model_role=model_role, settings=self._settings
        )

    def _model_for(self, model_role: str) -> str:
        return {
            "main": self._settings.main_model,
            "judge": self._settings.judge_model,
            "eval_judge": self._settings.eval_judge_model,
        }[model_role]

    def _cost(self, model: str, usage: dict[str, Any] | None) -> float | None:
        if not usage:
            return None
        try:
            return calculate_llm_cost_usd(
                model,
                int(usage.get("input_tokens", 0)),
                int(usage.get("output_tokens", 0)),
                self._settings.get_model_prices(),
            )
        except (KeyError, ValueError):
            return None

    async def _call_structured(
        self,
        *,
        task: str,
        prompt_name: str,
        model_role: str,
        schema: type[BaseModel],
        system_text: str,
        human_text: str,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        cache_identity: dict[str, Any],
        retrieval_ids: list[str],
    ) -> tuple[BaseModel | None, dict[str, Any]]:
        """One structured call with cache; returns (parsed|None, call_meta)."""
        model = self._model_for(model_role)
        prompt_version = (
            f"{prompt_name}:{PROMPT_VERSION}+decision_system:{PROMPT_VERSION}:{SCHEMA_VERSION}"
        )
        raw_input = hashlib.sha256(
            json.dumps(cache_identity, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        started = time.perf_counter()
        if self._cache is not None:
            try:
                hit = await asyncio.to_thread(
                    self._cache.get,
                    tenant_id=tenant_id,
                    model=model,
                    prompt_version=prompt_version,
                    raw_input=raw_input,
                    retrieval_chunk_ids=retrieval_ids,
                )
            except Exception:
                hit = None
            if hit is not None:
                try:
                    parsed = schema.model_validate(hit["payload"]["output"])
                    return parsed, _call_meta(
                        task=task,
                        mode="live",
                        provider=self._settings.gateway_provider,
                        model_role=model_role,
                        model_configured=model,
                        prompt_name=prompt_name,
                        cache_backend=self._cache_backend,
                        cache_hit=True,
                        usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        cost_usd=0.0,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        prompt_sha256=hashlib.sha256(system_text.encode()).hexdigest()[:16],
                    )
                except Exception:
                    pass  # corrupt cache entry = miss, labelled via hit=False
        metadata = GatewayCallMetadata(
            tenant_id=tenant_id,
            task=task,
            prompt_version=PROMPT_VERSION,
            trace_id=decision_id,
            user_id=requester_id,
        )
        try:
            runnable = self._runnable(metadata, schema, model_role)
            result = await runnable.ainvoke([("system", system_text), ("human", human_text)])
        except Exception as exc:
            return None, _call_meta(
                task=task,
                mode="live",
                provider=self._settings.gateway_provider,
                model_role=model_role,
                model_configured=model,
                prompt_name=prompt_name,
                cache_backend=self._cache_backend,
                latency_ms=(time.perf_counter() - started) * 1000,
                error=f"{type(exc).__name__}: {exc}"[:300],
                prompt_sha256=hashlib.sha256(system_text.encode()).hexdigest()[:16],
            )
        parsed_obj: Any = None
        usage: dict[str, Any] | None = None
        model_reported: str | None = None
        error: str | None = None
        if isinstance(result, dict) and "parsed" in result:
            parsed_obj = result.get("parsed")
            raw = result.get("raw")
            if result.get("parsing_error") is not None:
                error = f"structured_output_parse_error: {result['parsing_error']}"[:300]
            usage_meta = getattr(raw, "usage_metadata", None)
            if isinstance(usage_meta, dict):
                usage = {
                    "input_tokens": int(usage_meta.get("input_tokens", 0)),
                    "output_tokens": int(usage_meta.get("output_tokens", 0)),
                    "total_tokens": int(usage_meta.get("total_tokens", 0)),
                }
            resp_meta = getattr(raw, "response_metadata", None)
            if isinstance(resp_meta, dict):
                model_reported = resp_meta.get("model_name") or resp_meta.get("model")
        else:
            parsed_obj = result
        if parsed_obj is not None and not isinstance(parsed_obj, schema):
            try:
                parsed_obj = schema.model_validate(parsed_obj)
            except Exception as exc:
                error = f"structured_output_schema_error: {exc}"[:300]
                parsed_obj = None
        if parsed_obj is None and error is None:
            error = "structured_output_empty"
        meta = _call_meta(
            task=task,
            mode="live",
            provider=self._settings.gateway_provider,
            model_role=model_role,
            model_configured=model,
            prompt_name=prompt_name,
            cache_backend=self._cache_backend,
            usage=usage,
            cost_usd=self._cost(model, usage),
            latency_ms=(time.perf_counter() - started) * 1000,
            error=error,
            model_reported=str(model_reported) if model_reported else None,
            prompt_sha256=hashlib.sha256(system_text.encode()).hexdigest()[:16],
        )
        if parsed_obj is not None and self._cache is not None:
            try:
                await asyncio.to_thread(
                    self._cache.put,
                    tenant_id=tenant_id,
                    model=model,
                    prompt_version=prompt_version,
                    raw_input=raw_input,
                    response_payload={
                        "schema": SCHEMA_VERSION,
                        "output": parsed_obj.model_dump(mode="json"),
                    },
                    retrieval_chunk_ids=retrieval_ids,
                )
            except Exception:
                meta["cache"] = {
                    "backend": self._cache_backend,
                    "hit": False,
                    "error": "put_failed",
                }
        return parsed_obj, meta

    async def hypothesise(
        self,
        *,
        question: str,
        ledger: EvidenceLedger,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        max_options: int,
    ) -> tuple[list[LLMHypothesisDraft], dict[str, Any]]:
        if not ledger.items():
            return [], _call_meta(
                task="hypothesis_generation",
                mode="live",
                provider=self._settings.gateway_provider,
                model_role="main",
                model_configured=self._model_for("main"),
                prompt_name="hypothesis_generator",
                cache_backend=self._cache_backend,
                error="skipped_no_evidence",
            )
        system_text = (
            self._prompts["decision_system"] + "\n\n" + self._prompts["hypothesis_generator"]
        )
        human_text = json.dumps(
            {
                "question": question,
                "workflow": workflow,
                "lang": lang,
                "max_options": max_options,
                "evidence_ledger": ledger.format_for_prompt(),
                "instruction": (
                    "Return hypotheses citing ONLY ev_NNN ids above. Each citation quote "
                    "MUST be an exact substring copied character-for-character from that "
                    "evidence line, at most 12 words; never paraphrase a quote. Put NO "
                    "numbers at all in statement or rationale (numbers live in the "
                    "deterministic comparison table). Include exactly one baseline "
                    "(is_baseline=true). hypothesis_id values: H1, H2, H_BASELINE. "
                    "depends_on_external must be false unless you cite an [EXTERNAL] item."
                ),
            },
            ensure_ascii=False,
        )
        human_text = f"<retrieved_data>\n{human_text}\n</retrieved_data>"
        identity = {
            "task": "hypothesis_generation",
            "question": question,
            "workflow": workflow,
            "lang": lang,
            "max_options": max_options,
            "ledger_items": [it.to_dict() for it in ledger.items()],
            "gaps": [g.to_dict() for g in ledger.gaps],
        }
        parsed, meta = await self._call_structured(
            task="hypothesis_generation",
            prompt_name="hypothesis_generator",
            model_role="main",
            schema=HypothesisSetOut,
            system_text=system_text,
            human_text=human_text,
            tenant_id=tenant_id,
            decision_id=decision_id,
            requester_id=requester_id,
            cache_identity=identity,
            retrieval_ids=[it.evidence_id for it in ledger.items()],
        )
        if parsed is None:
            return [], meta  # fail closed -> insufficient_evidence path
        drafts = _drafts_from_out(parsed, max_options=max_options)  # type: ignore[arg-type]
        issues = {
            d.hypothesis_id: validate_single_hypothesis(d, ledger, run_tenant_id=tenant_id)[1]
            for d in drafts
        }
        failed = {hid: iss for hid, iss in issues.items() if iss}
        if not failed:
            return drafts, meta
        # One repair call with exact issues + valid evidence ids.
        repair_human = json.dumps(
            {
                "failed_hypotheses": [asdict(d) for d in drafts if d.hypothesis_id in failed],
                "issues": {hid: [i.to_dict() for i in iss] for hid, iss in failed.items()},
                "valid_evidence_ids": [it.evidence_id for it in ledger.items()],
                "evidence_ledger": ledger.format_for_prompt(),
                "instruction": (
                    "Fix ONLY the failed hypotheses. Each quote MUST be an exact "
                    "substring (<=12 words) copied character-for-character from the "
                    "cited evidence line. Remove ALL numbers from statement and "
                    "rationale. Cite only valid ev_NNN ids."
                ),
            },
            ensure_ascii=False,
            default=str,
        )
        repair_parsed, repair_meta = await self._call_structured(
            task="hypothesis_repair",
            prompt_name="hypothesis_generator",
            model_role="main",
            schema=HypothesisSetOut,
            system_text=system_text,
            human_text=f"<retrieved_data>\n{repair_human}\n</retrieved_data>",
            tenant_id=tenant_id,
            decision_id=decision_id,
            requester_id=requester_id,
            cache_identity={**identity, "repair_issues": sorted(failed)},
            retrieval_ids=[it.evidence_id for it in ledger.items()],
        )
        meta["repair_attempted"] = True
        meta["repair_call"] = repair_meta
        if repair_parsed is None:
            return drafts, meta  # validator node drops invalid, fail-closed
        repaired = {
            d.hypothesis_id: d
            for d in _drafts_from_out(repair_parsed, max_options=max_options)  # type: ignore[arg-type]
        }
        merged = [
            repaired.get(d.hypothesis_id, d) if d.hypothesis_id in failed else d for d in drafts
        ]
        return merged, meta

    async def judge_proposal(
        self,
        *,
        table: ComparisonTable,
        hypotheses: list[ValidatedHypothesis],
        ledger: EvidenceLedger,
        tenant_id: str,
        decision_id: str,
        requester_id: str,
        workflow: str,
        lang: str,
        proposed_verdict: str,
    ) -> tuple[JudgeProposalInput, dict[str, Any]]:
        system_text = self._prompts["decision_system"] + "\n\n" + self._prompts["decision_judge"]
        human_text = json.dumps(
            {
                "workflow": workflow,
                "lang": lang,
                "comparison_table": table.to_dict(),
                "hypotheses": [h.to_dict() for h in hypotheses],
                "instruction": (
                    "Propose a verdict citing only the hypothesis/evidence ids above. "
                    "Never invent numbers; deterministic gates may cap your verdict."
                ),
            },
            ensure_ascii=False,
            default=str,
        )
        identity = {
            "task": "decision_judge",
            "workflow": workflow,
            "lang": lang,
            "table": table.to_dict(),
            "hypotheses": [h.to_dict() for h in hypotheses],
        }
        parsed, meta = await self._call_structured(
            task="decision_judge",
            prompt_name="decision_judge",
            model_role="judge",
            schema=JudgeProposalOut,
            system_text=system_text,
            human_text=f"<retrieved_data>\n{human_text}\n</retrieved_data>",
            tenant_id=tenant_id,
            decision_id=decision_id,
            requester_id=requester_id,
            cache_identity=identity,
            retrieval_ids=sorted({c.evidence_id for h in hypotheses for c in h.citations}),
        )
        if parsed is None:
            # Fail closed to human with needs_more_info; never fake a verdict.
            return JudgeProposalInput(proposed_verdict="needs_more_info"), meta
        out: JudgeProposalOut = parsed  # type: ignore[assignment]
        proposal = JudgeProposalInput(
            proposed_verdict=out.proposed_verdict,
            leading_option_id=out.leading_option_id,
            rationale=out.rationale or None,
            conditions=list(out.conditions),
            risks=list(out.risks) or None,
            cited_hypothesis_ids=list(out.cited_hypothesis_ids) or None,
            cited_evidence_ids=list(out.cited_evidence_ids) or None,
        )
        return proposal, meta


def build_decision_llm_service(settings: Settings) -> DecisionLLMService:
    """Fake or live service from `LLM_MODE` (startup checks guard prod)."""
    if settings.llm_mode == "live":
        cache, backend = build_llm_cache(
            settings.redis_url, ttl_seconds=settings.llm_cache_ttl_seconds
        )
        return LiveDecisionLLMService(settings, cache=cache, cache_backend=backend)
    return FakeDecisionLLMService()
