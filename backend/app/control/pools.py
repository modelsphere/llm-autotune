"""Strict Cluster -> Pool -> Node containment, unified placement pinning,
multi-node / PP gang resolution, and shared pool preflight.

Containment invariant:
- Every Cluster owns a substrate `driver` ("k8s" | "ssh_docker").
- Every Pool belongs to exactly one Cluster (`pool.cluster_id NOT NULL`) and
  defines a homogeneous `gpu_type` plus shared multi-node interconnect settings
  (`nccl_env`, `dist_port`, `extra_env`, `extra_volumes`) and PP gang topology
  (`gang_mode`: "dynamic" | "explicit", `gang_groups`: ordered node lists).
- Every Node belongs to exactly one Pool (`node.pool_id NOT NULL`). Moving a
  node between pools in the same cluster is live-safe: in-flight runs finish
  undisturbed while newly queued work picks from current pool membership.

Unified placement pin:
- `{pool_id, node_ids}`: `node_ids=[]` means any eligible node(s) in `pool_id`;
  non-empty `node_ids` restricts placement to those exact nodes inside `pool_id`
  (in rank order for multi-node / PP).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.launch import MachineInfo, get_driver
from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator.lifecycle import (
    accepts_new_work,
    as_utc,
    lease_expired,
    node_has_live_session,
    now,
)
from app.control.run_nodes import node_hosts_live_gang
from app.db.models import (
    TERMINAL_RUN_STATES,
    Cluster,
    Event,
    GangMode,
    Node,
    NodeState,
    Pool,
    Run,
    RunNode,
)
from app.hardware import CAPACITY_REFRESH_SECONDS

_DEFAULT_DRIVER = "ssh_docker"
LEASE_WARNING_HORIZON = timedelta(hours=24)


class PlacementRefused(ValueError):
    def __init__(
        self,
        message: str,
        problems: list[dict[str, str]] | None = None,
        *,
        code: str = "invalid",
        status: int = 422,
    ):
        super().__init__(message)
        self.problems = problems or []
        self.code = code
        self.status = status


def effective_driver(node_or_pool: Node | Pool | Cluster) -> str:
    if isinstance(node_or_pool, Cluster):
        return (node_or_pool.driver or _DEFAULT_DRIVER).strip()
    if isinstance(node_or_pool, Pool):
        return (node_or_pool.driver or _DEFAULT_DRIVER).strip()
    return (node_or_pool.driver or _DEFAULT_DRIVER).strip()


# -- Lookup helpers ----------------------------------------------------------


def resolve_cluster(session: Session, ref: int | str) -> Cluster | None:
    if isinstance(ref, int) or str(ref).isdigit():
        found = session.get(Cluster, int(str(ref)))
        if found is not None:
            return found
    return session.scalars(select(Cluster).where(Cluster.name == str(ref))).first()


def resolve_pool(session: Session, ref: int | str) -> Pool | None:
    if isinstance(ref, int) or str(ref).isdigit():
        found = session.get(Pool, int(str(ref)))
        if found is not None:
            return found
    return session.scalars(select(Pool).where(Pool.name == str(ref))).first()


def resolve_node(session: Session, ref: int | str) -> Node | None:
    if isinstance(ref, int) or str(ref).isdigit():
        found = session.get(Node, int(str(ref)))
        if found is not None:
            return found
    return session.scalars(select(Node).where(Node.name == str(ref))).first()


def load_nodes(session: Session, refs: list[int | str]) -> list[Node]:
    """Resolve an ordered, deduplicated list of node IDs or names."""
    seen: list[int | str] = []
    for r in refs:
        if isinstance(r, int):
            if r not in seen:
                seen.append(r)
        else:
            s = str(r).strip()
            if s and s not in seen:
                seen.append(s)
    if not seen:
        return []
    out: list[Node] = []
    missing: list[str] = []
    seen_ids: set[int] = set()
    for r in seen:
        node = resolve_node(session, r)
        if node is None:
            missing.append(str(r))
        elif node.id not in seen_ids:
            seen_ids.add(node.id)
            out.append(node)
    if missing:
        raise PlacementRefused(
            f"unknown node(s): {', '.join(missing)}",
            [{"path": "/nodes", "message": f"unknown: {', '.join(missing)}"}],
            code="not_found",
            status=404,
        )
    return out


def grant_nodes(session: Session, grant: dict) -> list[Node]:
    """A pool restriction and alternatives across pools are mutually exclusive."""
    alternatives = grant.get("candidate_pool_ids") or []
    if alternatives:
        return [node for pid in alternatives for node in pool_nodes(session, pid)
                if not grant.get("gpu_type") or node.gpu_type == grant["gpu_type"]]
    return resolve_placement_nodes(
        session, pool_id=grant.get("pool_id"), node_ids=grant.get("node_ids"),
        gpu_type=grant.get("gpu_type") or "", include_away=True,
    )


def pool_nodes(session: Session, pool_id: int, *, include_away: bool = True) -> list[Node]:
    query = select(Node).where(Node.pool_id == pool_id).order_by(Node.name, Node.id)
    if not include_away:
        query = query.where(Node.state != NodeState.AWAY.value)
    return list(session.scalars(query).all())


# -- Unified placement resolution & hierarchical narrowing -------------------


def resolve_placement(
    session: Session,
    *,
    pool_ref: int | str | None = None,
    node_refs: list[int | str] | None = None,
    parent_pool_id: int | None = None,
    parent_node_ids: list[int] | None = None,
    allow_empty: bool = False,
) -> tuple[Pool | None, list[Node]]:
    """Validate and resolve a unified `{pool, nodes}` placement pin.

    Enforces:
    1. Strict containment: every pinned node must belong to `pool`.
    2. Single-pool inference: if only `node_refs` is passed, every node must
       belong to the same pool, which becomes the resolved `pool`.
    3. Child narrowing: if `parent_pool_id` (and optionally `parent_node_ids`)
       is set, the resolved placement may only match or narrow the parent pin.
    """
    pool: Pool | None = None
    if pool_ref is not None and str(pool_ref).strip() != "":
        pool = resolve_pool(session, pool_ref)
        if pool is None:
            raise PlacementRefused(
                f"no pool {pool_ref!r}",
                [{"path": "/pool", "message": "unknown"}],
                code="not_found",
                status=404,
            )

    nodes = load_nodes(session, list(node_refs or []))
    if len(nodes) != len(node_refs or []):
        raise PlacementRefused(
            "node restrictions must be distinct non-empty node references",
            [{"path": "/nodes", "message": "duplicate or empty node"}],
        )

    if nodes:
        node_pool_ids = {n.pool_id for n in nodes}
        if len(node_pool_ids) > 1:
            raise PlacementRefused(
                "pinned nodes must all belong to the same pool",
                [{"path": "/nodes", "message": "spans multiple pools"}],
            )
        inferred_pool_id = next(iter(node_pool_ids))
        if pool is not None and pool.id != inferred_pool_id:
            raise PlacementRefused(
                f"pinned node(s) do not belong to pool {pool.name!r}",
                [{"path": "/nodes", "message": f"outside pool {pool.name}"}],
            )
        if pool is None:
            pool = session.get(Pool, inferred_pool_id)

    if pool is None and parent_pool_id is not None:
        pool = session.get(Pool, parent_pool_id)

    if pool is None:
        if allow_empty:
            return None, []
        raise PlacementRefused(
            "placement requires a pool (or node(s) belonging to a pool)",
            [{"path": "/pool", "message": "required"}],
        )

    # Hierarchical narrowing check
    if parent_pool_id is not None and pool.id != parent_pool_id:
        parent_pool = session.get(Pool, parent_pool_id)
        pname = parent_pool.name if parent_pool else str(parent_pool_id)
        raise PlacementRefused(
            f"placement cannot widen outside parent pool {pname!r}",
            [{"path": "/pool", "message": f"must be inside pool {pname}"}],
        )
    if parent_node_ids:
        allowed = set(int(i) for i in parent_node_ids)
        if not nodes:
            # Inherit parent's node restriction when child did not narrow further
            nodes = load_nodes(session, list(parent_node_ids))
            if any(n.pool_id != pool.id for n in nodes):
                raise PlacementRefused("parent node moved out of the selected pool")
        else:
            outside = [n.name for n in nodes if n.id not in allowed]
            if outside:
                raise PlacementRefused(
                    f"node(s) {', '.join(outside)} are outside the parent's pinned node set",
                    [{"path": "/nodes", "message": "outside parent pin"}],
                )

    return pool, nodes


def resolve_placement_nodes(
    session: Session,
    *,
    pool_id: int | None = None,
    node_ids: list[int] | None = None,
    gpu_type: str = "",
    include_away: bool = False,
) -> list[Node]:
    """Resolve live candidate `Node` rows for a placement pin or GPU type.

    Preserves explicit rank order when `node_ids` is non-empty. Deleted nodes
    or moved nodes invalidate an explicit pin. Callers must not widen it.
    """
    if node_ids:
        ids = [int(i) for i in node_ids]
        by_id = {
            n.id: n
            for n in session.scalars(select(Node).where(Node.id.in_(ids))).all()
        }
        if len(by_id) != len(ids) or any(
            pool_id is not None and by_id[i].pool_id != pool_id for i in ids
        ):
            return []
        nodes = [by_id[i] for i in ids]
    elif pool_id is not None:
        nodes = pool_nodes(session, pool_id, include_away=True)
    else:
        query = select(Node).join(Pool, Pool.id == Node.pool_id).order_by(Node.name, Node.id)
        if gpu_type:
            query = query.where(Pool.gpu_type == gpu_type)
        nodes = list(session.scalars(query).all())

    if gpu_type:
        nodes = [n for n in nodes if (n.gpu_type or "") == gpu_type]
    if not include_away:
        nodes = [n for n in nodes if n.state != NodeState.AWAY.value]
    return nodes


# -- Multi-node / PP gang topology helpers -----------------------------------


def validate_gang_groups(
    session: Session,
    pool_id: int | None,
    gang_groups: list[dict[str, Any]],
    *,
    allowed_node_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate and normalize a pool's `gang_groups` list.

    Each entry: `{"name": str, "nodes": list[str]}` with >= 2 unique nodes in
    rank order (rank 0 = master), all belonging to this pool.
    """
    if allowed_node_names is None and pool_id is not None:
        allowed_node_names = {n.name for n in pool_nodes(session, pool_id, include_away=True)}

    cleaned: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(gang_groups or []):
        if not isinstance(entry, dict):
            raise PlacementRefused(
                "each gang_group must be an object with 'name' and 'nodes'",
                [{"path": f"/gang_groups/{idx}", "message": "invalid object"}],
            )
        gname = str(entry.get("name") or "").strip()
        if not gname:
            raise PlacementRefused(
                "each gang_group requires a non-empty name",
                [{"path": f"/gang_groups/{idx}/name", "message": "required"}],
            )
        if gname in seen_names:
            raise PlacementRefused(
                f"duplicate gang name {gname!r} in pool",
                [{"path": f"/gang_groups/{idx}/name", "message": "duplicate"}],
            )
        seen_names.add(gname)

        raw_nodes = [str(n).strip() for n in (entry.get("nodes") or []) if str(n).strip()]
        deduped = list(dict.fromkeys(raw_nodes))
        if len(deduped) != len(raw_nodes):
            raise PlacementRefused(
                f"gang {gname!r} lists a node more than once",
                [{"path": f"/gang_groups/{idx}/nodes", "message": "duplicate node"}],
            )
        if len(deduped) < 2:
            raise PlacementRefused(
                f"gang {gname!r} needs at least 2 nodes",
                [{"path": f"/gang_groups/{idx}/nodes", "message": "min 2 nodes"}],
            )
        if allowed_node_names is not None:
            outside = [n for n in deduped if n not in allowed_node_names]
            if outside:
                raise PlacementRefused(
                    f"gang {gname!r} references node(s) not in this pool: {', '.join(outside)}",
                    [{"path": f"/gang_groups/{idx}/nodes", "message": "outside pool"}],
                )
        if pool_id is not None:
            members = load_nodes(session, deduped)
            if len({n.gpu_count for n in members}) > 1:
                raise PlacementRefused(
                    f"gang {gname!r} requires equal per-node GPU counts",
                    [{"path": f"/gang_groups/{idx}/nodes", "message": "unequal GPU counts"}],
                )
        cleaned.append({"name": gname, "nodes": deduped})
    return cleaned


