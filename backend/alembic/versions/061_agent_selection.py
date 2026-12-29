"""Keep new imports out of the implicit tuning-agent selection."""

import sqlalchemy as sa

from alembic import op

revision = "061_agent_selection"
down_revision = "060_dataset_submitter"
branch_labels = None
depends_on = None


def upgrade():
    if "exclude_from_auto" not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("agent_kinds")
    }:
        op.add_column(
            "agent_kinds",
            sa.Column("exclude_from_auto", sa.Boolean(), nullable=False, server_default=sa.false()),
        )


def downgrade():
    with op.batch_alter_table("agent_kinds") as batch:
        batch.drop_column("exclude_from_auto")
