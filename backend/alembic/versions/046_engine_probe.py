"""Keep package versions and the parser platform separate from engine flags."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "046_engine_probe"
down_revision = "045_workspace_artifacts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "probe" not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("engine_vocabularies")
    }:
        op.add_column(
            "engine_vocabularies",
            sa.Column(
                "probe",
                sa.JSON().with_variant(JSONB(), "postgresql"),
                nullable=False,
                server_default="{}",
            ),
        )


def downgrade() -> None:
    op.drop_column("engine_vocabularies", "probe")
