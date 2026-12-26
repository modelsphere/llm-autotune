"""Coordinate metered inference across API workers."""

import sqlalchemy as sa

from alembic import op

revision = "051_managed_llm_lease"
down_revision = "050_agent_extensions"
branch_labels = None
depends_on = None


def upgrade():
    if "llm_proxy_until" not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("workspaces")
    }:
        op.add_column("workspaces", sa.Column("llm_proxy_until", sa.DateTime(timezone=True)))


def downgrade():
    with op.batch_alter_table("workspaces") as batch:
        batch.drop_column("llm_proxy_until")
