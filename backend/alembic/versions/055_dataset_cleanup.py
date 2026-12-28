"""Track the frozen build, Setup definitions and retention independently of sampling."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "055_dataset_cleanup"
down_revision = "054_history_v1"
branch_labels = None
depends_on = None


def upgrade():
    columns = (
        sa.Column("frozen_build_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("managed_benchmarks", sa.JSON().with_variant(JSONB, "postgresql"),
                  nullable=False, server_default="[]"),
        sa.Column("cleanup_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cleanup_status", sa.String(32), nullable=False, server_default=""),
        sa.Column("cleanup_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("cleanup_retry_at", sa.DateTime(timezone=True)),
    )
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("workload_datasets")}
    for column in columns:
        if column.name not in existing:
            op.add_column("workload_datasets", column)


def downgrade():
    for name in ("cleanup_retry_at", "cleanup_error", "cleanup_status", "cleanup_attempts",
                 "managed_benchmarks", "frozen_build_id"):
        op.drop_column("workload_datasets", name)
