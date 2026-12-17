"""Step 6 retrieval/KB: ingestion fields, chunk validity, ontology tables.

Revision ID: 0005_retrieval_kb
Revises: 0004_persistence

PostgreSQL: also ensures the pgvector extension exists (dense cosine search
runs over kb_chunks.embedding). SQLite local/test auto-creates from models.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_retrieval_kb"
down_revision: str | None = "0004_persistence"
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
    if bind.dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    for name, type_, default in (
        ("entity_type", sa.String(64), ""),
        ("source_pk", sa.String(255), ""),
        ("valid_from", sa.String(64), ""),
        ("chunking_strategy", sa.String(64), "parent_child"),
        ("embedding_model", sa.String(255), ""),
        ("embedding_mode", sa.String(16), "fake"),
    ):
        op.add_column(
            "kb_documents",
            sa.Column(name, type_, nullable=False, server_default=default),
        )
    op.add_column("kb_documents", sa.Column("valid_to", sa.String(64), nullable=True))
    op.create_index("ix_kb_documents_entity_type", "kb_documents", ["entity_type"])

    op.add_column(
        "kb_chunks", sa.Column("valid_from", sa.String(64), nullable=False, server_default="")
    )
    op.add_column("kb_chunks", sa.Column("valid_to", sa.String(64), nullable=True))
    op.add_column("kb_chunks", sa.Column("parent_chunk_id", sa.String(128), nullable=True))

    op.create_table(
        "ontology_entities",
        sa.Column("id", sa.String(255), primary_key=True),
        *_audit_columns(),
        sa.Column("entity_type", sa.String(64), nullable=False, index=True),
        sa.Column("label_ja", sa.String(255), nullable=False, server_default=""),
        sa.Column("label_en", sa.String(255), nullable=False, server_default=""),
        sa.Column("source_view", sa.String(128), nullable=False, server_default=""),
        sa.Column("source_table", sa.String(128), nullable=False, server_default=""),
        sa.Column("primary_key", sa.String(128), nullable=False, server_default="id"),
        sa.Column("acl_tags", sa.JSON(), nullable=False),
        sa.Column("attributes", sa.JSON(), nullable=False),
        sa.Column("decision_fields", sa.JSON(), nullable=False),
        sa.Column("authority_role", sa.String(64), nullable=False, server_default=""),
        sa.UniqueConstraint("tenant_id", "entity_type", name="uq_ontology_entity_type"),
    )
    op.create_table(
        "ontology_relations",
        sa.Column("id", sa.String(255), primary_key=True),
        *_audit_columns(),
        sa.Column("name", sa.String(128), nullable=False, index=True),
        sa.Column("from_entity", sa.String(64), nullable=False),
        sa.Column("to_entity", sa.String(64), nullable=False),
        sa.Column("join_condition", sa.Text(), nullable=False, server_default=""),
        sa.Column("description_ja", sa.Text(), nullable=False, server_default=""),
        sa.Column("description_en", sa.Text(), nullable=False, server_default=""),
        sa.UniqueConstraint("tenant_id", "name", name="uq_ontology_relation_name"),
    )


def downgrade() -> None:
    op.drop_table("ontology_relations")
    op.drop_table("ontology_entities")
    op.drop_column("kb_chunks", "parent_chunk_id")
    op.drop_column("kb_chunks", "valid_to")
    op.drop_column("kb_chunks", "valid_from")
    op.drop_index("ix_kb_documents_entity_type", table_name="kb_documents")
    for name in (
        "valid_to",
        "embedding_mode",
        "embedding_model",
        "chunking_strategy",
        "valid_from",
        "source_pk",
        "entity_type",
    ):
        op.drop_column("kb_documents", name)
