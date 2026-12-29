"""Converge upgraded resource and agent tables with a fresh PostgreSQL install.

The original resource transition kept machine index names, used JSON instead
of JSONB and omitted the optional owner FK. Existing installations may have
run that transition already. Only change objects that still need repair.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "057_resource_schema"
down_revision = "056_track_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    schema = sa.inspect(conn)
    for table, fields in {
        "agent_kinds": ("manifest_extensions", "digest_map"),
        "allocations": ("node_ids",),
        "jobs": ("node_ids",),
        "pools": ("gang_groups", "nccl_env", "extra_env", "extra_volumes"),
    }.items():
        cols = {c["name"]: c for c in schema.get_columns(table)}
        for key in fields:
            if not isinstance(cols[key]["type"], JSONB):
                op.alter_column(table, key, type_=JSONB(), postgresql_using=f"{key}::jsonb")
        if table == "agent_kinds" and cols["digest_map"]["nullable"]:
            conn.execute(
                sa.text("UPDATE agent_kinds SET digest_map = '{}' WHERE digest_map IS NULL")
            )
            op.alter_column(table, "digest_map", nullable=False)
        if table == "pools" and cols["created_at"]["nullable"]:
            op.alter_column(table, "created_at", nullable=False)

    if not any(
        fk["constrained_columns"] == ["owner_id"] for fk in schema.get_foreign_keys("agent_kinds")
    ):
        op.create_foreign_key(
            "fk_agent_kinds_owner",
            "agent_kinds",
            "users",
            ["owner_id"],
            ["id"],
            ondelete="SET NULL",
        )

    for table, old, new in [
        ("nodes", f"ix_machines_{name}", f"ix_nodes_{name}")
        for name in ("state", "needs_attention", "lease_state")
    ] + [("run_nodes", "ix_run_nodes_machine_id", "ix_run_nodes_node_id")]:
        indexes = {idx["name"] for idx in schema.get_indexes(table)}
        if old in indexes and new not in indexes:
            op.execute(f'ALTER INDEX "{old}" RENAME TO "{new}"')

    # 049 additionally created a redundant constraint on top of the unique index.
    if any(
        i["name"] == "ix_pools_name" and i["unique"] for i in schema.get_indexes("pools")
    ) and any(
        c["name"] == "pools_name_key" and c["column_names"] == ["name"]
        for c in schema.get_unique_constraints("pools")
    ):
        op.drop_constraint("pools_name_key", "pools", type_="unique")


def downgrade() -> None:
    # 056 already declared this schema in its models and used it for new installs.
    pass
