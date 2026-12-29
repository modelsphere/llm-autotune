"""The autoreport plugin's tables, materialized from the models.

Revision ID: autoreport_001
Revises:

Every later change is an incremental revision.
"""

from alembic import op

from autotune_autoreport.models import AutoreportBase

revision = "autoreport_001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    AutoreportBase.metadata.create_all(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    AutoreportBase.metadata.drop_all(bind=op.get_bind())
