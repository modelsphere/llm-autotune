"""Link a slot to a Core target revision and a verdict to its measurement."""

import sqlalchemy as sa
from alembic import op

revision = "arena_003_pinned_evidence"
down_revision = "arena_002_pool_node_pin"
branch_labels = None
depends_on = None

_COLUMNS = {
    "arena_track_slots": ("target_id", "target_revision"),
    "arena_runs": ("final_job_id", "final_result_id"),
}


def upgrade() -> None:
    for table, columns in _COLUMNS.items():
        for name in columns:
            op.add_column(table, sa.Column(name, sa.Integer(), nullable=True))


def downgrade() -> None:
    for table, columns in _COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for name in columns:
                batch.drop_column(name)
