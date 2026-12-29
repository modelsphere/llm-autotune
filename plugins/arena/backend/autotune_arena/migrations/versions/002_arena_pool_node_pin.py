"""Replace machine_pool_id + pinned_machine_names with unified pool_id + pinned_node_ids."""

import sqlalchemy as sa
from alembic import op

revision = "arena_002_pool_node_pin"
down_revision = "arena_001"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def _move_pins(name: str, *, reverse: bool = False) -> None:
    """Core 049 preserves pool and node IDs. Never drop an unresolved restriction."""
    conn = op.get_bind()
    table = sa.Table(name, sa.MetaData(), autoload_with=conn, resolve_fks=False)
    source, target = "pinned_machine_names", "pinned_node_ids"
    pool_from, pool_to = "machine_pool_id", "pool_id"
    if reverse:
        source, target = target, source
        pool_from, pool_to = pool_to, pool_from
    has_nodes = sa.inspect(conn).has_table("nodes")
    inventory = {}
    if has_nodes:
        nodes = sa.table("nodes", sa.column("id"), sa.column("name"), sa.column("pool_id"))
        for node in conn.execute(sa.select(nodes)):
            key, value = (node.id, node.name) if reverse else (node.name, node.id)
            inventory[key] = (value, node.pool_id)
    for row in conn.execute(sa.select(table)).mappings():
        pins = row.get(source) or []
        pool = row.get(pool_from)
        if not pins and pool is None:
            continue
        label = f"{name} row {row['id']}"
        if not isinstance(pins, list) or any(pin not in inventory for pin in pins):
            raise ValueError(f"{label} has unresolved node pins. Reconcile before migration")
        owners = {inventory[pin][1] for pin in pins}
        if len(owners) > 1 or (pool is not None and owners and pool not in owners):
            raise ValueError(f"{label} has incompatible node and pool restrictions")
        mapped = [inventory[pin][0] for pin in pins]
        if (row[target] and row[target] != mapped) or row[pool_to] not in (None, pool):
            raise ValueError(f"{label} has conflicting placement data")
        conn.execute(table.update().where(table.c.id == row["id"]).values(
            {target: mapped, pool_to: pool}
        ))


def upgrade() -> None:
    for table in ("arena_tournaments", "arena_track_slots"):
        cols = _cols(table)
        idxs = _indexes(table)
        with op.batch_alter_table(table) as batch:
            old_idx = f"ix_{table}_machine_pool_id"
            if old_idx in idxs:
                batch.drop_index(old_idx)
            if "pool_id" not in cols:
                batch.add_column(sa.Column("pool_id", sa.Integer(), nullable=True))
            if "pinned_node_ids" not in cols:
                batch.add_column(
                    sa.Column("pinned_node_ids", sa.JSON(), nullable=False, server_default="[]")
                )
        _move_pins(table)
        with op.batch_alter_table(table) as batch:
            for old in ("machine_pool_id", "pinned_machine_names"):
                if old in cols:
                    batch.drop_column(old)
            new_idx = f"ix_{table}_pool_id"
            if new_idx not in idxs:
                batch.create_index(new_idx, ["pool_id"])


def downgrade() -> None:
    for table in ("arena_tournaments", "arena_track_slots"):
        cols = _cols(table)
        idxs = _indexes(table)
        with op.batch_alter_table(table) as batch:
            new_idx = f"ix_{table}_pool_id"
            if new_idx in idxs:
                batch.drop_index(new_idx)
            if "machine_pool_id" not in cols:
                batch.add_column(sa.Column("machine_pool_id", sa.Integer(), nullable=True))
            if "pinned_machine_names" not in cols:
                batch.add_column(
                    sa.Column(
                        "pinned_machine_names", sa.JSON(), nullable=False, server_default="[]"
                    )
                )
        _move_pins(table, reverse=True)
        with op.batch_alter_table(table) as batch:
            for new in ("pool_id", "pinned_node_ids"):
                if new in cols:
                    batch.drop_column(new)
