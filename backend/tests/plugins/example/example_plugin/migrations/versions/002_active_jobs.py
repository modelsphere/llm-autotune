"""Keep existing notes and distinguish old ticks from ticks with zero jobs."""

import sqlalchemy as sa
from alembic import op

revision = "example_002"
down_revision = "example_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("example_tick_notes", sa.Column("active_jobs", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("example_tick_notes", "active_jobs")
