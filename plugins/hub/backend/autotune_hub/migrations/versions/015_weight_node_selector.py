"""Restore the probe scope for early Arena databases already past hub_012."""

import sqlalchemy as sa
from alembic import op

revision = "hub_015_weight_node_selector"
down_revision = "hub_014_track_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Early Arena installs used hub_012 for pools. A database already stamped
    # hub_013 or hub_014 will never run the corrected weight-scope migration.
    table = "baseline_track_weights"
    if "node_selector" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
        op.add_column(
            table, sa.Column("node_selector", sa.String(512), nullable=False, server_default="")
        )


def downgrade() -> None:
    # The regular hub_012 path already owns the column and its cached values.
    pass
