"""Add unified machine pool columns to baseline_tracks."""

import sqlalchemy as sa
from alembic import op

revision = "hub_012"
down_revision = "hub_011"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    cols = _cols("baseline_tracks")
    if "machine_pool_id" not in cols:
        op.add_column("baseline_tracks", sa.Column("machine_pool_id", sa.Integer(), nullable=True))
        op.create_index(
            "ix_baseline_tracks_machine_pool_id", "baseline_tracks", ["machine_pool_id"]
        )
    if "pinned_machine_ids" not in cols:
        op.add_column(
            "baseline_tracks",
            sa.Column("pinned_machine_ids", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    cols = _cols("baseline_tracks")
    if "pinned_machine_ids" in cols:
        op.drop_column("baseline_tracks", "pinned_machine_ids")
    if "machine_pool_id" in cols:
        indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("baseline_tracks")}
        if "ix_baseline_tracks_machine_pool_id" in indexes:
            op.drop_index("ix_baseline_tracks_machine_pool_id", table_name="baseline_tracks")
        op.drop_column("baseline_tracks", "machine_pool_id")