def pool_gangs(
    session: Session, pool: Pool, *, size: int | None = None
) -> list[tuple[str, list[Node]]]:
    """Return declared `(gang_name, [Node, ...])` topologies in rank order."""
    by_name = {n.name: n for n in pool_nodes(session, pool.id, include_away=True)}
    out: list[tuple[str, list[Node]]] = []
    for entry in pool.gang_groups or []:
        gname = str(entry.get("name") or "").strip()
        names = [str(x).strip() for x in (entry.get("nodes") or []) if str(x).strip()]
        if not gname or len(names) < 2:
            continue
        if size is not None and len(names) != size:
            continue
        if all(nm in by_name for nm in names):
            out.append((gname, [by_name[nm] for nm in names]))
    return out


def node_blockers(session: Session, node: Node) -> list[str]:
    """Why this node could not join a multi-node gang starting right now."""
    blockers: list[str] = []
    if node.needs_attention:
        blockers.append(
            f"{node.name} is quarantined"
            + (f": {node.attention_reason}" if node.attention_reason else "")
        )
    if node.state == NodeState.AWAY.value:
        blockers.append(f"{node.name} is not leased")
    elif not accepts_new_work(node):
        blockers.append(f"{node.name} is being handed back")
    if lease_expired(node):
        blockers.append(f"{node.name}'s lease is past due")
    if node_has_live_session(session, node):
        blockers.append(f"{node.name} is hosting a policy session")
    if node_hosts_live_gang(session, node.id):
        blockers.append(f"{node.name} is already part of a live multi-node run")
    if alloc_book.held_on(session, node):
        blockers.append(f"{node.name} is held by an allocation")
    live = session.scalars(
        select(Run)
        .where(
            Run.id.in_(select(RunNode.run_id).where(RunNode.node_id == node.id)),
            Run.status.not_in([state.value for state in TERMINAL_RUN_STATES]),
        )
        .limit(1)
    ).first()
    if live is not None:
        blockers.append(f"{node.name} is running work")
    return blockers


