"""Step 8: memory provenance columns + span attributes/capture columns.

Revision ID: 0007_memory_observability
Revises: 0006_mcp_domain_records
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_memory_observability"
down_revision = "0006_mcp_domain"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("memory_items", sa.Column("source_decision_id", sa.String(128), nullable=True))
    op.add_column("memory_items", sa.Column("source_outcome_id", sa.String(128), nullable=True))
    op.add_column(
        "memory_items",
        sa.Column("provider", sa.String(32), nullable=False, server_default="local_db"),
    )
    op.add_column("memory_items", sa.Column("provider_memory_id", sa.String(255), nullable=True))
    op.add_column(
        "memory_items",
        sa.Column("created_at_epoch", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("ix_memory_items_source_decision", "memory_items", ["source_decision_id"])
    op.create_index("ix_memory_items_source_outcome", "memory_items", ["source_outcome_id"])
    # spans table itself comes from 0002; Step 8 adds scrubbed attributes and
    # optional redacted capture (TRACE_CAPTURE_CONTENT, forbidden in prod).
    op.add_column("spans", sa.Column("captured_prompt_redacted", sa.Text(), nullable=True))
    op.add_column("spans", sa.Column("captured_output_redacted", sa.Text(), nullable=True))
    op.add_column(
        "spans",
        sa.Column("attributes_json", sa.JSON(), nullable=False, server_default="{}"),
    )
    op.create_index("ix_spans_trace_id", "spans", ["trace_id"])
    op.create_index("ix_spans_tenant_status", "spans", ["tenant_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_spans_tenant_status", table_name="spans")
    op.drop_index("ix_spans_trace_id", table_name="spans")
    op.drop_column("spans", "attributes_json")
    op.drop_column("spans", "captured_output_redacted")
    op.drop_column("spans", "captured_prompt_redacted")
    op.drop_index("ix_memory_items_source_outcome", table_name="memory_items")
    op.drop_index("ix_memory_items_source_decision", table_name="memory_items")
    op.drop_column("memory_items", "created_at_epoch")
    op.drop_column("memory_items", "provider_memory_id")
    op.drop_column("memory_items", "provider")
    op.drop_column("memory_items", "source_outcome_id")
    op.drop_column("memory_items", "source_decision_id")
