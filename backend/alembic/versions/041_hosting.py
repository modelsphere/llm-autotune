"""Agent hosting: a hosted kind's pod, and a workspace's agent pod.

`agent_kinds.pod`: the containers a hosted kind runs. `workspaces.hosting`:
what the worker last did and saw of the workspace's agent pod;
`workspaces.pod_applied`: whether it is applied.

Revision ID: 041_hosting
Revises: 040_insights
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "041_hosting"
down_revision = "040_insights"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "pod" not in _columns("agent_kinds"):
        op.add_column("agent_kinds", sa.Column("pod", JSON, nullable=False, server_default="{}"))
    workspaces = _columns("workspaces")
    if "hosting" not in workspaces:
        op.add_column("workspaces", sa.Column("hosting", JSON, nullable=False,
                                              server_default="{}"))
    if "pod_applied" not in workspaces:
        op.add_column("workspaces", sa.Column("pod_applied", sa.Boolean(), nullable=False,
                                              server_default=sa.false()))
        op.create_index("ix_workspaces_pod_applied", "workspaces", ["pod_applied"])


def downgrade() -> None:
    op.drop_index("ix_workspaces_pod_applied", "workspaces")
    op.drop_column("workspaces", "pod_applied")
    op.drop_column("workspaces", "hosting")
    op.drop_column("agent_kinds", "pod")