def gang_blockers(session: Session, nodes: list[Node]) -> list[str]:
    out: list[str] = []
    for n in nodes:
        out.extend(node_blockers(session, n))
    return out


def gang_lease_warnings(nodes: list[Node]) -> list[str]:
    warnings: list[str] = []
    horizon = datetime.now(UTC) + LEASE_WARNING_HORIZON
    for node in nodes:
        due = node.lease_due_at
        if due is None:
            continue
        if due.tzinfo is None:
            due = due.replace(tzinfo=UTC)
        if due <= horizon:
            warnings.append(
                f"{node.name}'s lease is due {due:%Y-%m-%d %H:%M} UTC — a run that "
                "spans the gang is cut short when any member goes back"
            )
    return warnings


@dataclass(frozen=True)
class PlacementShape:
    nodes_count: int
    cards_per_node: int
    max_gpus: int | None
    gang_name: str

    @property
    def total_cards(self) -> int:
        return self.nodes_count * self.cards_per_node


def placement_shape(raw: dict[str, Any], *, default_cards: int = 1) -> PlacementShape:
    """Interpret cardinality and GPU limits independently of the candidate list."""
    def number(key, value, low):
        if not isinstance(value, int) or isinstance(value, bool) or value < low:
            raise PlacementRefused(f"{key} must be an integer >= {low}",
                                   [{"path": f"/{key}", "message": "invalid"}])
        return value

    count = number("nodes_count", raw.get("nodes_count", 1), 1)
    maximum = raw.get("max_gpus")
    if maximum is not None:
        maximum = number("max_gpus", maximum, 1)
    cards = raw.get("cards_per_node", raw.get("min_cards", raw.get("cards_per_run")))
    if cards is None:
        cards = maximum // count if maximum is not None else default_cards
    cards = number("cards_per_node", cards, 0 if not default_cards else 1)
    gang = str(raw.get("gang_name") or "").strip()
    if gang and count < 2:
        raise PlacementRefused("a named gang requires at least two nodes",
                               [{"path": "/nodes_count", "message": "min 2 for a gang"}])
    shape = PlacementShape(count, cards, maximum, gang)
    if maximum is not None and shape.total_cards > maximum:
        raise PlacementRefused(f"{count} × {cards} cards exceeds max_gpus ({maximum})",
                               [{"path": "/max_gpus", "message": "total GPU budget exceeded"}])
    return shape



