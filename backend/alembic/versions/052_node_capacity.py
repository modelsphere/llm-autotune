"""Include capacity diagnostics for installations that already used Arena nodes."""

import sqlalchemy as sa

from alembic import op

revision = "052_node_capacity"
down_revision = "051_managed_llm_lease"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("nodes")}
    if "node_gpu_total" not in columns:
        op.add_column("nodes", sa.Column("node_gpu_total", sa.Integer()))
    if "capacity_issue" not in columns:
        op.add_column("nodes", sa.Column("capacity_issue", sa.String(32)))


def downgrade() -> None:
    # 048_machine_capacity already supplied these columns on the main path.
    pass
