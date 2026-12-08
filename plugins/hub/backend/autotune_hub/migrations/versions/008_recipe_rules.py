"""Recipe rules live in the database, edited from the Hub.

Revision ID: hub_008
Revises: hub_007

`baseline_recipe_rules` holds what a Hub recipe may not say (see
autotune_hub/recipe_rules.py). Seeded with the starter rules; the seed only
adds names the table does not have, so it never overwrites a rule already
edited in the Hub.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from autotune_hub.recipe_rules import seed_rows

revision = "hub_008"
down_revision = "hub_007"
branch_labels = None
depends_on = None

TABLE = "baseline_recipe_rules"


def _json(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.JSON().with_variant(JSONB(), "postgresql"), **kw)


def upgrade() -> None:
    bind = op.get_bind()
    # hub_001 materializes today's models, so a database created from empty
    # already has the table — but not the seed.
    if not sa.inspect(bind).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("name", sa.String(63), primary_key=True),
            sa.Column("path", sa.String(255), nullable=False),
            sa.Column("match", sa.String(16), nullable=False, server_default="equals"),
            _json("value", nullable=True),
            _json("topologies", nullable=False, server_default="[]"),
            sa.Column("severity", sa.String(16), nullable=False, server_default="block"),
            sa.Column("reason", sa.Text(), nullable=False, server_default=""),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("updated_by_user_id", sa.Integer(),
                      sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    table = sa.table(
        TABLE,
        sa.column("name", sa.String), sa.column("path", sa.String),
        sa.column("match", sa.String), sa.column("value", sa.JSON),
        sa.column("topologies", sa.JSON), sa.column("severity", sa.String),
        sa.column("reason", sa.Text), sa.column("enabled", sa.Boolean),
    )
    have = {r[0] for r in bind.execute(sa.select(table.c.name))}
    rows = [row for row in seed_rows() if row["name"] not in have]
    if rows:
        op.bulk_insert(table, rows)


def downgrade() -> None:
    op.drop_table(TABLE)
