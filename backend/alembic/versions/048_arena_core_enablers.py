"""Core enablers for TuningAgent Arena: 3-part LLM pricing, workspace metering & isolation,
agent kind attribution, and unified live-editable machine pools."""

import sqlalchemy as sa

from alembic import op

revision = "048_arena_core_enablers"
down_revision = "047_cluster_weights_probe_image"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()

    # 1. Machine pools
    if "machines" in tables and "machine_pools" not in tables:
        op.create_table(
            "machine_pools",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(128), nullable=False, unique=True),
            sa.Column("gpu_type", sa.String(64), nullable=False, server_default=""),
            sa.Column("driver", sa.String(32), nullable=False, server_default=""),
            sa.Column(
                "cluster_id",
                sa.Integer(),
                sa.ForeignKey("clusters.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=True,
            ),
        )
        op.create_index("ix_machine_pools_name", "machine_pools", ["name"], unique=True)

    if "machines" in tables and "machine_pool_members" not in tables:
        op.create_table(
            "machine_pool_members",
            sa.Column(
                "pool_id",
                sa.Integer(),
                sa.ForeignKey("machine_pools.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "machine_id",
                sa.Integer(),
                sa.ForeignKey("machines.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column(
                "added_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index(
            "ix_machine_pool_members_machine_id",
            "machine_pool_members",
            ["machine_id"],
        )

    # 2. LlmEndpoint 3-part pricing
    llm_cols = _cols("llm_endpoints")
    if "input_price_per_1m" not in llm_cols:
        op.add_column("llm_endpoints", sa.Column("input_price_per_1m", sa.Float(), nullable=True))
    if "cached_input_price_per_1m" not in llm_cols:
        op.add_column(
            "llm_endpoints", sa.Column("cached_input_price_per_1m", sa.Float(), nullable=True)
        )
    if "output_price_per_1m" not in llm_cols:
        op.add_column("llm_endpoints", sa.Column("output_price_per_1m", sa.Float(), nullable=True))
    if "currency" not in llm_cols:
        op.add_column(
            "llm_endpoints",
            sa.Column("currency", sa.String(8), nullable=False, server_default="USD"),
        )

    # 3. Allocation pool & selection mode
    alloc_cols = _cols("allocations")
    if "machines" in tables and "machine_pool_id" not in alloc_cols:
        op.add_column(
            "allocations",
            sa.Column("machine_pool_id", sa.Integer(), nullable=True),
        )
        op.create_index("ix_allocations_machine_pool_id", "allocations", ["machine_pool_id"])
    if "machines" in tables and "selection_mode" not in alloc_cols:
        op.add_column(
            "allocations",
            sa.Column("selection_mode", sa.String(16), nullable=False, server_default="all"),
        )

    # 4. Workspace metering, isolation, hands-off
    ws_cols = _cols("workspaces")
    if "llm_cached_input_tokens" not in ws_cols:
        op.add_column(
            "workspaces",
            sa.Column("llm_cached_input_tokens", sa.Integer(), nullable=False, server_default="0"),
        )
    if "llm_cost_usd" not in ws_cols:
        op.add_column(
            "workspaces",
            sa.Column("llm_cost_usd", sa.Float(), nullable=False, server_default="0"),
        )
    if "gpu_hours" not in ws_cols:
        op.add_column(
            "workspaces",
            sa.Column("gpu_hours", sa.Float(), nullable=False, server_default="0"),
        )
    if "isolated" not in ws_cols:
        op.add_column(
            "workspaces",
            sa.Column("isolated", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if "hands_off" not in ws_cols:
        op.add_column(
            "workspaces",
            sa.Column("hands_off", sa.Boolean(), nullable=False, server_default=sa.false()),
        )

    # 5. AgentKind attribution & digest map
    ak_cols = _cols("agent_kinds")
    if "digest_map" not in ak_cols:
        op.add_column("agent_kinds", sa.Column("digest_map", sa.JSON(), nullable=True))
    if "status" not in ak_cols:
        op.add_column(
            "agent_kinds",
            sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        )
    if "owner_id" not in ak_cols:
        op.add_column("agent_kinds", sa.Column("owner_id", sa.Integer(), nullable=True))
        op.create_index("ix_agent_kinds_owner_id", "agent_kinds", ["owner_id"])
    if "owner" not in ak_cols:
        op.add_column(
            "agent_kinds",
            sa.Column("owner", sa.String(128), nullable=False, server_default=""),
        )


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def downgrade() -> None:
    ak_cols = _cols("agent_kinds")
    ak_idx = _indexes("agent_kinds")
    if any(c in ak_cols for c in ("owner", "owner_id", "status", "digest_map")):
        with op.batch_alter_table("agent_kinds") as batch:
            if "ix_agent_kinds_owner_id" in ak_idx:
                batch.drop_index("ix_agent_kinds_owner_id")
            for col in ("owner", "owner_id", "status", "digest_map"):
                if col in ak_cols:
                    batch.drop_column(col)

    ws_cols = _cols("workspaces")
    for col in (
        "hands_off",
        "isolated",
        "gpu_hours",
        "llm_cost_usd",
        "llm_cached_input_tokens",
    ):
        if col in ws_cols:
            op.drop_column("workspaces", col)

    alloc_cols = _cols("allocations")
    alloc_idx = _indexes("allocations")
    if "selection_mode" in alloc_cols or "machine_pool_id" in alloc_cols:
        with op.batch_alter_table("allocations") as batch:
            if "ix_allocations_machine_pool_id" in alloc_idx:
                batch.drop_index("ix_allocations_machine_pool_id")
            if "selection_mode" in alloc_cols:
                batch.drop_column("selection_mode")
            if "machine_pool_id" in alloc_cols:
                batch.drop_column("machine_pool_id")

    llm_cols = _cols("llm_endpoints")
    for col in (
        "currency",
        "output_price_per_1m",
        "cached_input_price_per_1m",
        "input_price_per_1m",
    ):
        if col in llm_cols:
            op.drop_column("llm_endpoints", col)

    tables = _tables()
    if "machine_pool_members" in tables:
        op.drop_table("machine_pool_members")
    if "machine_pools" in tables:
        op.drop_table("machine_pools")
