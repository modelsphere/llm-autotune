"""Add per-cluster weights_probe_image for Kubernetes weights checks."""

import sqlalchemy as sa

from alembic import op

revision = "047_cluster_weights_probe_image"
down_revision = "046_engine_probe"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "weights_probe_image" not in {
        c["name"] for c in sa.inspect(op.get_bind()).get_columns("clusters")
    }:
        op.add_column(
            "clusters",
            sa.Column("weights_probe_image", sa.String(255), nullable=False, server_default=""),
        )


def downgrade() -> None:
    op.drop_column("clusters", "weights_probe_image")
