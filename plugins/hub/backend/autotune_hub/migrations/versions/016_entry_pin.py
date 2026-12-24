"""Keep the Track definition in force when the entry joined the queue."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "hub_016_entry_pin"
down_revision = "hub_015_weight_node_selector"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = "baseline_submissions"
    if "benchmark_pin" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
        data = sa.JSON().with_variant(JSONB(), "postgresql")
        op.add_column(table, sa.Column("benchmark_pin", data))


def downgrade() -> None:
    op.drop_column("baseline_submissions", "benchmark_pin")
