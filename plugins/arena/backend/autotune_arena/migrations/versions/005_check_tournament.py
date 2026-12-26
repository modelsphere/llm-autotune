"""Remember the tournament selected for queued and historical agent checks."""

import sqlalchemy as sa
from alembic import op

revision = "arena_005_check_tournament"
down_revision = "arena_004_scoring_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("arena_agent_checks", sa.Column("tournament_slug", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("arena_agent_checks") as batch:
        batch.drop_column("tournament_slug")
