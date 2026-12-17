"""Server default for decision_run_metrics.started_at (Step 11 smoke fix).

Migration 0002 created the column NOT NULL without the ``func.now()``
server default the ORM declares, so the first decision create against a
migration-built database failed with an integrity error. The ORM also
now carries a Python-side default; this migration aligns the schema.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_metrics_started_at_default"
down_revision = "0007_memory_observability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("decision_run_metrics") as batch:
        batch.alter_column(
            "started_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=False,
            server_default=sa.func.now(),
        )


def downgrade() -> None:
    with op.batch_alter_table("decision_run_metrics") as batch:
        batch.alter_column(
            "started_at",
            existing_type=sa.DateTime(timezone=True),
            existing_nullable=False,
            server_default=None,
        )