def job_shape(raw: dict[str, Any], cards: int) -> PlacementShape:
    """A one-off job launches its saved config. Limits cannot resize that config."""
    requested = placement_shape(raw, default_cards=cards)
    count = requested.nodes_count

    def refuse(field: str, reason: str) -> None:
        raise PlacementRefused(reason, [{"path": f"/{field}", "message": reason}])

    if requested.max_gpus is not None and cards > requested.max_gpus:
        refuse("max_gpus", f"the config needs {cards} GPUs, exceeding max_gpus "
                           f"({requested.max_gpus})")
    if cards % count or (not cards and count > 1):
        refuse("nodes_count", f"cannot split {cards} GPUs evenly across {count} nodes")
    per_node = cards // count
    for field in ("cards_per_node", "min_cards", "cards_per_run", "cards"):
        number = raw.get(field)
        if number is None:
            continue
        expected = cards if field == "cards" else per_node
        if type(number) is not int or number != expected:
            refuse(field, f"the config needs {cards} GPUs on {count} node(s), "
                           f"so {field} must be {expected}")
    return PlacementShape(count, per_node, requested.max_gpus, requested.gang_name)


def cpu_node(node: Node) -> bool:
    """Whether a standalone job uses the node's CPU-only launch path."""
    return node.gpu_type == "CPU" and node.gpu_count == 0 and (
        node.driver == "ssh_docker" or not node.pool.cluster.gpu_resource
    )


def check_job_capacity(nodes: list[Node], shape: PlacementShape, *, pinned: bool) -> None:
    """Validate the registered topology. Busy, away and reserved machines may return."""
    count = shape.nodes_count
    field = "nodes" if pinned else "pool"
    width = max(1, shape.cards_per_node)
    fitting = [n for n in nodes if (count == 1 and cpu_node(n))
               or not capacity_problem(n, width, live=False)]
    if placement_groups(fitting, nodes_count=count, gang_name=shape.gang_name):
        return
    if len(nodes) < count and nodes:
        field = "nodes_count"
    elif shape.gang_name and len(fitting) >= count:
        field = "gang_name"
    message = f"no registered node group fits {count} node(s) with {width} cards each"
    if shape.gang_name:
        message += f" in gang {shape.gang_name!r}"
    raise PlacementRefused(message, [{"path": f"/{field}", "message": message}])


