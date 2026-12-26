"""Normalize legacy metric evidence without touching published judgements or snapshots."""

from alembic import op
from app.evaluation.history_v1 import backfill as backfill_history_v1

revision = "054_history_v1"
down_revision = "053_benchmark_pin"
branch_labels = None
depends_on = None


def upgrade():
    backfill_history_v1(op, "results")


def downgrade():
    op.drop_column("results", "historical_evidence")
