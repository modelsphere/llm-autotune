"""Make custom images opt-in for each track."""

import sqlalchemy as sa
from alembic import op

revision = "hub_011"
down_revision = "hub_010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("baseline_tracks")
    if not any(c["name"] == "allow_custom_image" for c in columns):
        op.add_column(
            "baseline_tracks",
            sa.Column(
                "allow_custom_image",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )


def downgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("baseline_tracks")
    if any(c["name"] == "allow_custom_image" for c in columns):
        op.drop_column("baseline_tracks", "allow_custom_image")
