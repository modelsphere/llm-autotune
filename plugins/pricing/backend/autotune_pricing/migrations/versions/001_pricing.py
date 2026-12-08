"""The pricing plugin's tables, materialized from the models.

Revision ID: pricing_001
Revises:

On a database that already has these tables (the bridge moved them under
this history) create_all leaves them alone; on a fresh one it creates them.
Every later change is an incremental revision.
"""

from alembic import op

from autotune_pricing.models import PricingBase

revision = "pricing_001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    PricingBase.metadata.create_all(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    PricingBase.metadata.drop_all(bind=op.get_bind())
