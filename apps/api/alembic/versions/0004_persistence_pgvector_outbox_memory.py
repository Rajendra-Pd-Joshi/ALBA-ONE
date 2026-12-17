"""Step 3 persistence: pgvector, record snapshots, outbox/idempotency/memory/checkpoints.

Revision ID: 0004_persistence
Revises: 0003_redteam_runs_and_results

PostgreSQL: creates the ``vector`` extension and a native ``vector`` embedding
column on kb_chunks. SQLite (local/test): embedding is JSON; same ORM type
(``db.base.EmbeddingVector``) resolves per dialect.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_persistence"
down_revision: str | None = "0003_redteam_runs_and_results"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _audit_columns() -> list[sa.Column[object]]:
    return [
        sa.Column("tenant_id", sa.String(128), nullable=False, index=True),
        sa.Column("lang", sa.String(8), nullable=False, server_default="ja"),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    is_postgres = bind.dialect.name == "postgresql"
    if is_postgres:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # decisions: workflow state + full record snapshot
    op.add_column(
        "decisions",
        sa.Column("state", sa.String(48), nullable=False, server_default="awaiting_approval"),
    )
    op.create_index("ix_decisions_state", "decisions", ["state"])
    op.add_column(
        "decisions", sa.Column("version", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column(
        "decisions",
        sa.Column("evidence_loops_used", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("decisions", sa.Column("record_json", sa.JSON(), nullable=True))
    op.add_column(
        "decisions",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    # approvals: full append-only event fields
    for _name, col in (
        ("approver_role", sa.Column("approver_role", sa.String(64), server_default="")),
        ("questions", sa.Column("questions", sa.JSON())),
        (
            "diverged_from_recommendation",
            sa.Column(
                "diverged_from_recommendation",
                sa.Boolean(),
                server_default=sa.text("false"),
            ),
        ),
        ("recommendation_id", sa.Column("recommendation_id", sa.String(128), server_default="")),
        (
            "recommendation_hash",
            sa.Column("recommendation_hash", sa.String(128), server_default=""),
        ),
        ("expected_version", sa.Column("expected_version", sa.Integer(), server_default="0")),
        ("ledger_snapshot_id", sa.Column("ledger_snapshot_id", sa.String(128), server_default="")),
        ("gates_applied", sa.Column("gates_applied", sa.JSON())),
        ("event_json", sa.Column("event_json", sa.JSON())),
    ):
        op.add_column("approvals", col)

    # outcomes: lesson link + snapshot
    op.add_column("outcomes", sa.Column("lesson_id", sa.String(128), nullable=True, index=True))
    op.add_column("outcomes", sa.Column("record_json", sa.JSON(), nullable=True))

    # kb_chunks: entity type, embedding (pgvector/JSON), metadata
    op.add_column(
        "kb_chunks",
        sa.Column("entity_type", sa.String(64), nullable=False, server_default="", index=True),
    )
    if is_postgres:
        op.execute("ALTER TABLE kb_chunks ADD COLUMN embedding vector")
    else:
        op.add_column("kb_chunks", sa.Column("embedding", sa.JSON(), nullable=True))
    op.add_column("kb_chunks", sa.Column("metadata_json", sa.JSON(), nullable=True))

    op.create_table(
        "lessons",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "outcome_id", sa.String(128), sa.ForeignKey("outcomes.id"), nullable=False, index=True
        ),
        sa.Column(
            "decision_id",
            sa.String(128),
            sa.ForeignKey("decisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("topic_key", sa.String(255), nullable=False, index=True),
        sa.Column("lesson_type", sa.String(64), nullable=False),
        sa.Column("statement_ja", sa.Text(), nullable=False),
        sa.Column("statement_en", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(48),
            nullable=False,
            server_default="pending_steward_review",
            index=True,
        ),
        sa.Column("reviewer_id", sa.String(128), nullable=False),
        sa.Column("approved_by_steward_id", sa.String(128), nullable=True),
        sa.Column("superseded_by", sa.String(128), nullable=True),
        sa.Column("evidence_grade", sa.String(32), nullable=False, server_default="single_outcome"),
        sa.Column("corroborated_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("record_json", sa.JSON(), nullable=True),
        *_audit_columns(),
    )
    op.create_table(
        "decision_outbox",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column(
            "decision_id",
            sa.String(128),
            sa.ForeignKey("decisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "approval_id",
            sa.String(128),
            sa.ForeignKey("approvals.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("target_state", sa.String(48), nullable=False),
        sa.Column("resume_payload", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending", index=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        *_audit_columns(),
    )
    op.create_table(
        "idempotency_keys",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("decision_id", sa.String(128), nullable=False, index=True),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=True),
        sa.Column("response_json", sa.JSON(), nullable=True),
        *_audit_columns(),
        sa.UniqueConstraint(
            "tenant_id", "decision_id", "idempotency_key", name="uq_idempotency_scope"
        ),
    )
    op.create_table(
        "memory_items",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False, index=True),
        sa.Column("team_id", sa.String(128), nullable=True),
        sa.Column("memory_type", sa.String(64), nullable=False, index=True),
        sa.Column("topic_key", sa.String(255), nullable=False, index=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("approval_id", sa.String(128), nullable=True),
        sa.Column("user_confirmed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("superseded_by", sa.String(128), nullable=True),
        sa.Column("expires_at_epoch", sa.Float(), nullable=False, server_default="0"),
        sa.Column("record_json", sa.JSON(), nullable=True),
        *_audit_columns(),
    )
    op.create_table(
        "decision_checkpoints",
        sa.Column("thread_id", sa.String(128), primary_key=True),
        sa.Column(
            "decision_id",
            sa.String(128),
            sa.ForeignKey("decisions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("approval_id", sa.String(128), nullable=True),
        sa.Column("action", sa.String(64), nullable=True),
        sa.Column("checkpoint_json", sa.JSON(), nullable=True),
        sa.Column("resumed_at", sa.DateTime(timezone=True), nullable=True),
        *_audit_columns(),
    )


def downgrade() -> None:
    op.drop_table("decision_checkpoints")
    op.drop_table("memory_items")
    op.drop_table("idempotency_keys")
    op.drop_table("decision_outbox")
    op.drop_table("lessons")
    op.drop_column("kb_chunks", "metadata_json")
    op.drop_column("kb_chunks", "embedding")
    op.drop_column("kb_chunks", "entity_type")
    op.drop_column("outcomes", "record_json")
    op.drop_column("outcomes", "lesson_id")
    for name in (
        "event_json",
        "gates_applied",
        "ledger_snapshot_id",
        "expected_version",
        "recommendation_hash",
        "recommendation_id",
        "diverged_from_recommendation",
        "questions",
        "approver_role",
    ):
        op.drop_column("approvals", name)
    op.drop_column("decisions", "updated_at")
    op.drop_column("decisions", "record_json")
    op.drop_column("decisions", "evidence_loops_used")
    op.drop_column("decisions", "version")
    op.drop_index("ix_decisions_state", table_name="decisions")
    op.drop_column("decisions", "state")