def capacity_problem(node: Node, cards: int, *, live: bool = True) -> str:
    """A reported zero or failed capacity probe is never unlimited capacity."""
    return _capacity_check(node, cards, live=live)[0]


def _capacity_check(node: Node, cards: int, *, live: bool) -> tuple[str, int | None]:
    """Return the rejection and the upper bound used for a numeric shortfall."""
    if cards <= 0:
        return "", None
    if live and node.capacity_issue:
        return f"{node.name}: {node.capacity_issue}", None
    count = int(node.gpu_count or 0)
    if not count:
        return f"{node.name}: GPU capacity unknown", None
    if node.node_gpu_max and node.node_gpu_max < count:
        count = node.node_gpu_max
    if live and node.driver == "k8s":
        if node.gpu_free is None:
            return f"{node.name}: free GPU capacity unknown", None
        count = min(count, node.gpu_free)
    if count < cards:
        return f"{node.name}: has {count} available cards, needs {cards}", count
    return "", None


def placement_groups(
    nodes: list[Node], *, nodes_count: int = 1, gang_name: str = "",
) -> list[tuple[str, list[Node]]]:
    """Candidate nodes are a restriction, never permission to bypass a topology.

    Keep the order of an explicit gang. Dynamic pools can also pick the first
    fitting nodes in candidate order. Callers filter eligibility before grouping.
    """
    if nodes_count < 1 or (nodes_count == 1 and gang_name):
        return []
    by_pool: dict[int, list[Node]] = {}
    for node in nodes:
        by_pool.setdefault(node.pool_id, []).append(node)
    groups: list[tuple[str, list[Node]]] = []
    for candidates in by_pool.values():
        by_name = {n.name: n for n in candidates}
        if len(by_name) < nodes_count:
            continue
        if nodes_count == 1:
            groups.extend(("", [n]) for n in by_name.values())
            continue
        pool = candidates[0].pool
        # The gang launcher supports SSH ranks only. Never offer a group
        # that the supervisor will refuse indefinitely.
        if effective_driver(pool) != "ssh_docker":
            continue
        for item in pool.gang_groups or []:
            name = item["name"]
            members = item["nodes"]
            if gang_name and gang_name != name:
                continue
            if len(members) == nodes_count and all(n in by_name for n in members):
                groups.append((name, [by_name[n] for n in members]))
        if not gang_name and pool.gang_mode != GangMode.EXPLICIT.value:
            chosen = list(by_name.values())[:nodes_count]
            if not any(members == chosen for _, members in groups):
                groups.append(("", chosen))
    return groups


def resolve_gang_candidates(
    session: Session,
    pool: Pool,
    *,
    nodes_count: int,
    pinned_node_ids: list[int] | None = None,
    gang_name: str = "",
    cards_per_node: int = 0,
    blocked: set[int] | frozenset[int] = frozenset(),
    eligible=None,
) -> list[tuple[str, list[Node]]]:
    """Prefer deployable members, retaining structural candidates for blocker reports."""
    if nodes_count < 2:
        return []
    nodes = resolve_placement_nodes(
        session, pool_id=pool.id, node_ids=pinned_node_ids, include_away=True,
    )
    idle = [n for n in nodes if n.id not in blocked and not node_blockers(session, n)
            and not capacity_problem(n, cards_per_node)
            and (eligible is None or eligible(n))]
    options = placement_groups(idle, nodes_count=nodes_count, gang_name=gang_name)
    if options or cards_per_node or eligible is not None:
        return options
    return placement_groups(nodes, nodes_count=nodes_count, gang_name=gang_name)



# -- Pool & Node CRUD helpers ------------------------------------------------


