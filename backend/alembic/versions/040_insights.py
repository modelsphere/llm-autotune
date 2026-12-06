"""Insights, the message thread, events and pause.

`workspace_results.declared_at`: when it was last declared best or final
(how long ago the best moved). `engine_vocabularies.directions`: the
directions an agent gave the image's flags the rules do not know.
`workspace_messages` gains what a written message carries (text, reply,
open/answered). `events.workspace_id`: a workspace's own events.
`workspaces.paused_at` and `run_minutes`: pause gives the cards back and
stops the clock.

Revision ID: 040_insights
Revises: 039_deployments
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "040_insights"
down_revision = "039_deployments"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "declared_at" not in _columns("workspace_results"):
        op.add_column("workspace_results",
                      sa.Column("declared_at", sa.DateTime(timezone=True), nullable=True))
    if "directions" not in _columns("engine_vocabularies"):
        op.add_column("engine_vocabularies",
                      sa.Column("directions", JSON, nullable=False, server_default="{}"))
    messages = _columns("workspace_messages")
    for column in (
        sa.Column("text", sa.Text(), nullable=False, server_default=""),
        sa.Column("in_reply_to", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default=""),
        sa.Column("annotations", JSON, nullable=False, server_default="{}"),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
    ):
        if column.name not in messages:
            op.add_column("workspace_messages", column)
    if "workspace_id" not in _columns("events"):
        op.add_column("events", sa.Column("workspace_id", sa.Integer(),
                                          sa.ForeignKey("workspaces.id"), nullable=True))
        op.create_index("ix_events_workspace_id", "events", ["workspace_id"])
    workspaces = _columns("workspaces")
    if "paused_at" not in workspaces:
        op.add_column("workspaces", sa.Column("paused_at", sa.DateTime(timezone=True),
                                              nullable=True))
    if "run_minutes" not in workspaces:
        op.add_column("workspaces", sa.Column("run_minutes", sa.Float(), nullable=False,
                                              server_default="0"))


def downgrade() -> None:
    op.drop_column("workspaces", "run_minutes")
    op.drop_column("workspaces", "paused_at")
    op.drop_index("ix_events_workspace_id", "events")
    op.drop_column("events", "workspace_id")
    for column in ("idempotency_key", "annotations", "status", "in_reply_to", "text"):
        op.drop_column("workspace_messages", column)
    op.drop_column("engine_vocabularies", "directions")
    op.drop_column("workspace_results", "declared_at")
