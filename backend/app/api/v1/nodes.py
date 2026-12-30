"""Unified Nodes API (/api/v1/nodes) under strict Cluster -> Pool -> Node containment.

Every Node belongs to exactly one Pool (`pool_id NOT NULL`). Moving a node to
another Pool in the same Cluster is live-safe: in-flight runs finish undisturbed.
Includes node lease lifecycle (`POST /nodes/{ref}/lease`, `POST /nodes/{ref}/lease/end`),
quarantine clear (`POST /nodes/{ref}/clear-attention`), and driver smoke tests.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError
from app.control import pools as pool_book
from app.control.launch import MachineInfo, get_driver
from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator.lifecycle import (
    STEPS,
    describe,
    describe_all,
    live_runs_on,
    node_has_live_session,
    now,
    readiness,
    returnable_at,
    teardown_pending_on,
)
from app.core.auth import Principal, get_principal, require_admin_principal
from app.core.config import get_settings
from app.db.base import get_async_session
from app.db.models import (
    JOB_TERMINAL,
    Allocation,
    AllocationStatus,
    Campaign,
    CampaignStatus,
    Event,
    Job,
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
        "lease_deadline_at": node.lease_deadline_at.isoformat() if node.lease_deadline_at else None,
        "live_runs": [
            {"run_id": r.id, "job_id": r.job_id, "campaign_id": r.campaign_id, "status": r.status}
            for r in live_runs_on(session, node)
        ],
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
    include_lifecycle: bool = Query(False),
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
        if include_lifecycle:
            return {"items": [_node_detail(session, n) for n in rows]}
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


def _check_edit(session: Session, node: Node, *, removal: bool = False) -> None:
    pins = [
        c.name for c in session.scalars(select(Campaign).where(
            Campaign.status.in_((CampaignStatus.ACTIVE, CampaignStatus.SCHEDULED))
        )) if node.name in (c.machine_names or [])
    ]
    if pins:
        raise ApiError(
            409, "conflict", f"running or scheduled campaigns name this node: {', '.join(pins)}"
        )
    if (node.state == NodeState.RESERVED or live_runs_on(session, node)
            or teardown_pending_on(session, node) or node_has_live_session(session, node)
            or alloc_book.held_on(session, node)):
        raise ApiError(409, "conflict", "a live run, teardown or allocation holds this node")
    if removal:
        for gang in node.pool.gang_groups or []:
            if node.name in gang.get("nodes", []):
                raise ApiError(
                    409, "conflict", f"remove this node from node group {gang['name']} first"
                )
        for ids in session.scalars(select(Job.node_ids).where(Job.status.not_in(JOB_TERMINAL))):
            if node.id in (ids or []):
                raise ApiError(409, "conflict", "a queued or active job pins this node")
        for ids in session.scalars(select(Allocation.node_ids).where(
            Allocation.status != AllocationStatus.RELEASED
        )):
            if node.id in (ids or []):
                raise ApiError(409, "conflict", "an allocation pins this node")


def _positive(value, label: str, key: str, upper: int = 65535) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= upper:
        raise ApiError(422, "invalid", f"{label} must be an integer between 1 and {upper}",
                       [{"path": f"/{key}", "message": "out of range"}])
    return value


def _check_host(host: str, pool: Pool) -> None:
    if pool.driver == "ssh_docker" and not host.strip():
        raise ApiError(422, "invalid", "an SSH node requires a host",
                       [{"path": "/host", "message": "required"}])


async def _probe(db: AsyncSession, node: Node) -> dict[str, Any]:
    info = MachineInfo.of(node)
    checked_at = node.capacity_checked_at
    try:
        driver = get_driver(info.driver or "ssh_docker", cluster_id=info.cluster_id)
        probe = await anyio.to_thread.run_sync(driver.probe_capacity, info)
    except Exception as exc:
        if info.driver == "k8s":
            # Invalidate the failed reading even on HTTP 502. A concurrent
            # refresh may already have saved a newer one while we waited.
            await db.refresh(node, with_for_update={"of": Node})
            if node.capacity_checked_at == checked_at and MachineInfo.of(node) == info:
                record_capacity(node, {"supported": False})
                await db.commit()
        raise ApiError(502, "probe_failed", f"unable to read capacity: {exc}") from exc
    await db.refresh(node)
    if MachineInfo.of(node) != info:
        raise ApiError(409, "conflict", "Node changed during probe, refresh and retry")
    types = sorted(set(probe.get("gpu_types") or []))
    if len(types) > 1:
        raise ApiError(409, "conflict", f"different GPU types ({', '.join(types)})")
    detected = probe.get("gpu_type") or (types[0] if types else None)
    if detected and node.gpu_type and detected != node.gpu_type:
        raise ApiError(409, "conflict", "Detected GPU type differs from this pool")
    if detected and not node.gpu_type:
        # The automatically registered local pool has no product until its first probe.
        pool = await db.scalar(select(Pool).where(Pool.id == node.pool_id)
                               .with_for_update().execution_options(populate_existing=True))
        if pool.gpu_type and pool.gpu_type != detected:
            raise ApiError(409, "conflict", "Pool type changed during probe")
        pool.gpu_type = detected
    record_capacity(node, probe)
    return probe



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
        _check_host(str(body.get("host") or ""), pool)
        if any(k in body for k in ("driver", "cluster_id", "gpu_type")):
            raise ApiError(
                422, "invalid", "driver, cluster_id and gpu_type are inherited from the pool"
            )
        lease_now = bool(body.get("lease", True))
        node = Node(
            pool_id=pool.id,
            name=name,
            host=str(body.get("host") or "").strip(),
            ssh_user=str(body.get("ssh_user") or "root").strip() or "root",
            ssh_port=_positive(body.get("ssh_port", 22), "SSH port", "ssh_port"),
            gpu_count=_positive(body.get("gpu_count"), "GPU count", "gpu_count"),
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
        if any(k in body for k in ("driver", "cluster_id", "gpu_type")):
            raise ApiError(
                422, "invalid", "driver, cluster_id and gpu_type are inherited from the pool"
            )
        if body.get("name", node.name) != node.name:
            raise ApiError(409, "conflict", "node name is immutable or already taken")
        if any(
            k in body and getattr(node, k) != body[k]
            for k in (
                "host",
                "ssh_user",
                "ssh_port",
                "gpu_count",
                "node_selector",
                "data_host",
                "nccl_ifname",
            )
        ):
            _check_edit(session, node)
        _check_host(str(body.get("host", node.host) or ""), node.pool)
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
            node.ssh_port = _positive(body["ssh_port"], "SSH port", "ssh_port")
        if "gpu_count" in body and body["gpu_count"] is not None:
            node.gpu_count = _positive(body["gpu_count"], "GPU count", "gpu_count")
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
        _check_edit(session, node, removal=True)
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
    candidate = await db.run_sync(lambda s: _get_or_404(s, node_ref))
    if candidate.lease_state == LeaseState.DRAINING:
        raise ApiError(409, "conflict", "node is being handed back")
    if candidate.driver == "k8s":
        await _probe(db, candidate)

    def _lease(session: Session) -> int:
        node = _get_or_404(session, node_ref)
        if node.lease_state == LeaseState.DRAINING:
            raise ApiError(409, "conflict", "node is being handed back")
        if "gpu_count" in body:
            if node.driver == "k8s":
                raise ApiError(422, "invalid", "Kubernetes reports node capacity")
            _check_edit(session, node)
            node.gpu_count = _positive(body["gpu_count"], "GPU count", "gpu_count")
        due_at = body.get("due_at")
        if isinstance(due_at, str) and due_at.strip():
            try:
                node.lease_due_at = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ApiError(422, "invalid", "invalid due_at") from exc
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
        if node.lease_state not in (LeaseState.ACTIVE, LeaseState.DRAINING):
            raise ApiError(409, "conflict", "node has no current lease")
        node.lease_state = LeaseState.DRAINING.value
        node.lease_end_mode = mode
        if deadline_seconds is not None:
            node.lease_deadline_at = now() + timedelta(seconds=_positive(
                deadline_seconds, "deadline", "deadline_seconds", 31_536_000
            ))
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
    stream: bool = Query(False),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    node = await db.run_sync(lambda s: _get_or_404(s, node_ref))
    info = MachineInfo.of(node)
    driver_name, name, gpu_type, pod = node.driver, node.name, node.gpu_type, probe_pod
    driver = get_driver(driver_name, cluster_id=info.cluster_id)

    def run(progress=None) -> dict:
        try:
            result = driver.smoke_test(info, probe_pod=pod, progress=progress)
        except Exception as exc:  # noqa: BLE001 — the test is the report, never a 500
            result = {"supported": True, "ok": False, "checks": [
                {"name": "driver", "status": "fail", "detail": f"smoke test crashed: {exc}"},
            ]}
            if progress:
                progress({"event": "step", **result["checks"][0], "ms": 0})
        # Not a reachability question, but the reason a machine that works can
        # still not be picked: whatever matches machines by card type skips it.
        if result.get("supported") and not gpu_type:
            check = {
                "name": "card type",
                "status": "warn",
                "detail": "Choose a GPU type for the pool",
                "ms": 0,
            }
            result["checks"].append(check)
            if progress:
                progress({"event": "step", **check})
        return result

    async def record(result: dict) -> dict:
        db.add(Event(
            actor=principal.actor,
            kind="node_smoke_tested",
            payload={"node": name, "pod": pod, **result},
        ))
        await db.commit()
        return {"node": name, "driver": driver_name, **result}

    if not stream:
        result = await anyio.to_thread.run_sync(run)
        if not result.get("supported"):
            raise ApiError(409, "conflict", f"the {driver_name} substrate has no smoke test")
        return await record(result)

    async def events():
        send, receive = anyio.create_memory_object_stream[dict](max_buffer_size=256)
        token = anyio.lowlevel.current_token()

        def progress(event: dict) -> None:
            anyio.from_thread.run_sync(send.send_nowait, event, token=token)

        async def worker() -> None:
            async with send:
                result = await anyio.to_thread.run_sync(lambda: run(progress))
                if not result.get("supported"):
                    result = {**result, "ok": False, "checks": [{
                        "name": "driver", "status": "fail",
                        "detail": f"the {driver_name} substrate has no smoke test",
                    }]}
                await send.send({"event": "done", **(await record(result))})

        async with anyio.create_task_group() as tg, receive:
            tg.start_soon(worker)
            async for event in receive:
                yield json.dumps(event) + "\n"

    return StreamingResponse(
        events(), media_type="application/x-ndjson",
        # Each line as it is written: nginx would otherwise hold the answer
        # back until the test is over.
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )


@router.post("/{node_ref}/probe-capacity", summary="Refresh node capacity")
async def probe_capacity(
    node_ref: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(require_admin_principal),
):
    node = await db.run_sync(lambda s: _get_or_404(s, node_ref))
    probe = await _probe(db, node)
    await db.commit()
    return {"node": await db.run_sync(lambda s: pool_book.node_summary(s, node)), "probe": probe}
