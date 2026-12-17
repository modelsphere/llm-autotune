"""Unified, live-editable homogeneous machine pools shared across Workspaces,
Hub Tracks, and Arena Tournaments.

Unlike a `MachineGroup` (a multi-node gang deployed across all members at once),
a `MachinePool` is an ANY-OF set of interchangeable machines of one card type
and substrate. Machines may be added or removed while Workspaces, Jobs, Tracks,
or Tournaments are live: in-flight runs finish undisturbed, while newly queued
work picks from the current pool membership.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.control.launch import MachineInfo, get_driver
from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator.lifecycle import accepts_new_work, lease_expired, now
from app.db.models import (
    TERMINAL_RUN_STATES,
    Event,
    Machine,
    MachinePool,
    MachinePoolMember,
    MachineState,
    Run,
    RunNode,
)

_DEFAULT_DRIVER = "ssh_docker"


class PoolRefused(ValueError):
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


def effective_driver(machine: Machine) -> str:
    return (machine.driver or _DEFAULT_DRIVER).strip()


def validate_homogeneous(
    machines: list[Machine],
    *,
    expected_gpu_type: str = "",
    expected_driver: str = "",
    expected_cluster_id: int | None = None,
    enforce_cluster: bool = False,
) -> tuple[str, str, int | None]:
    """Verify every machine in `machines` is interchangeable: same card type,
    same substrate driver, and same cluster. Returns `(gpu_type, driver, cluster_id)`."""
    if not machines:
        return expected_gpu_type, expected_driver, expected_cluster_id

    gpu_types = {(m.gpu_type or "") for m in machines}
    if expected_gpu_type:
        gpu_types.add(expected_gpu_type)
    if len(gpu_types) > 1:
        raise PoolRefused(
            "a machine pool must be homogeneous in card type; found "
            + ", ".join(sorted(t or "(unset)" for t in gpu_types)),
            [{"path": "/machines", "message": "mixed card types"}],
        )

    drivers = {effective_driver(m) for m in machines}
    if expected_driver:
        drivers.add(expected_driver)
    if len(drivers) > 1:
        raise PoolRefused(
            "a machine pool must use one substrate driver; found " + ", ".join(sorted(drivers)),
            [{"path": "/machines", "message": "mixed drivers"}],
        )

    clusters = {m.cluster_id for m in machines}
    if enforce_cluster:
        clusters.add(expected_cluster_id)
    if len(clusters) > 1:
        raise PoolRefused(
            "a machine pool must live in one cluster; found "
            + ", ".join(sorted(str(c) if c is not None else "default" for c in clusters)),
            [{"path": "/machines", "message": "mixed clusters"}],
        )

    return (
        next(iter(gpu_types)),
        next(iter(drivers)),
        next(iter(clusters)),
    )


def resolve_pool(session: Session, ref: int | str) -> MachinePool | None:
    if isinstance(ref, int) or str(ref).isdigit():
        found = session.get(MachinePool, int(str(ref)))
        if found is not None:
            return found
    return session.scalars(select(MachinePool).where(MachinePool.name == str(ref))).first()


def pool_members(session: Session, pool_id: int) -> list[Machine]:
    return list(
        session.scalars(
            select(Machine)
            .join(MachinePoolMember, MachinePoolMember.machine_id == Machine.id)
            .where(MachinePoolMember.pool_id == pool_id)
            .order_by(Machine.name, Machine.id)
        ).all()
    )


def resolve_candidates(
    session: Session,
    *,
    pool_id: int | None = None,
    machine_names: list[str] | None = None,
    machine_ids: list[int] | None = None,
    gpu_type: str = "",
    include_away: bool = False,
) -> list[Machine]:
    """Resolve live candidate `Machine` rows for a pool, inline list, or card type.

    Precedence: `pool_id` -> `machine_ids` -> `machine_names` -> all matching `gpu_type`.
    Deleted machines are silently skipped so live removal never breaks scheduling.
    """
    if pool_id is not None:
        machines = pool_members(session, pool_id)
    elif machine_ids:
        machines = list(
            session.scalars(
                select(Machine)
                .where(Machine.id.in_(list(machine_ids)))
                .order_by(Machine.name, Machine.id)
            ).all()
        )
    elif machine_names:
        by_name = {
            m.name: m
            for m in session.scalars(
                select(Machine).where(Machine.name.in_(list(machine_names)))
            ).all()
        }
        machines = [by_name[n] for n in machine_names if n in by_name]
    else:
        query = select(Machine).order_by(Machine.name, Machine.id)
        if gpu_type:
            query = query.where(Machine.gpu_type == gpu_type)
        machines = list(session.scalars(query).all())

    if gpu_type:
        machines = [m for m in machines if (m.gpu_type or "") == gpu_type]
    if not include_away:
        machines = [m for m in machines if m.state != MachineState.AWAY.value]
    return machines


def load_machines_by_names(session: Session, names: list[str]) -> list[Machine]:
    cleaned = [n.strip() for n in names if n and n.strip()]
    deduped = list(dict.fromkeys(cleaned))
    if not deduped:
        return []
    found = {
        m.name: m
        for m in session.scalars(select(Machine).where(Machine.name.in_(deduped))).all()
    }
    missing = [n for n in deduped if n not in found]
    if missing:
        raise PoolRefused(
            f"unknown machine(s): {', '.join(missing)}",
            [{"path": "/machines", "message": f"unknown: {', '.join(missing)}"}],
            code="not_found",
            status=404,
        )
    return [found[n] for n in deduped]


def create_pool(
    session: Session,
    *,
    name: str,
    machine_names: list[str],
    description: str = "",
    actor: str = "",
    gpu_type: str = "",
) -> MachinePool:
    clean_name = name.strip()
    if not clean_name:
        raise PoolRefused("a machine pool needs a name", [{"path": "/name", "message": "required"}])
    if session.scalars(select(MachinePool).where(MachinePool.name == clean_name)).first():
        raise PoolRefused(
            f"machine pool {clean_name!r} already exists",
            [{"path": "/name", "message": "already exists"}],
            code="conflict",
            status=409,
        )
    machines = load_machines_by_names(session, machine_names)
    resolved_gpu, resolved_driver, resolved_cluster = validate_homogeneous(
        machines, expected_gpu_type=gpu_type
    )
    pool = MachinePool(
        name=clean_name,
        gpu_type=resolved_gpu,
        driver=resolved_driver,
        cluster_id=resolved_cluster,
        description=description.strip(),
        created_by=actor[:128],
    )
    session.add(pool)
    session.flush()
    for m in machines:
        session.add(MachinePoolMember(pool_id=pool.id, machine_id=m.id, added_at=now()))
    session.add(
        Event(
            actor=actor or "system",
            kind="machine_pool_created",
            payload={"pool": pool.name, "machines": [m.name for m in machines]},
        )
    )
    session.flush()
    return pool


def set_pool_members(
    session: Session, pool: MachinePool, machine_names: list[str], *, actor: str = ""
) -> list[Machine]:
    """Replace membership live without blocking on in-flight runs."""
    machines = load_machines_by_names(session, machine_names)
    if machines:
        gpu_type, driver, cluster_id = validate_homogeneous(machines)
        pool.gpu_type = gpu_type
        pool.driver = driver
        pool.cluster_id = cluster_id
    session.execute(delete(MachinePoolMember).where(MachinePoolMember.pool_id == pool.id))
    for m in machines:
        session.add(MachinePoolMember(pool_id=pool.id, machine_id=m.id, added_at=now()))
    pool.updated_at = now()
    session.add(
        Event(
            actor=actor or "system",
            kind="machine_pool_updated",
            payload={"pool": pool.name, "machines": [m.name for m in machines]},
        )
    )
    session.flush()
    return machines


def add_pool_members(
    session: Session, pool: MachinePool, machine_names: list[str], *, actor: str = ""
) -> list[Machine]:
    """Add machines live; enforces homogeneity against existing members."""
    adding = load_machines_by_names(session, machine_names)
    existing = pool_members(session, pool.id)
    combined = list({m.id: m for m in [*existing, *adding]}.values())
    gpu_type, driver, cluster_id = validate_homogeneous(
        combined,
        expected_gpu_type=pool.gpu_type if existing else "",
        expected_driver=pool.driver if existing else "",
        expected_cluster_id=pool.cluster_id if existing else None,
        enforce_cluster=bool(existing),
    )
    pool.gpu_type = gpu_type
    pool.driver = driver
    pool.cluster_id = cluster_id
    existing_ids = {m.id for m in existing}
    added_names: list[str] = []
    for m in adding:
        if m.id not in existing_ids:
            session.add(MachinePoolMember(pool_id=pool.id, machine_id=m.id, added_at=now()))
            added_names.append(m.name)
    pool.updated_at = now()
    if added_names:
        session.add(
            Event(
                actor=actor or "system",
                kind="machine_pool_members_added",
                payload={"pool": pool.name, "added": added_names},
            )
        )
    session.flush()
    return pool_members(session, pool.id)


def remove_pool_member(
    session: Session, pool: MachinePool, machine_name: str, *, actor: str = ""
) -> list[Machine]:
    """Remove a machine live. Never blocks on in-flight runs; those finish undisturbed."""
    machine = session.scalars(select(Machine).where(Machine.name == machine_name)).first()
    if machine is not None:
        session.execute(
            delete(MachinePoolMember).where(
                MachinePoolMember.pool_id == pool.id,
                MachinePoolMember.machine_id == machine.id,
            )
        )
        pool.updated_at = now()
        session.add(
            Event(
                actor=actor or "system",
                kind="machine_pool_member_removed",
                payload={"pool": pool.name, "removed": machine_name},
            )
        )
        session.flush()
    return pool_members(session, pool.id)


def _busy_by_machine(session: Session, machine_ids: list[int]) -> dict[int, int]:
    if not machine_ids:
        return {}
    busy: dict[int, int] = {}
    for node in session.scalars(
        select(RunNode)
        .join(Run, Run.id == RunNode.run_id)
        .where(
            RunNode.machine_id.in_(machine_ids),
            Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
        )
    ).all():
        if node.machine_id is not None:
            busy[node.machine_id] = busy.get(node.machine_id, 0) + len(node.gpu_indices or [])
    return busy


def pool_out(session: Session, pool: MachinePool) -> dict[str, Any]:
    members = pool_members(session, pool.id)
    busy = _busy_by_machine(session, [m.id for m in members])
    out_members = []
    for m in members:
        held = len(alloc_book.taken_on(session, m))
        in_use = max(busy.get(m.id, 0), held)
        ready = (
            m.state != MachineState.AWAY.value
            and not m.needs_attention
            and accepts_new_work(m)
            and not lease_expired(m)
        )
        out_members.append({
            "id": m.id,
            "name": m.name,
            "gpu_type": m.gpu_type or "",
            "gpu_count": int(m.gpu_count or 0),
            "gpus_free": max(0, int(m.gpu_count or 0) - in_use),
            "driver": effective_driver(m),
            "state": m.state,
            "ready": ready,
            "needs_attention": bool(m.needs_attention),
        })
    return {
        "id": str(pool.id),
        "name": pool.name,
        "gpu_type": pool.gpu_type or "",
        "driver": pool.driver or "",
        "cluster_id": pool.cluster_id,
        "description": pool.description or "",
        "machine_count": len(out_members),
        "ready_count": sum(1 for m in out_members if m["ready"]),
        "machines": out_members,
        "created_by": pool.created_by or "",
        "created_at": pool.created_at.isoformat() if pool.created_at else None,
        "updated_at": pool.updated_at.isoformat() if pool.updated_at else None,
    }


def preflight_pool(
    machines: list[Machine],
    *,
    model_path: str = "",
    images: list[str] | tuple[str, ...] = (),
    min_cards: int = 0,
) -> dict[str, Any]:
    """Run shared preconditions across every machine in a pool: homogeneity,
    lease/availability health, card capacity, model weights presence, and image check."""
    homogeneous = True
    homogeneity_error = ""
    try:
        validate_homogeneous(machines)
    except PoolRefused as exc:
        homogeneous = False
        homogeneity_error = str(exc)

    image_probe = next((img.strip() for img in images if str(img).strip()), "")
    rows: list[dict[str, Any]] = []
    for m in machines:
        checks: list[dict[str, Any]] = []
        # 1. Availability & lease health
        if m.state == MachineState.AWAY.value:
            checks.append({"key": "availability", "status": "fail", "detail": "machine is away"})
        elif m.needs_attention:
            checks.append({
                "key": "availability",
                "status": "fail",
                "detail": f"quarantined: {m.attention_reason or 'needs attention'}",
            })
        elif not accepts_new_work(m):
            checks.append({
                "key": "availability",
                "status": "fail",
                "detail": "draining for hand-back",
            })
        elif lease_expired(m):
            checks.append({
                "key": "availability",
                "status": "fail",
                "detail": "lease hand-over is past due",
            })
        else:
            checks.append({"key": "availability", "status": "pass", "detail": "ready for work"})

        # 2. Capacity
        if min_cards > 0:
            if m.gpu_count >= min_cards:
                checks.append({
                    "key": "capacity",
                    "status": "pass",
                    "detail": f"holds {m.gpu_count}x {m.gpu_type or 'card'} (needs {min_cards})",
                })
            else:
                checks.append({
                    "key": "capacity",
                    "status": "fail",
                    "detail": f"holds {m.gpu_count} card(s), needs {min_cards}",
                })

        # 3. Model weights presence
        if model_path:
            try:
                driver = get_driver(effective_driver(m), cluster_id=m.cluster_id)
                nodes = driver.model_presence(
                    MachineInfo.of(m), image=image_probe, model_path=model_path
                )
                answers = [n.get("present") for n in nodes]
                if any(a is True for a in answers):
                    checks.append({
                        "key": "weights",
                        "status": "pass",
                        "detail": f"{model_path} present",
                    })
                elif answers and all(a is False for a in answers):
                    checks.append({
                        "key": "weights",
                        "status": "fail",
                        "detail": f"{model_path} not found on machine",
                    })
                else:
                    checks.append({
                        "key": "weights",
                        "status": "warn",
                        "detail": f"could not confirm {model_path} presence",
                    })
            except Exception as exc:  # noqa: BLE001
                checks.append({
                    "key": "weights",
                    "status": "warn",
                    "detail": f"weights check error: {str(exc)[:200]}",
                })

        # 4. Images (informational / driver-assisted)
        if images:
            drv = effective_driver(m)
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

        machine_ok = all(c["status"] != "fail" for c in checks)
        rows.append({
            "machine": m.name,
            "gpu_type": m.gpu_type or "",
            "gpu_count": int(m.gpu_count or 0),
            "driver": effective_driver(m),
            "ok": machine_ok,
            "checks": checks,
        })

    any_ready = any(r["ok"] for r in rows)
    return {
        "ok": homogeneous and bool(rows) and any_ready,
        "all_ok": homogeneous and bool(rows) and all(r["ok"] for r in rows),
        "homogeneous": homogeneous,
        "homogeneity_error": homogeneity_error,
        "machines": rows,
    }
