"""Retain portable, non-executable metadata separately from the Pod."""

import sqlalchemy as sa

from alembic import op

revision = "050_agent_extensions"
down_revision = "049_cluster_pool_node"
branch_labels = None
depends_on = None


def upgrade():
    if "manifest_extensions" not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("agent_kinds")
    }:
        op.add_column(
            "agent_kinds",
            sa.Column(
                "manifest_extensions",
                sa.JSON(),
                nullable=False,
                server_default="{}",
            ),
        )


def downgrade():
    with op.batch_alter_table("agent_kinds") as batch:
        batch.drop_column("manifest_extensions")
