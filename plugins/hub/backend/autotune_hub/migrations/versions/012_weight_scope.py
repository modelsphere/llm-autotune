"""Bind cached weight probes to the machine selector that was checked."""

import sqlalchemy as sa
from alembic import op

revision = "hub_012"
down_revision = "hub_011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = "baseline_track_weights"
    if "node_selector" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
        # Old answers did not record which nodes were requested. Let the worker
        # recheck machines with a selector rather than guessing the old scope.
        op.add_column(table, sa.Column("node_selector", sa.String(512),
                                      nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("baseline_track_weights", "node_selector")
