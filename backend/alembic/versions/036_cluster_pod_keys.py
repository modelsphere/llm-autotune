"""Per-cluster labels and annotations on every engine pod.

Revision ID: 036_cluster_pod_keys
Revises: 035_campaign_files
"""

import sqlalchemy as sa

from alembic import op

revision = "036_cluster_pod_keys"
down_revision = "035_campaign_files"
branch_labels = None
depends_on = None

_COLUMNS = ("pod_labels", "pod_annotations")


def upgrade() -> None:
    # 001_initial creates today's models on a fresh database.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("clusters")}
    for name in _COLUMNS:
        if name not in columns:
            op.add_column(
                "clusters", sa.Column(name, sa.Text(), nullable=False, server_default="")
            )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("clusters", name)
