"""SQLAlchemy 2.0 ORM models for the 12 core ALBA ONE tables.

Core tables (Step 1 audit) plus Step 3 persistence tables
(lessons, decision_outbox, idempotency_keys, memory_items,
decision_checkpoints):

1. tenants
2. users
3. decisions
4. hypotheses
5. tool_calls
6. approvals
7. outcomes
8. guardrail_events
9. llm_calls
10. kb_documents
11. kb_chunks
12. eval_runs
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from alba_one.db.base import Base, EmbeddingVector, TenantScopedMixin


class TenantORM(Base):
    """Organization tenant registered in ALBA ONE (`tenants`)."""

    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name_ja: Mapped[str] = mapped_column(String(255), nullable=False)
    name_en: Mapped[str] = mapped_column(String(255), nullable=False)
    isms_enforced: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )


class UserORM(Base, TenantScopedMixin):
    """User account scoped to a tenant (`users`)."""

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    display_name_ja: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name_en: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="analyst")
    department: Mapped[str] = mapped_column(String(128), nullable=False, default="operations")
    permissions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)


class DecisionORM(Base, TenantScopedMixin):
    """Decision session linking query, recommendation, and current status (`decisions`)."""

    __tablename__ = "decisions"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.id"), nullable=False)
    workflow_domain: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    query_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending_approval", nullable=False)
    verdict: Mapped[str | None] = mapped_column(String(32), nullable=True)
    options_compared: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    conditions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    risks: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    cited_hypothesis_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    context_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # Step 3: authoritative workflow state + full record snapshot. Normalized
    # columns above stay queryable; record_json round-trips the exact API
    # record (recommendation, stored calculators, due dates) across restarts.
    state: Mapped[str] = mapped_column(
        String(48), default="awaiting_approval", index=True, nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    evidence_loops_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    record_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class HypothesisORM(Base, TenantScopedMixin):
    """Generated hypothesis with evidence citations and confidence breakdown (`hypotheses`)."""

    __tablename__ = "hypotheses"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=False
    )
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    stance: Mapped[str] = mapped_column(String(32), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    assumptions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    risks: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    confidence_score: Mapped[float] = mapped_column(Float, nullable=False)
    confidence_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class ToolCallORM(Base, TenantScopedMixin):
    """MCP tool invocation audit log (`tool_calls`)."""

    __tablename__ = "tool_calls"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=True
    )
    mcp_server: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    arguments_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    result_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    side_effecting: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)


class ApprovalORM(Base, TenantScopedMixin):
    """Human-in-the-loop approval or rejection record (`approvals`)."""

    __tablename__ = "approvals"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=False
    )
    approver_id: Mapped[str] = mapped_column(String(128), ForeignKey("users.id"), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    edited_conditions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    approver_role: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    questions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    diverged_from_recommendation: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    recommendation_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    recommendation_hash: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    expected_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ledger_snapshot_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    gates_applied: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    event_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class OutcomeORM(Base, TenantScopedMixin):
    """Outcome review record linking decision to measured business impact (`outcomes`)."""

    __tablename__ = "outcomes"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=False
    )
    measured_result: Mapped[str] = mapped_column(Text, nullable=False)
    variance_reason: Mapped[str] = mapped_column(Text, nullable=False)
    reviewed_by: Mapped[str] = mapped_column(String(128), ForeignKey("users.id"), nullable=False)
    writeback_chunk_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lesson_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    record_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class GuardrailEventORM(Base, TenantScopedMixin):
    """Guardrail enforcement log across all 7 layers (`guardrail_events`)."""

    __tablename__ = "guardrail_events"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=True
    )
    layer: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    action: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    policy: Mapped[str] = mapped_column(String(128), nullable=False)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class LLMCallORM(Base, TenantScopedMixin):
    """Telemetry record for every LLM invocation (`llm_calls`)."""

    __tablename__ = "llm_calls"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=True
    )
    model: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    task: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class KBDocumentORM(Base, TenantScopedMixin):
    """Source document or operational table record in the knowledge base (`kb_documents`)."""

    __tablename__ = "kb_documents"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    pillar: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source_table: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    entity_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    acl_tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # Step 6 ingestion fields (entity_type mirrors pillar for new writes).
    entity_type: Mapped[str] = mapped_column(String(64), default="", index=True, nullable=False)
    source_pk: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    valid_from: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    valid_to: Mapped[str | None] = mapped_column(String(64), nullable=True)
    chunking_strategy: Mapped[str] = mapped_column(
        String(64), default="parent_child", nullable=False
    )
    embedding_model: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    embedding_mode: Mapped[str] = mapped_column(String(16), default="fake", nullable=False)


class KBChunkORM(Base, TenantScopedMixin):
    """Indexed text chunk for hybrid Postgres FTS + Pinecone retrieval (`kb_chunks`)."""

    __tablename__ = "kb_chunks"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("kb_documents.id"), index=True, nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    tokenized_text: Mapped[str] = mapped_column(
        Text, default="", nullable=False, doc="Space-delimited Sudachi/MeCab tokens for JP FTS"
    )
    source_table: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    entity_ids: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    acl_tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    pinecone_vector_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    entity_type: Mapped[str] = mapped_column(String(64), default="", index=True, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(EmbeddingVector, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    valid_from: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    valid_to: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_chunk_id: Mapped[str | None] = mapped_column(String(128), nullable=True)


class EvalRunORM(Base, TenantScopedMixin):
    """Execution record of a DeepEval / GEval benchmark run (`eval_runs`)."""

    __tablename__ = "eval_runs"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    eval_name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    dataset_path: Mapped[str] = mapped_column(String(255), nullable=False)
    judge_model: Mapped[str] = mapped_column(String(128), nullable=False)
    main_model: Mapped[str] = mapped_column(String(128), nullable=False)
    allow_draft: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    metrics_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class LessonORM(Base, TenantScopedMixin):
    """Proposed/active decision lesson from outcome write-back (`lessons`)."""

    __tablename__ = "lessons"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    outcome_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("outcomes.id"), index=True, nullable=False
    )
    decision_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=False
    )
    topic_key: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    lesson_type: Mapped[str] = mapped_column(String(64), nullable=False)
    statement_ja: Mapped[str] = mapped_column(Text, nullable=False)
    statement_en: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(48), default="pending_steward_review", index=True, nullable=False
    )
    reviewer_id: Mapped[str] = mapped_column(String(128), nullable=False)
    approved_by_steward_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    evidence_grade: Mapped[str] = mapped_column(
        String(32), default="single_outcome", nullable=False
    )
    corroborated_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    record_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class OutboxORM(Base, TenantScopedMixin):
    """Transactional outbox row scheduling a checkpoint resume (`decision_outbox`)."""

    __tablename__ = "decision_outbox"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=False
    )
    approval_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("approvals.id"), index=True, nullable=False
    )
    target_state: Mapped[str] = mapped_column(String(48), nullable=False)
    resume_payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class IdempotencyORM(Base, TenantScopedMixin):
    """Stored approval response per Idempotency-Key (`idempotency_keys`)."""

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "decision_id", "idempotency_key", name="uq_idempotency_scope"
        ),
    )

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    response_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class MemoryItemORM(Base, TenantScopedMixin):
    """Long-term memory item (`memory_items`); Step 8 DB store + Mem0 provenance."""

    __tablename__ = "memory_items"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    team_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    memory_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    topic_key: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    approval_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    user_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    superseded_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at_epoch: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Step 8 provenance: which decision/outcome produced this memory and
    # which provider (local_db | mem0_oss | mem0_cloud | in_memory) holds it.
    source_decision_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    source_outcome_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    provider: Mapped[str] = mapped_column(String(32), default="local_db", nullable=False)
    provider_memory_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at_epoch: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    record_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class DecisionCheckpointORM(Base, TenantScopedMixin):
    """Durable HITL resume checkpoint per decision thread (`decision_checkpoints`).

    Step 4 replaces the resume mechanics with the LangGraph AsyncPostgresSaver
    tables; this table is the Step 3 durable record that a thread was resumed
    for a given approval (idempotent across restarts).
    """

    __tablename__ = "decision_checkpoints"

    thread_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    decision_id: Mapped[str] = mapped_column(
        String(128), ForeignKey("decisions.id"), index=True, nullable=False
    )
    approval_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    action: Mapped[str | None] = mapped_column(String(64), nullable=True)
    checkpoint_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OntologyEntityORM(Base, TenantScopedMixin):
    """Business-meaning entity definition (`ontology_entities`, Step 6).

    Companies/products/equipment/vessels/routes/staff/model releases with
    relationships, authority (ACL tags + owner role) and decision fields.
    Tenant-scoped; demo seed is labelled ``is_synthetic``.
    """

    __tablename__ = "ontology_entities"
    __table_args__ = (UniqueConstraint("tenant_id", "entity_type", name="uq_ontology_entity_type"),)

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    label_ja: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    label_en: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    source_view: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    source_table: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    primary_key: Mapped[str] = mapped_column(String(128), default="id", nullable=False)
    acl_tags: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    attributes: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    decision_fields: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    authority_role: Mapped[str] = mapped_column(String(64), default="", nullable=False)


class OntologyRelationORM(Base, TenantScopedMixin):
    """Relationship between ontology entities (`ontology_relations`, Step 6)."""

    __tablename__ = "ontology_relations"
    __table_args__ = (UniqueConstraint("tenant_id", "name", name="uq_ontology_relation_name"),)

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    from_entity: Mapped[str] = mapped_column(String(64), nullable=False)
    to_entity: Mapped[str] = mapped_column(String(64), nullable=False)
    join_condition: Mapped[str] = mapped_column(Text, default="", nullable=False)
    description_ja: Mapped[str] = mapped_column(Text, default="", nullable=False)
    description_en: Mapped[str] = mapped_column(Text, default="", nullable=False)


class MCPDomainRecordORM(Base, TenantScopedMixin):
    """Persisted domain record backing MCP domain servers (Step 7).

    One tenant-scoped table with a ``domain`` discriminator
    (department_metrics, benchmark_results, experiments, model_versions,
    delivery_routes, staff_shifts, vessel_berths, deployment_status).
    Real company data replaces the labelled synthetic seed rows; payload
    shape is per-domain and validated by the MCP handlers.
    """

    __tablename__ = "mcp_domain_records"
    __table_args__ = (
        UniqueConstraint("tenant_id", "domain", "record_key", name="uq_mcp_domain_record_key"),
    )

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    domain: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    record_key: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    source: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SpanORM(Base):
    """Unified observability span (`spans`, migration 0002 + Step 8 attributes).

    No TenantScopedMixin: the 0002 table has its own column set (lang, no
    is_synthetic/created_at); tenant isolation is by explicit tenant_id
    filter in repositories. Raw prompt/output text is never stored unless
    TRACE_CAPTURE_CONTENT (forbidden in prod) — hashes/bytes by default.
    """

    __tablename__ = "spans"

    span_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    parent_span_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    decision_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    phase_step: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    model_or_tool: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    guardrail_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model_config_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tool_def_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    app_version: Mapped[str] = mapped_column(String(32), nullable=False)
    lang: Mapped[str] = mapped_column(String(8), nullable=False)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_estimated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False)
    ttfb_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(24), index=True, nullable=False)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cost_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    price_table_version: Mapped[str] = mapped_column(String(32), nullable=False)
    cost_estimated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    prompt_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    prompt_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    output_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    captured_prompt_redacted: Mapped[str | None] = mapped_column(Text, nullable=True)
    captured_output_redacted: Mapped[str | None] = mapped_column(Text, nullable=True)
    attributes_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        index=True,
        nullable=False,
    )


class DecisionRunMetricsORM(Base):
    """Aggregated per-decision-run metrics (`decision_run_metrics`, 0002)."""

    __tablename__ = "decision_run_metrics"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    total_latency_ms: Mapped[float] = mapped_column(Float, nullable=False)
    per_stage_latency_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_cost_jpy: Mapped[float | None] = mapped_column(Float, nullable=True)
    unpriced_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tool_call_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    guardrail_event_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cache_hit_ratio: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    budget_exhausted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
        nullable=False,
    )
