"""The model's settings stop sending a temperature by default and leave room
for reasoning: temperature may be NULL (not sent), max_tokens 64000, the
timeout 900 s. A stored row still on the old defaults (0.2, 8000, 300 — nobody
chose those) takes the new ones.

Revision ID: autoreport_002
Revises: autoreport_001
"""

import sqlalchemy as sa
from alembic import op

revision = "autoreport_002"
down_revision = "autoreport_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("autoreport_llm_settings") as t:
        t.alter_column("temperature", existing_type=sa.Float(), nullable=True)
    op.execute("UPDATE autoreport_llm_settings SET temperature = NULL WHERE temperature = 0.2")
    op.execute("UPDATE autoreport_llm_settings SET max_tokens = 64000 WHERE max_tokens = 8000")
    op.execute("UPDATE autoreport_llm_settings SET timeout_seconds = 900 "
               "WHERE timeout_seconds = 300")


def downgrade() -> None:
    op.execute("UPDATE autoreport_llm_settings SET temperature = 0.2 WHERE temperature IS NULL")
    with op.batch_alter_table("autoreport_llm_settings") as t:
        t.alter_column("temperature", existing_type=sa.Float(), nullable=False)
