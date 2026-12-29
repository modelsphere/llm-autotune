"""Entries carry their files, their config hash and where they came from.

Revision ID: hub_007
Revises: hub_006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "hub_007"
down_revision = "hub_006"
branch_labels = None
depends_on = None

TABLES = ("baseline_submissions", "baseline_measurements")


def _json(name: str) -> sa.Column:
    return sa.Column(name, sa.JSON().with_variant(JSONB(), "postgresql"),
                     nullable=False, server_default="{}")


def upgrade():
    inspector = sa.inspect(op.get_bind())
    for table in TABLES:
        columns = {c["name"] for c in inspector.get_columns(table)}
        if "files" not in columns:
            op.add_column(table, _json("files"))
        if "source" not in columns:
            op.add_column(table, _json("source"))
        if "config_hash" not in columns:
            op.add_column(table, sa.Column("config_hash", sa.String(80), nullable=False,
                                           server_default=""))


def downgrade():
    for table in TABLES:
        for column in ("files", "source", "config_hash"):
            op.drop_column(table, column)
