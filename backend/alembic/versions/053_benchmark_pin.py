"""Separate a job's queued definition from each run's LLMBench receipt."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "053_benchmark_pin"
down_revision = "052_node_capacity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, field in (("jobs", "benchmark_pin"), ("runs", "benchmark_receipt")):
        if field not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
            op.add_column(table, sa.Column(field, sa.JSON().with_variant(JSONB(), "postgresql")))


def downgrade() -> None:
    op.drop_column("runs", "benchmark_receipt")
    op.drop_column("jobs", "benchmark_pin")
