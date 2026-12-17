"""Typed HTTP request/response schemas for the Decision OS API (Step 3).

Shapes match the web client contract (apps/web/src/lib/api/schema.d.ts).
Record payloads that are produced by domain services (hypotheses,
recommendation, proposed lesson) are typed at the envelope level with
``extra="allow"`` so service evolution does not break the API boundary,
while every field the client depends on is explicit.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from alba_one.schemas.common import Language
from alba_one.schemas.decision import ApprovalAction


class CreateDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=8000)
    workflow_domain: str = Field(default="delivery_planning", min_length=1, max_length=64)
    language: Language | None = None


class DecisionRecordResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    decision_id: str
    tenant_id: str
    requester_id: str
    question: str
    workflow: str
    lang: str
    state: str
    version: int
    evidence_loops_used: int = 0
    hypotheses: list[dict[str, Any]] = Field(default_factory=list)
    recommendation: dict[str, Any] = Field(default_factory=dict)
    tracked_conditions: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str | None = None


class ClarifyDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str = Field(..., min_length=1, max_length=8000)


class DecisionListResponse(BaseModel):
    tenant_id: str
    user_id: str
    items: list[DecisionRecordResponse]


class ApprovalConditionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(..., min_length=1)
    owner: str = Field(..., min_length=1)
    due_date: str = Field(..., min_length=1)
    verification_method: str = Field(..., min_length=1)


class ApprovalDecisionRequest(BaseModel):
    """Approver identity comes from auth context; body fields for it are rejected."""

    model_config = ConfigDict(extra="forbid")

    action: ApprovalAction
    rationale: str | None = None
    conditions: list[ApprovalConditionInput] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    recommendation_id: str = Field(..., min_length=1)
    recommendation_hash: str = Field(..., min_length=1)
    expected_version: int = Field(..., ge=0)


class ApprovalDecisionResponse(BaseModel):
    http_status: int = 202
    decision_id: str
    approval_id: str
    state: str
    outbox_status: str
    diverged_from_recommendation: bool
    tracked_conditions: list[dict[str, Any]] = Field(default_factory=list)
    graph_phase: str = ""


class HypothesisOutcomeInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    label: Literal["confirmed", "refuted", "inconclusive"]
    rationale: str = ""


class OutcomeSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actual_kpis: dict[str, float] = Field(default_factory=dict)
    hypothesis_outcomes: dict[str, HypothesisOutcomeInput] = Field(..., min_length=1)
    topic_key: str | None = None
    proposed_lesson_ja: str | None = None
    proposed_lesson_en: str | None = None
    variance_reason: str = ""
    conditions_status: list[dict[str, Any]] | None = None


class OutcomeRecordResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    outcome_id: str
    decision_id: str
    tenant_id: str
    reviewer_id: str
    actual_kpis: dict[str, float] = Field(default_factory=dict)
    actual_vs_predicted: list[dict[str, Any]] = Field(default_factory=list)
    hypothesis_outcomes: dict[str, Any] = Field(default_factory=dict)
    variance_reason: str = ""
    proposed_lesson: dict[str, Any] = Field(default_factory=dict)
    reviewed_at: str | None = None


class WriteBackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    statement_ja: str = Field(..., min_length=1)
    statement_en: str = Field(..., min_length=1)
    approved: bool = True


class WriteBackResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    status: Literal["written_back", "rejected"]
    lesson: dict[str, Any]
    superseded_lesson_ids: list[str] = Field(default_factory=list)
    kb_chunks_indexed: int = 0
    memory_id: str | None = None


class OutcomeStatsResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    tenant_id: str
    status: str
    reviewed_outcomes: int
    min_outcomes_for_stats: int
    stats: dict[str, Any] | None = None


class KBStatusResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    tenant_id: str
    chunking_strategy: str
    total_documents: int
    total_chunks: int
    chunks_by_entity_type: dict[str, int]
    pinecone_stores_chunk_text: bool = False
    storage: str = "database"
    provenance: dict[str, Any] = Field(default_factory=dict)


class KBIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(..., min_length=1, max_length=512)
    text: str = Field(..., min_length=1, max_length=200000)
    lang: Language = Language.JA
    entity_type: str = Field(default="company", min_length=1, max_length=64)
    acl_tags: list[str] = Field(default_factory=list)
    entity_ids: list[str] = Field(default_factory=list)
    valid_from: str = ""
    valid_to: str | None = None
    source_table: str = "kb_documents"
    source_pk: str = ""
    document_id: str | None = None
    chunking_strategy: str | None = None
    is_synthetic: bool = False


class KBSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=8000)
    lang: Language | None = None
    entity_type: str | None = None
    top_k: int | None = Field(default=None, ge=1, le=50)
    mode: Literal["hybrid", "dense_only", "keyword_only"] = "hybrid"


class KBEntityRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    entity_type: str = Field(..., min_length=1, max_length=64)
    label_ja: str = ""
    label_en: str = ""
    source_view: str = ""
    source_table: str = ""
    primary_key: str = "id"
    acl_tags: list[str] = Field(default_factory=list)
    attributes: list[str] = Field(default_factory=list)
    decision_fields: dict[str, Any] = Field(default_factory=dict)
    authority_role: str = ""


class KBEntitiesResponse(BaseModel):
    tenant_id: str
    role: str
    entities: list[dict[str, Any]]
    relations: list[dict[str, Any]] = Field(default_factory=list)


class KBReindexResponse(BaseModel):
    triggered_by: str
    report: dict[str, Any]


class MeResponse(BaseModel):
    tenant_id: str
    tenant_name: str
    user_id: str
    role: str
    language: str
    permissions: list[str]
    mfa_verified: bool = False
    auth_mode: Literal["oidc", "dev_stub"]


class OutcomeListResponse(BaseModel):
    tenant_id: str
    user_id: str
    items: list[OutcomeRecordResponse]


class MemoryItemResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    memory_id: str = ""
    tenant_id: str = ""
    user_id: str = ""
    team_id: str = ""
    text: str = ""
    provider: str = "local_db"
    provider_memory_id: str = ""
    source_decision_id: str = ""
    source_outcome_id: str = ""
    status: str = "active"


class MemoryListResponse(BaseModel):
    tenant_id: str
    user_id: str
    memory_mode: str
    items: list[MemoryItemResponse]
