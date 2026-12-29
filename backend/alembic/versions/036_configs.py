"""The shared config record, and results as measurements of it.

`configs` holds one row per configuration (recipe and files), named by its
config hash. A result gains the config it measured, the LLMBench benchmark's
config hash and its method. Existing results are linked on the next deploy by
the bootstrap's backfill (app/ledger/backfill.py), not here: resolving what a
run ran needs the platform's recipe code.

Revision ID: 036_configs
Revises: 036_cluster_pod_keys
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "036_configs"
down_revision = "036_cluster_pod_keys"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    # 001_initial creates today's models on a fresh database.
    inspector = sa.inspect(op.get_bind())
    if "configs" not in inspector.get_table_names():
        op.create_table(
            "configs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("config_hash", sa.String(80), nullable=False),
            sa.Column("schema", sa.String(32), nullable=False, server_default="config/v1"),
            sa.Column("engine", sa.String(16), nullable=False, server_default="sglang"),
            sa.Column("recipe", JSON, nullable=False, server_default="{}"),
            sa.Column("files", JSON, nullable=False, server_default="{}"),
            sa.Column("image", sa.String(512), nullable=False, server_default=""),
            sa.Column("image_digest", sa.String(128), nullable=False, server_default=""),
            sa.Column("model", sa.String(255), nullable=False, server_default=""),
            sa.Column("gpu_type", sa.String(64), nullable=False, server_default=""),
            sa.Column("gpus", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("origin_kind", sa.String(32), nullable=False, server_default=""),
            sa.Column("origin_ref", sa.String(255), nullable=False, server_default=""),
            sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
            sa.Column(
                "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index("ix_configs_config_hash", "configs", ["config_hash"], unique=True)
        op.create_index("ix_configs_model", "configs", ["model"])
        op.create_index("ix_configs_gpu_type", "configs", ["gpu_type"])
    columns = {c["name"] for c in inspector.get_columns("results")}
    if "config_id" not in columns:
        op.add_column(
            "results",
            sa.Column("config_id", sa.Integer(), sa.ForeignKey("configs.id"), nullable=True),
        )
        op.create_index("ix_results_config_id", "results", ["config_id"])
    if "benchmark_hash" not in columns:
        op.add_column(
            "results",
            sa.Column("benchmark_hash", sa.String(16), nullable=False, server_default=""),
        )
    if "method" not in columns:
        op.add_column(
            "results", sa.Column("method", sa.String(16), nullable=False, server_default="")
        )


def downgrade() -> None:
    op.drop_column("results", "method")
    op.drop_column("results", "benchmark_hash")
    op.drop_index("ix_results_config_id", "results")
    op.drop_column("results", "config_id")
    op.drop_table("configs")
