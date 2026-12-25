"""Existing tournaments retain v1 until an admin confirms a ranking diff."""

import sqlalchemy as sa
from alembic import op
from app.plugin_api import JsonType

revision = "arena_008_scoring_versions"
down_revision = "arena_007_track_identity"
branch_labels = None
depends_on = None

TABLE = "arena_tournaments"


def upgrade():
    op.add_column(
        TABLE, sa.Column("scoring_version", sa.Integer(), nullable=False, server_default="1")
    )
    op.add_column(
        TABLE, sa.Column("scoring_history", JsonType, nullable=False, server_default="[]")
    )
    with op.batch_alter_table(TABLE) as batch:
        batch.alter_column("scoring_version", existing_type=sa.Integer(), server_default="2")


def downgrade():
    t = sa.table(TABLE, sa.column("scoring_version"))
    if op.get_bind().scalar(
        sa.select(sa.func.count()).select_from(t).where(t.c.scoring_version > 1)
    ):
        raise RuntimeError("Restore a matching backup to preserve versioned standings")
    op.drop_column(TABLE, "scoring_history")
    op.drop_column(TABLE, "scoring_version")
