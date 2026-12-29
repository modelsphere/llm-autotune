"""Where each track's weights are, and an explicit baseline flag on entries.

Revision ID: hub_002
Revises: hub_001

`baseline_track_weights` records, per track and machine, whether the track's
weights path is there (node by node on a k8s machine), so entries are placed
only where it is. `is_baseline` on submissions and measurements replaces
"the name starts with baseline" as how a track's baseline is known; existing
entries named that way are marked.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "hub_002"
down_revision = "hub_001"
branch_labels = None
depends_on = None

JsonType = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    # hub_001 materializes today's models, so a database created from empty
    # already has all of this.
    if "baseline_track_weights" not in tables:
        op.create_table(
            "baseline_track_weights",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("track_id", sa.Integer(),
                      sa.ForeignKey("baseline_tracks.id", ondelete="CASCADE"), nullable=False),
            sa.Column("machine_id", sa.Integer(),
                      sa.ForeignKey("machines.id", ondelete="CASCADE"), nullable=False),
            sa.Column("model_path", sa.String(255), nullable=False, server_default=""),
            sa.Column("present", sa.Boolean(), nullable=True),
            sa.Column("nodes", JsonType, nullable=False, server_default="[]"),
            sa.Column("checked_at", sa.DateTime(timezone=True),
                      server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("track_id", "machine_id"),
        )
        op.create_index("ix_baseline_track_weights_track_id", "baseline_track_weights",
                        ["track_id"])
    for table in ("baseline_submissions", "baseline_measurements"):
        columns = {c["name"] for c in inspector.get_columns(table)}
        if "is_baseline" in columns:
            continue
        op.add_column(table, sa.Column("is_baseline", sa.Boolean(), nullable=False,
                                       server_default=sa.false()))
        op.execute(
            f"UPDATE {table} SET is_baseline = TRUE "
            "WHERE lower(ltrim(name)) LIKE 'baseline%' OR ltrim(name) LIKE '基线%'"
        )


def downgrade() -> None:
    for table in ("baseline_submissions", "baseline_measurements"):
        op.drop_column(table, "is_baseline")
    op.drop_index("ix_baseline_track_weights_track_id", table_name="baseline_track_weights")
    op.drop_table("baseline_track_weights")
