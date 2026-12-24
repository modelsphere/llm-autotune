"""Unified Nodes API (/api/v1/nodes) under strict Cluster -> Pool -> Node containment.

Every Node belongs to exactly one Pool (`pool_id NOT NULL`). Moving a node to
another Pool in the same Cluster is live-safe: in-flight runs finish undisturbed.
Includes node lease lifecycle (`POST /nodes/{ref}/lease`, `POST /nodes/{ref}/lease/end`),
quarantine clear (`POST /nodes/{ref}/clear-attention`), and driver smoke tests.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError
from app.control import pools as pool_book
from app.control.launch import MachineInfo, get_driver
from app.control.orchestrator.lifecycle import (
    STEPS,
    describe,
    describe_all,
    now,
    readiness,
    returnable_at,
)
from app.core.auth import Principal, get_principal, require_admin_principal
from app.core.config import get_settings
from app.db.base import get_async_session
from app.db.models import (
    Event,
    LeaseEndMode,
    LeaseState,
    Node,
    NodeState,
    PolicySession,
    Pool,
    Run,
    RunNode,
)
from app.hardware import record_capacity

router = APIRouter(prefix="/nodes", tags=["Nodes"])


def _refused(exc: pool_book.PlacementRefused) -> ApiError:
    return ApiError(exc.status, exc.code, str(exc), exc.problems)


def _get_or_404(session: Session, node_ref: str) -> Node:
    node = pool_book.resolve_node(session, node_ref)
    if node is None:
        raise ApiError(404, "not_found", f"no node {node_ref!r}")
    return node


def _node_detail(session: Session, node: Node) -> dict[str, Any]:
    out = pool_book.node_summary(session, node)
    lc = describe(session, node, getattr(get_settings(), "default_max_run_minutes", 150))
    out.update({
        "ssh_user": node.ssh_user,
        "ssh_port": node.ssh_port,
        "leased_at": node.leased_at.isoformat() if node.leased_at else None,
        "lease_note": node.lease_note or "",
        "lease_end_mode": node.lease_end_mode or "",
        "readiness": readiness(session, node),
        "returnable_at": (
            returnable_at(session, node).isoformat()
            if returnable_at(session, node) is not None
            else None
        ),
        "lifecycle": lc.as_dict(),
    })
    return out


@router.get("", summary="List nodes (optionally filtered by pool, cluster, or GPU type)")
async def list_nodes(
    pool_id: int | None = Query(None),
    cluster_id: int | None = Query(None),
    gpu_type: str | None = Query(None),
    state: str | None = Query(None),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        query = select(Node).join(Pool, Pool.id == Node.pool_id).order_by(Node.name, Node.id)
        if pool_id is not None:
            query = query.where(Node.pool_id == pool_id)
        if cluster_id is not None:
            query = query.where(Pool.cluster_id == cluster_id)
        if gpu_type:
            query = query.where(Pool.gpu_type == gpu_type)
        if state:
            query = query.where(Node.state == state)
        rows = list(session.scalars(query).all())
        busy = pool_book._busy_by_node(session, [n.id for n in rows])
        return {"items": [pool_book.node_summary(session, n, busy_map=busy) for n in rows]}

    return await db.run_sync(_list)


@router.get("/lifecycle", summary="Lifecycle status for every node")
async def nodes_lifecycle(
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _read(session: Session) -> dict[str, Any]:
        items = describe_all(session, getattr(get_settings(), "default_max_run_minutes", 150))
        return {"steps": list(STEPS), "nodes": [i.as_dict() for i in items]}

    return await db.run_sync(_read)


@router.post("", status_code=201, summary="Register a node inside a pool")
async def create_node(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    name = str(body.get("name") or "").strip()
    if not name:
        raise ApiError(
            422, "invalid", "a node needs a name", [{"path": "/name", "message": "required"}]
        )
    pool_ref = body.get("pool_id") if body.get("pool_id") is not None else body.get("pool")
    if pool_ref is None or str(pool_ref).strip() == "":
        raise ApiError(
            422,
            "invalid",
            "a node must belong to a pool",
            [{"path": "/pool_id", "message": "required"}],
        )

    def _create(session: Session) -> int:
        pool = pool_book.resolve_pool(session, pool_ref)
        if pool is None:
            raise ApiError(404, "not_found", f"no pool {pool_ref!r}")
        if session.scalars(select(Node).where(Node.name == name)).first() is not None:
            raise ApiError(409, "conflict", f"node {name!r} already exists")
        lease_now = bool(body.get("lease", True))
        node = Node(
            pool_id=pool.id,
            name=name,
            host=str(body.get("host") or "").strip(),
            ssh_user=str(body.get("ssh_user") or "root").strip() or "root",
            ssh_port=int(body.get("ssh_port") or 22),
            gpu_count=int(body.get("gpu_count") if body.get("gpu_count") is not None else 8),
            node_selector=str(body.get("node_selector") or "").strip(),
            data_host=str(body.get("data_host") or "").strip(),
            nccl_ifname=str(body.get("nccl_ifname") or "").strip(),
            notes=str(body.get("notes") or "").strip(),
            state=NodeState.AVAILABLE.value if lease_now else NodeState.AWAY.value,
            lease_state=LeaseState.ACTIVE.value if lease_now else LeaseState.NONE.value,
            lease_holder=principal.actor if lease_now else "",
            leased_at=now() if lease_now else None,
        )
        session.add(node)
        session.flush()
        session.add(
            Event(
                actor=principal.actor,
                kind="node_created",
                payload={"node": node.name, "pool": pool.name},
            )
        )
        return node.id

    node_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: _node_detail(s, s.get(Node, node_id)))


@router.get("/{node_ref}", summary="Get one node's details and live status")
async def get_node(
    node_ref: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    return await db.run_sync(lambda s: _node_detail(s, _get_or_404(s, node_ref)))


@router.patch("/{node_ref}", summary="Edit node settings or move it to another pool live")
async def update_node(
    node_ref: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _update(session: Session) -> int:
        node = _get_or_404(session, node_ref)
        pool_ref = body.get("pool_id") if "pool_id" in body else body.get("pool")
        if pool_ref is not None and str(pool_ref).strip() != "":
            target = pool_book.resolve_pool(session, pool_ref)
            if target is None:
                raise ApiError(404, "not_found", f"no pool {pool_ref!r}")
            if target.id != node.pool_id:
                try:
                    pool_book.move_node_to_pool(session, node, target, actor=principal.actor)
                except pool_book.PlacementRefused as exc:
                    raise _refused(exc) from exc
        for field in ("host", "ssh_user", "node_selector", "data_host", "nccl_ifname", "notes"):
            if field in body and body[field] is not None:
                setattr(node, field, str(body[field]).strip())
        if "ssh_port" in body and body["ssh_port"] is not None:
            node.ssh_port = int(body["ssh_port"])
        if "gpu_count" in body and body["gpu_count"] is not None:
            node.gpu_count = int(body["gpu_count"])
        node.updated_at = now()
        return node.id

    node_id = await db.run_sync(_update)
    await db.commit()
    return await db.run_sync(lambda s: _node_detail(s, s.get(Node, node_id)))


@router.delete("/{node_ref}", summary="Delete a node (preserves run history)")
async def delete_node(
    node_ref: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _delete(session: Session) -> str:
        node = _get_or_404(session, node_ref)
        name = node.name
        pool = session.get(Pool, node.pool_id)
        if pool is not None:
            updated = []
            for g in pool.gang_groups or []:
                rem = [nm for nm in (g.get("nodes") or []) if nm != name]
                if len(rem) >= 2:
                    updated.append({"name": g["name"], "nodes": rem})
            pool.gang_groups = updated
        session.execute(update(Run).where(Run.node_id == node.id).values(node_id=None))
        session.execute(update(RunNode).where(RunNode.node_id == node.id).values(node_id=None))
        session.execute(
            update(PolicySession).where(PolicySession.node_id == node.id).values(node_id=None)
        )
        session.delete(node)
        session.add(Event(actor=principal.actor, kind="node_deleted", payload={"node": name}))
        return name

    name = await db.run_sync(_delete)
    await db.commit()
    return {"removed": name}


@router.post("/{node_ref}/lease", summary="Lease or renew a node so it accepts work")
async def lease_node(
    node_ref: str,
    body: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _lease(session: Session) -> int:
        node = _get_or_404(session, node_ref)
        due_at = body.get("due_at")
        if isinstance(due_at, str) and due_at.strip():
            node.lease_due_at = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
        elif "due_at" in body and due_at is None:
            node.lease_due_at = None
        if body.get("lease_note") is not None:
            node.lease_note = str(body["lease_note"])
        node.lease_state = LeaseState.ACTIVE.value
        node.lease_holder = principal.actor
        node.leased_at = now()
        node.lease_end_mode = ""
        node.lease_deadline_at = None
        if node.state == NodeState.AWAY.value:
            node.state = NodeState.AVAILABLE.value
        session.add(
            Event(actor=principal.actor, kind="node_leased", payload={"node": node.name})
        )
        return node.id

    node_id = await db.run_sync(_lease)
    await db.commit()
    return await db.run_sync(lambda s: _node_detail(s, s.get(Node, node_id)))


@router.post("/{node_ref}/lease/end", summary="End a node's lease (polite or eager drain)")
async def end_lease(
    node_ref: str,
    body: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    mode = str(body.get("mode") or LeaseEndMode.POLITE.value).strip()
    if mode not in {m.value for m in LeaseEndMode}:
        raise ApiError(422, "invalid", f"mode must be 'polite' or 'eager', got {mode!r}")
    deadline_seconds = body.get("deadline_seconds")

    def _end(session: Session) -> int:
        node = _get_or_404(session, node_ref)
        node.lease_state = LeaseState.DRAINING.value
        node.lease_end_mode = mode
        if deadline_seconds is not None:
            node.lease_deadline_at = now() + timedelta(seconds=int(deadline_seconds))
        else:
            node.lease_deadline_at = None
        session.add(
            Event(
                actor=principal.actor,
                kind="lease_end_requested",
                payload={"node": node.name, "mode": mode},
            )
        )
        return node.id

    node_id = await db.run_sync(_end)
    await db.commit()
    return await db.run_sync(lambda s: _node_detail(s, s.get(Node, node_id)))


@router.post("/{node_ref}/clear-attention", summary="Clear a node's quarantine flag")
async def clear_attention(
    node_ref: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _clear(session: Session) -> int:
        node = _get_or_404(session, node_ref)
        node.needs_attention = False
        node.attention_reason = ""
        node.attention_at = None
        session.add(
            Event(
                actor=principal.actor,
                kind="node_attention_cleared",
                payload={"node": node.name},
            )
        )
        return node.id

    node_id = await db.run_sync(_clear)
    await db.commit()
    return await db.run_sync(lambda s: _node_detail(s, s.get(Node, node_id)))


@router.post("/{node_ref}/smoke-test", summary="Run a driver smoke test against a node")
async def smoke_test_node(
    node_ref: str,
    probe_pod: bool = Query(False),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(require_admin_principal),
):
    info = await db.run_sync(lambda s: MachineInfo.of(_get_or_404(s, node_ref)))
    driver = get_driver(info.driver or "ssh_docker", cluster_id=info.cluster_id)
    return await anyio.to_thread.run_sync(lambda: driver.smoke_test(info, probe_pod=probe_pod))

@router.post("/{node_ref}/probe-capacity", summary="Refresh node capacity")
async def probe_capacity(
    node_ref: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(require_admin_principal),
):
    node = await db.run_sync(lambda s: _get_or_404(s, node_ref))
    info = MachineInfo.of(node)
    driver = get_driver(info.driver or "ssh_docker", cluster_id=info.cluster_id)
    probe = await anyio.to_thread.run_sync(driver.probe_capacity, info)
    await db.refresh(node)
    if MachineInfo.of(node) != info:
        raise ApiError(409, "conflict", "Node changed during probe, refresh and retry")
    if probe.get("gpu_type") and node.gpu_type and probe["gpu_type"] != node.gpu_type:
        raise ApiError(409, "conflict", "Detected GPU type differs from this pool")
    record_capacity(node, probe)
    await db.commit()
    return {"node": await db.run_sync(lambda s: pool_book.node_summary(s, node)), "probe": probe}
