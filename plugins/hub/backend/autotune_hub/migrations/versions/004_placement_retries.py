"""An entry counts the times it went back to the queue unplaced.

Revision ID: hub_004
Revises: hub_003

`placement_retries` on submissions: a run that could not be placed on the
nodes its entry was limited to sends the entry back to the queue once, after
the weights are checked again, rather than failing it on an answer that had
gone stale.
"""

import sqlalchemy as sa
from alembic import op

revision = "hub_004"
down_revision = "hub_003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # hub_001 materializes today's models, so a database created from empty
    # already has it.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("baseline_submissions")}
    if "placement_retries" not in columns:
        op.add_column("baseline_submissions", sa.Column(
            "placement_retries", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("baseline_submissions", "placement_retries")
