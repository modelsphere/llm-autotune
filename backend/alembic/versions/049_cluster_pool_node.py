"""Flatten compute hierarchy to strict Cluster -> Pool -> Node containment.

Drops `machine_pool_members`, `machine_groups`, `machine_group_members`, and
replaces `machine_pools` + `machines` with `pools` (cluster_id NOT NULL,
gang_mode, gang_groups, interconnect config) and `nodes` (pool_id NOT NULL).
Updates `runs`, `run_nodes`, `policy_sessions`, `jobs`, and `allocations` to
reference unified `{pool_id, node_ids, nodes_count, gang_name}` placement.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "049_cluster_pool_node"
down_revision = ("048_machine_capacity", "048_arena_core_enablers")
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()

    # 1. Clusters: add substrate driver ("k8s" | "ssh_docker")
    if "clusters" in tables and "driver" not in _cols("clusters"):
        op.add_column(
            "clusters",
            sa.Column("driver", sa.String(24), nullable=False, server_default="k8s"),
        )

    # 2. Pools table (replaces machine_pools & absorbs machine_groups)
    if "pools" not in tables:
        op.create_table(
            "pools",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("cluster_id", sa.Integer(), sa.ForeignKey("clusters.id"), nullable=False),
            sa.Column("name", sa.String(128), nullable=False, unique=True),
            sa.Column("gpu_type", sa.String(64), nullable=False, server_default=""),
            sa.Column("node_selector", sa.String(512), nullable=False, server_default=""),
            sa.Column("gang_mode", sa.String(16), nullable=False, server_default="dynamic"),
            sa.Column("gang_groups", sa.JSON(), nullable=False, server_default="[]"),
            sa.Column("nccl_env", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("dist_port", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("extra_env", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("extra_volumes", sa.JSON(), nullable=False, server_default="{}"),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_pools_cluster_id", "pools", ["cluster_id"])
        op.create_index("ix_pools_name", "pools", ["name"], unique=True)

    if "machines" not in tables:
        if "nodes" not in tables:
            raise RuntimeError("missing resource inventory")
        return
    if "nodes" in tables:
        raise RuntimeError("ambiguous resource inventory: both nodes and machines exist")
    # Renaming preserves node IDs, the sequence (including deleted IDs), and
    # incoming foreign keys, even for plugins whose migrations run later.
    op.rename_table("machines", "nodes")
    op.add_column("nodes", sa.Column("pool_id", sa.Integer()))
    _convert_inventory(tables)
    for name in (
        "machine_pool_members",
        "machine_group_members",
        "machine_groups",
        "machine_pools",
    ):
        if name in tables:
            op.drop_table(name)

    for idx in sa.inspect(op.get_bind()).get_indexes("nodes"):
        if "cluster_id" in idx["column_names"]:
            op.drop_index(idx["name"], table_name="nodes")
    with op.batch_alter_table("nodes") as batch:
        batch.alter_column("pool_id", existing_type=sa.Integer(), nullable=False)
        batch.create_foreign_key("fk_nodes_pool", "pools", ["pool_id"], ["id"])
        batch.create_index("ix_nodes_pool_id", ["pool_id"])
        for col in ("cluster_id", "gpu_type", "driver"):
            batch.drop_column(col)


def _table(name):
    return sa.Table(name, sa.MetaData(), autoload_with=op.get_bind(), resolve_fks=False)


def _convert_inventory(tables):
    from app.db.models import Cluster

    bind = op.get_bind()
    nodes = _table("nodes")
    pools = _table("pools")
    inventory = {n.id: n for n in bind.execute(sa.select(nodes).order_by(nodes.c.id))}
    by_name = {n.name: n.id for n in inventory.values()}
    assigned = {}
    domains = {}
    fallback = {}

    for node in inventory.values():
        cluster = node.cluster_id
        driver = node.driver or ("k8s" if cluster is not None else "ssh_docker")
        if cluster is None:
            if driver != "ssh_docker":
                raise ValueError(f"assign an explicit cluster to machine {node.id} before upgrade")
            if driver not in fallback:
                fallback[driver] = bind.execute(
                    Cluster.__table__.insert().values(name="migrated-ssh", driver=driver)
                ).inserted_primary_key[0]
            cluster = fallback[driver]
        if domains.setdefault(cluster, driver) != driver:
            raise ValueError(f"cluster {cluster} mixes incompatible drivers")
        assigned[node.id] = (cluster, node.gpu_type)
    clusters = _table("clusters")
    for cid, driver in domains.items():
        bind.execute(clusters.update().where(clusters.c.id == cid).values(driver=driver))

    node_pools = {}
    default_pools = {}
    if "machine_pools" in tables:
        members = _table("machine_pool_members")
        for pool in bind.execute(sa.select(_table("machine_pools"))):
            ids = bind.scalars(
                sa.select(members.c.machine_id).where(members.c.pool_id == pool.id)
            ).all()
            keys = {assigned[i] for i in ids}
            if len(keys) > 1 or any(i in node_pools for i in ids):
                raise ValueError(f"pool {pool.id} requires manual membership reconciliation")
            cid, gpu = next(iter(keys), (pool.cluster_id, pool.gpu_type))
            if cid is None or pool.cluster_id not in (None, cid) or pool.gpu_type not in ("", gpu):
                raise ValueError(f"pool {pool.id} has ambiguous cluster or GPU type")
            bind.execute(
                pools.insert().values(
                    id=pool.id,
                    cluster_id=cid,
                    name=pool.name,
                    gpu_type=gpu,
                    description=pool.description,
                    created_by=pool.created_by,
                    created_at=pool.created_at,
                    updated_at=pool.updated_at,
                )
            )
            node_pools.update(dict.fromkeys(ids, pool.id))
    if bind.dialect.name == "postgresql":
        bind.execute(
            sa.text(
                "SELECT setval(pg_get_serial_sequence('pools','id'), max(id)) "
                "FROM pools HAVING max(id)>0"
            )
        )
    for node_id, key in assigned.items():
        if node_id not in node_pools:
            if key not in default_pools:
                cid, gpu = key
                default_pools[key] = bind.execute(
                    pools.insert().values(
                        cluster_id=cid, name=f"migrated-{cid}-{node_id}", gpu_type=gpu
                    )
                ).inserted_primary_key[0]
            node_pools[node_id] = default_pools[key]
        bind.execute(
            nodes.update().where(nodes.c.id == node_id).values(pool_id=node_pools[node_id])
        )

    def common_pool(ids):
        owners = {node_pools[i] for i in ids}
        if len(owners) > 1:
            raise ValueError("legacy placement spans multiple pools")
        return next(iter(owners), None)

    gangs = {}
    if "machine_groups" in tables:
        members = _table("machine_group_members")
        for group in bind.execute(sa.select(_table("machine_groups"))):
            ids = bind.scalars(
                sa.select(members.c.machine_id)
                .where(members.c.group_id == group.id)
                .order_by(members.c.rank)
            ).all()
            pid = common_pool(ids)
            if len(ids) < 2:
                raise ValueError(f"group {group.id} has no valid topology")
            gangs[group.name] = ids
            current = bind.execute(sa.select(pools).where(pools.c.id == pid)).one()
            opts = {
                k: getattr(group, k)
                for k in ("dist_port", "nccl_env", "extra_env", "extra_volumes")
            }
            if current.gang_groups and any(getattr(current, k) != v for k, v in opts.items()):
                raise ValueError(f"group {group.id} has incompatible interconnect options")
            spec = {"name": group.name, "nodes": [inventory[i].name for i in ids]}
            bind.execute(
                pools.update()
                .where(pools.c.id == pid)
                .values(gang_groups=[*current.gang_groups, spec], **opts)
            )

    for name in ("jobs", "allocations", "runs", "run_nodes", "policy_sessions"):
        if name not in tables:
            continue
        cols = _cols(name)
        if "machine_id" in cols:
            if bind.dialect.name == "sqlite":
                op.execute(f'ALTER TABLE "{name}" RENAME COLUMN machine_id TO node_id')
            else:
                op.alter_column(name, "machine_id", new_column_name="node_id")
        if name in ("run_nodes", "policy_sessions"):
            continue
        with op.batch_alter_table(name) as batch:
            if "pool_id" not in cols:
                batch.add_column(sa.Column("pool_id", sa.Integer()))
                batch.create_foreign_key(
                    f"fk_{name}_pool", "pools", ["pool_id"], ["id"], ondelete="SET NULL"
                )
                batch.create_index(f"ix_{name}_pool_id", ["pool_id"])
            if "gang_name" not in cols:
                batch.add_column(
                    sa.Column("gang_name", sa.String(64), nullable=False, server_default="")
                )
            if name != "runs":
                if "node_ids" not in cols:
                    batch.add_column(
                        sa.Column("node_ids", sa.JSON(), nullable=False, server_default="[]")
                    )
                if "nodes_count" not in cols:
                    batch.add_column(
                        sa.Column("nodes_count", sa.Integer(), nullable=False, server_default="1")
                    )
        table = _table(name)
        fields = [
            table.c[k]
            for k in (
                "id",
                "node_group",
                "status",
                "annotations",
                "machine_names",
                "machine_pool_id",
                "node_id",
                "selection_mode",
            )
            if k in table.c
        ]
        for row in bind.execute(sa.select(*fields)).mappings():
            gang = row.get("node_group") or ""
            names = row.get("machine_names") or []
            if not (names or gang or row.get("node_id") or row.get("machine_pool_id")):
                continue
            missing = gang not in gangs if gang else any(n not in by_name for n in names)
            if missing:
                # Finished work may reference a long-decommissioned node. Retain the
                # requested placement as history only, never as a schedulable pin.
                terminal = {
                    "jobs": ("done", "failed", "cancelled"),
                    "allocations": ("released",),
                }
                if row.get("status") not in terminal.get(name, ()):
                    raise ValueError(f"unresolved legacy placement for {name} {row['id']}")
                annotations = dict(row["annotations"] or {})
                key = "autotune.migrated_placement"
                if key in annotations:
                    raise ValueError(f"placement annotation already exists for {name} {row['id']}")
                annotations[key] = {"nodes": names, "gang_name": gang}
                bind.execute(
                    table.update()
                    .where(table.c.id == row["id"])
                    .values(
                        annotations=annotations,
                        gang_name=gang,
                        nodes_count=max(1, len(names)) if name == "allocations" else 1,
                    )
                )
                continue
            ids = gangs[gang] if gang else [by_name[n] for n in names]
            if row.get("node_id"):
                ids = [row["node_id"]]
            pid = common_pool(ids)
            old_pool = row.get("machine_pool_id")
            if old_pool and pid and pid != old_pool:
                raise ValueError(f"inconsistent placement for {name} {row['id']}")
            values = dict(pool_id=pid or old_pool, gang_name=gang)
            if name != "runs":
                # Job names are alternatives; a gang or an ALL allocation needs every node.
                multi = bool(gang) or name == "allocations" and row.get("selection_mode") != "any"
                count = max(1, len(ids)) if multi else 1
                values.update(node_ids=ids, nodes_count=count)
            bind.execute(table.update().where(table.c.id == row["id"]).values(**values))
        legacy = cols.intersection(
            {"machine_names", "node_group", "machine_pool_id", "selection_mode"}
        )
        if legacy:
            for idx in sa.inspect(bind).get_indexes(name):
                if legacy.intersection(idx["column_names"]):
                    op.drop_index(idx["name"], table_name=name)
            with op.batch_alter_table(name) as batch:
                for col in sorted(legacy):
                    batch.drop_column(col)


def downgrade() -> None:
    raise RuntimeError("restore the pre-upgrade backup to recover the legacy resource layout")