def create_pool(
    session: Session,
    *,
    cluster_ref: int | str,
    name: str,
    gpu_type: str = "",
    node_selector: str = "",
    gang_mode: str = GangMode.DYNAMIC.value,
    gang_groups: list[dict[str, Any]] | None = None,
    nccl_env: dict[str, Any] | None = None,
    dist_port: int = 0,
    extra_env: dict[str, Any] | None = None,
    extra_volumes: dict[str, Any] | None = None,
    description: str = "",
    actor: str = "",
) -> Pool:
    clean_name = name.strip()
    if not clean_name:
        raise PlacementRefused("a pool needs a name", [{"path": "/name", "message": "required"}])
    cluster = resolve_cluster(session, cluster_ref)
    if cluster is None:
        raise PlacementRefused(
            f"no cluster {cluster_ref!r}",
            [{"path": "/cluster_id", "message": "unknown cluster"}],
            code="not_found",
            status=404,
        )
    if session.scalars(select(Pool).where(Pool.name == clean_name)).first():
        raise PlacementRefused(
            f"pool {clean_name!r} already exists",
            [{"path": "/name", "message": "already exists"}],
            code="conflict",
            status=409,
        )
    mode = (gang_mode or GangMode.DYNAMIC.value).strip()
    if mode not in {m.value for m in GangMode}:
        raise PlacementRefused(
            f"gang_mode must be 'dynamic' or 'explicit', got {mode!r}",
            [{"path": "/gang_mode", "message": "invalid"}],
        )
    validated_gangs = validate_gang_groups(
        session, None, list(gang_groups or []), allowed_node_names=set()
    )
    pool = Pool(
        cluster_id=cluster.id,
        name=clean_name,
        gpu_type=gpu_type.strip(),
        node_selector=node_selector.strip(),
        gang_mode=mode,
        gang_groups=validated_gangs,
        nccl_env=dict(nccl_env or {}),
        dist_port=int(dist_port or 0),
        extra_env=dict(extra_env or {}),
        extra_volumes=dict(extra_volumes or {}),
        description=description.strip(),
        created_by=actor[:128],
    )
    session.add(pool)
    session.flush()
    session.add(
        Event(
            actor=actor or "system",
            kind="pool_created",
            payload={"pool": pool.name, "cluster": cluster.name, "gpu_type": pool.gpu_type},
        )
    )
    session.flush()
    return pool


def move_node_to_pool(
    session: Session, node: Node, target_pool: Pool, *, actor: str = ""
) -> Node:
    """Move a node to another Pool within the same Cluster (live-safe)."""
    current_pool = session.get(Pool, node.pool_id)
    if current_pool is not None and current_pool.cluster_id != target_pool.cluster_id:
        raise PlacementRefused(
            f"cannot move node {node.name!r} across clusters "
            f"({current_pool.cluster_id} -> {target_pool.cluster_id})",
            [{"path": "/pool_id", "message": "different cluster"}],
        )
    old_pool_name = current_pool.name if current_pool is not None else ""
    if current_pool is not None and current_pool.id != target_pool.id:
        # Prune the moved node from any gang_groups on its old pool
        updated_gangs = []
        for g in current_pool.gang_groups or []:
            remaining = [nm for nm in (g.get("nodes") or []) if nm != node.name]
            if len(remaining) >= 2:
                updated_gangs.append({"name": g["name"], "nodes": remaining})
        current_pool.gang_groups = updated_gangs
    node.pool_id = target_pool.id
    node.pool = target_pool
    node.updated_at = now()
    session.add(
        Event(
            actor=actor or "system",
            kind="node_moved_pool",
            payload={"node": node.name, "from_pool": old_pool_name, "to_pool": target_pool.name},
        )
    )
    session.flush()
    return node


# -- Serialization & Preflight -----------------------------------------------


def _busy_by_node(session: Session, node_ids: list[int]) -> dict[int, int]:
    if not node_ids:
        return {}
    busy: dict[int, int] = {}
    for rn in session.scalars(
        select(RunNode)
        .join(Run, Run.id == RunNode.run_id)
        .where(
            RunNode.node_id.in_(node_ids),
            Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
        )
    ).all():
        if rn.node_id is not None:
            busy[rn.node_id] = busy.get(rn.node_id, 0) + len(rn.gpu_indices or [])
    return busy


def node_summary(
    session: Session, node: Node, *, busy_map: dict[int, int] | None = None
) -> dict[str, Any]:
    busy = busy_map if busy_map is not None else _busy_by_node(session, [node.id])
    held = len(alloc_book.taken_on(session, node))
    in_use = max(busy.get(node.id, 0), held)
    ready = (
        node.state != NodeState.AWAY.value
        and not node.needs_attention
        and accepts_new_work(node)
        and not lease_expired(node)
        and not capacity_problem(node, 1)
    )
    return {
        "id": node.id,
        "pool_id": node.pool_id,
        "pool_name": node.pool.name if node.pool is not None else "",
        "cluster_id": node.cluster_id,
        "cluster_name": (
            node.pool.cluster.name
            if node.pool is not None and node.pool.cluster is not None
            else ""
        ),
        "name": node.name,
        "host": node.host,
        "data_host": node.data_host or "",
        "nccl_ifname": node.nccl_ifname or "",
        "gpu_type": node.gpu_type,
        "gpu_count": int(node.gpu_count or 0),
        "capacity_issue": node.capacity_issue,
        "node_gpu_total": node.node_gpu_total,
        "gpus_free": min(max(0, int(node.gpu_count or 0) - in_use), node.gpu_free)
        if node.gpu_free is not None else (
            0 if node.driver == "k8s" else max(0, int(node.gpu_count or 0) - in_use)
        ),
        "gpus_busy": in_use,
        "gpu_free": node.gpu_free,
        "node_count": node.node_count,
        "node_gpu_max": node.node_gpu_max,
        "capacity_checked_at": node.capacity_checked_at,
        "launch_kind": (
            node.pool.cluster.workload_kind if node.driver == "k8s" else node.driver
        ),
        "driver": node.driver,
        "node_selector": node.node_selector or "",
        "state": node.state,
        "ready": ready,
        "needs_attention": bool(node.needs_attention),
        "attention_reason": node.attention_reason or "",
        "lease_state": node.lease_state,
        "lease_holder": node.lease_holder or "",
        "lease_due_at": node.lease_due_at.isoformat() if node.lease_due_at else None,
        "notes": node.notes or "",
    }


