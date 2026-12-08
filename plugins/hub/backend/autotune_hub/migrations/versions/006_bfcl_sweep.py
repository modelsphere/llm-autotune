"""Freeze submission-level BFCL scan plans and seed BFCL track templates.

Revision ID: hub_006
Revises: hub_005
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from autotune_hub.templates import seed_templates

revision = "hub_006"
down_revision = "hub_005"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in ("baseline_submissions", "baseline_measurements"):
        columns = {c["name"] for c in inspector.get_columns(table)}
        if "bfcl_sweep" not in columns:
            op.add_column(table, sa.Column(
                "bfcl_sweep", sa.JSON().with_variant(JSONB(), "postgresql"),
                nullable=False, server_default="{}"))
    if inspector.has_table("baseline_track_templates"):
        table = sa.table(
            "baseline_track_templates",
            sa.column("name", sa.String), sa.column("yaml", sa.Text),
            sa.column("listed", sa.Boolean), sa.column("is_default", sa.Boolean),
        )
        have = {r[0] for r in bind.execute(sa.select(table.c.name))}
        has_default = bool(bind.execute(
            sa.select(table.c.name).where(table.c.is_default == sa.true())).first())
        rows = [
            {**row, "is_default": row["is_default"] and not has_default}
            for row in seed_templates() if row["name"] not in have
        ]
        if rows:
            op.bulk_insert(table, rows)


def downgrade():
    for table in ("baseline_submissions", "baseline_measurements"):
        op.drop_column(table, "bfcl_sweep")
