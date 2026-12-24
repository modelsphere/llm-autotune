"""Separate node inventory from schedulable capacity and failed reads."""

import sqlalchemy as sa

from alembic import op

revision = "048_machine_capacity"
down_revision = "047_cluster_weights_probe_image"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("machines"):
        return  # 001 materializes the current schema on an empty database
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("machines")}
    if "node_gpu_total" not in columns:
        op.add_column("machines", sa.Column("node_gpu_total", sa.Integer(), nullable=True))
    if "capacity_issue" not in columns:
        op.add_column("machines", sa.Column("capacity_issue", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("machines", "capacity_issue")
    op.drop_column("machines", "node_gpu_total")
