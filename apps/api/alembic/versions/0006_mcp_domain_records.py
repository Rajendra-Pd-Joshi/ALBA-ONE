"""Step 7 MCP domain records + DBA-approved read-only views.

Revision ID: 0006_mcp_domain
Revises: 0005_retrieval_kb
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_mcp_domain"
down_revision: str | None = "0005_retrieval_kb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VIEWS = {
    "v_kb_companies": (
        "SELECT tenant_id, entity_type AS source_pk, label_ja, label_en, "
        "authority_role, is_synthetic FROM ontology_entities"
    ),
    "v_kb_delivery_routes": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'delivery_routes'"
    ),
    "v_kb_vessels_berths": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'vessel_berths'"
    ),
    "v_kb_staff_shifts": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'staff_shifts'"
    ),
    "v_kb_ml_model_releases": (
        "SELECT tenant_id, record_key AS source_pk, payload_json, is_synthetic "
        "FROM mcp_domain_records WHERE domain = 'model_versions'"
    ),
}


def upgrade() -> None:
    op.create_table(
        "mcp_domain_records",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False, index=True),
        sa.Column("lang", sa.String(8), nullable=False, server_default="ja"),
        sa.Column("is_synthetic", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("domain", sa.String(64), nullable=False, index=True),
        sa.Column("record_key", sa.String(255), nullable=False, index=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(128), nullable=False, server_default=""),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "domain", "record_key", name="uq_mcp_domain_record_key"),
    )
    for name, query in _VIEWS.items():
        op.execute(f"CREATE VIEW {name} AS {query}")


def downgrade() -> None:
    for name in _VIEWS:
        op.execute(f"DROP VIEW IF EXISTS {name}")
    op.drop_table("mcp_domain_records")