def pool_out(session: Session, pool: Pool) -> dict[str, Any]:
    nodes = pool_nodes(session, pool.id, include_away=True)
    busy = _busy_by_node(session, [n.id for n in nodes])
    out_nodes = [node_summary(session, n, busy_map=busy) for n in nodes]
    gangs_out = []
    for gname, gnodes in pool_gangs(session, pool):
        blockers = gang_blockers(session, gnodes)
        gangs_out.append({
            "name": gname,
            "nodes": [n.name for n in gnodes],
            "node_ids": [n.id for n in gnodes],
            "members": [
                {"node_id": n.id, "node": n.name, "rank": i, "is_master": i == 0,
                 "data_host": n.data_host or n.host, "nccl_ifname": n.nccl_ifname}
                for i, n in enumerate(gnodes)
            ],
            "size": len(gnodes),
            "deployable": not blockers,
            "blockers": blockers,
            "lease_warnings": gang_lease_warnings(gnodes),
        })
    cluster = pool.cluster or session.get(Cluster, pool.cluster_id)
    return {
        "id": str(pool.id),
        "pool_id": pool.id,
        "cluster_id": pool.cluster_id,
        "cluster_name": cluster.name if cluster is not None else "",
        "name": pool.name,
        "gpu_type": pool.gpu_type or "",
        "driver": (cluster.driver if cluster is not None else "") or _DEFAULT_DRIVER,
        "node_selector": pool.node_selector or "",
        "gang_mode": pool.gang_mode or GangMode.DYNAMIC.value,
        "gang_groups": list(pool.gang_groups or []),
        "gangs": gangs_out,
        "nccl_env": dict(pool.nccl_env or {}),
        "dist_port": int(pool.dist_port or 0),
        "extra_env": dict(pool.extra_env or {}),
        "extra_volumes": dict(pool.extra_volumes or {}),
        "description": pool.description or "",
        "node_count": len(out_nodes),
        "ready_count": sum(1 for n in out_nodes if n["ready"]),
        "nodes": out_nodes,
        "created_by": pool.created_by or "",
        "created_at": pool.created_at.isoformat() if pool.created_at else None,
        "updated_at": pool.updated_at.isoformat() if pool.updated_at else None,
    }


def weight_hosts(
    node: Node, probes: list[dict[str, Any]], cards: int,
) -> tuple[list[str], str]:
    """Keep weights and requested devices on the same physical host.

    An empty response means the driver has no probe. A driver that did probe
    must establish at least one positive match before we offer the node.
    """
    if not probes:
        return [], ""
    present = [p for p in probes if p.get("present") is True]
    usable = [p for p in present if p.get("cards") is None or p["cards"] >= cards]
    if usable:
        if node.driver != "k8s" or len(usable) == len(probes):
            return [], ""
        names = [str(p["node"]) for p in usable if p.get("node")]
        if not names:
            return [], "could not identify a host with model weights"
        # The custom resource supports one hostname selector but no affinity.
        return (names[:1] if node.pool.cluster.workload_kind == "custom" else names), ""
    if present:
        return [], f"hosts with model weights have fewer than {cards} requested cards"
    if all(p.get("present") is False for p in probes):
        return [], "model weights not found on node"
    return [], "could not confirm model weights presence"


def preflight_pool(
    nodes: list[Node],
    *,
    model_path: str = "",
    images: list[str] | tuple[str, ...] = (),
    min_cards: int = 0,
    nodes_count: int = 1,
    gang_name: str = "",
    max_gpus: int | None = None,
    allow_busy: bool = False,
) -> dict[str, Any]:
    """Run preconditions across every candidate node in a pool (or node pin):
    strict homogeneity check, availability/lease health, card capacity, model
    weights presence, and configured images."""
    pool_ids = {n.pool_id for n in nodes}
    homogeneous = len(pool_ids) <= 1
    homogeneity_error = "" if homogeneous else "each run must fit inside one pool"

    checked_after = now() - timedelta(seconds=CAPACITY_REFRESH_SECONDS)
    image_probe = next((img.strip() for img in images if str(img).strip()), "")
    rows: list[dict[str, Any]] = []
    for n in nodes:
        checks: list[dict[str, Any]] = []
        if n.state == NodeState.AWAY.value:
            checks.append({"key": "availability", "status": "fail", "detail": "node is away"})
        elif n.needs_attention:
            checks.append({
                "key": "availability",
                "status": "fail",
                "detail": f"quarantined: {n.attention_reason or 'needs attention'}",
            })
        elif not accepts_new_work(n):
            checks.append({
                "key": "availability",
                "status": "fail",
                "detail": "draining for hand-back",
            })
        elif lease_expired(n):
            checks.append({
                "key": "availability",
                "status": "fail",
                "detail": "lease hand-over is past due",
            })
        else:
            checks.append({"key": "availability", "status": "pass", "detail": "ready for work"})

        if nodes_count > 1 and effective_driver(n) != "ssh_docker":
            checks.append({"key": "topology", "status": "fail",
                           "detail": "multi-node launch requires an SSH pool"})

        if min_cards > 0:
            # A draft may queue for a healthy Kubernetes node that currently
            # lacks free cards. Keep unknown capacity and failed probes blocking.
            check_size_only = (
                allow_busy and n.driver == "k8s" and not n.capacity_issue
                and n.gpu_free is not None and n.gpu_free >= 0
            )
            problem, limit = _capacity_check(n, min_cards, live=not check_size_only)
            detail = (f"fits {min_cards} cards, availability checked at allocation"
                      if check_size_only else f"{min_cards} cards available")
            check: dict[str, Any] = {
                "key": "capacity", "status": "fail" if problem else "pass",
                "detail": problem or detail,
            }
            if n.driver == "k8s" and not check_size_only:
                # A failed probe clears gpu_free but can leave the previous timestamp.
                known = n.gpu_free is not None and n.gpu_free >= 0 and not n.capacity_issue
                checked = as_utc(n.capacity_checked_at) if known else None
                check["capacity_checked_at"] = checked.isoformat() if checked else None
                if known and (checked is None or checked <= checked_after):
                    check.update(
                        status="fail", refresh_required=True, gpu_free=None,
                        detail="No recent GPU reading. Please refresh capacity and retry.",
                    )
                else:
                    check["gpu_free"] = n.gpu_free if known and n.gpu_count else None
                    # A selector can have more free GPUs than any one node can host.
                    if known and limit is not None and limit < n.gpu_free:
                        check["per_node_limit"] = limit
            checks.append(check)

        if model_path:
            try:
                driver = get_driver(effective_driver(n), cluster_id=n.cluster_id)
                probe_nodes = driver.model_presence(
                    MachineInfo.of(n), image=image_probe, model_path=model_path
                )
                _, problem = weight_hosts(n, probe_nodes, min_cards)
                if problem:
                    status, detail = "fail", problem
                elif not probe_nodes:
                    status, detail = "warn", "driver does not support probing model weights"
                else:
                    status, detail = "pass", f"{model_path} present"
            except Exception as exc:  # noqa: BLE001
                status, detail = "fail", f"weights check error: {str(exc)[:200]}"
            checks.append({"key": "weights", "status": status, "detail": detail})

        if images:
            drv = effective_driver(n)
            if drv == "k8s":
                checks.append({
                    "key": "images",
                    "status": "pass",
                    "detail": f"{len(images)} image(s) pulled cluster-side by k8s",
                })
            else:
                checks.append({
                    "key": "images",
                    "status": "pass",
                    "detail": f"{len(images)} image(s) configured for {drv}",
                })

        node_ok = all(c["status"] != "fail" for c in checks)
        rows.append({
            "node": n.name,
            "node_id": n.id,
            "pool_id": n.pool_id,
            "gpu_type": n.gpu_type,
            "gpu_count": int(n.gpu_count or 0),
            "driver": effective_driver(n),
            "ok": node_ok,
            "checks": checks,
        })

    groups = placement_groups(
        [n for n, row in zip(nodes, rows, strict=True) if row["ok"]],
        nodes_count=nodes_count, gang_name=gang_name,
    )
    total = min_cards * nodes_count
    within_budget = max_gpus is None or total <= max_gpus
    ok = bool(groups) and within_budget
    return {
        "ok": ok,
        "all_ok": ok and all(r["ok"] for r in rows),
        "nodes_count": nodes_count, "cards_per_node": min_cards, "total_cards": total,
        "within_budget": within_budget,
        "choices": [{"pool_id": members[0].pool_id, "gang_name": name,
                     "node_ids": [n.id for n in members]} for name, members in groups],
        "homogeneous": homogeneous,
        "homogeneity_error": homogeneity_error,
        "nodes": rows,
    }
