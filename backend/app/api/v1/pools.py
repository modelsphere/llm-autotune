"""Unified Pools API (/api/v1/pools) under strict Cluster -> Pool -> Node containment."""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError
from app.control import pools as pool_book
from app.core.auth import Principal, get_principal, require_admin_principal
from app.db.base import get_async_session
from app.db.models import (
    JOB_TERMINAL,
    Allocation,
    AllocationStatus,
    Campaign,
    CampaignStatus,
    Event,
    GangMode,
    Job,
    Node,
    Pool,
)
from app.hardware import coerce_gpu_type

router = APIRouter(prefix="/pools", tags=["Pools"])


def _gpu_type(body: dict[str, Any]) -> str:
    # Pool card types must match the vocabulary used for Track placement.
    # CPU-only pools are a separate supported resource (e.g. isolated Arena checks).
    raw = str(body.get("gpu_type") or "").strip()
    if raw.upper() == "CPU":
        return "CPU"
    try:
        return coerce_gpu_type(raw)
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc),
                       [{"path": "/gpu_type", "message": str(exc)}]) from exc


def _refused(exc: pool_book.PlacementRefused) -> ApiError:
    return ApiError(exc.status, exc.code, str(exc), exc.problems)


def _get_or_404(session: Session, pool_ref: str) -> Pool:
    pool = pool_book.resolve_pool(session, pool_ref)
    if pool is None:
        raise ApiError(404, "not_found", f"no pool {pool_ref!r}")
    return pool


@router.get("", summary="List pools in the Cluster -> Pool -> Node hierarchy")
async def list_pools(
    cluster_id: int | None = Query(None),
    gpu_type: str | None = Query(None),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        query = select(Pool).order_by(Pool.cluster_id, Pool.name, Pool.id)
        if cluster_id is not None:
            query = query.where(Pool.cluster_id == cluster_id)
        if gpu_type:
            query = query.where(Pool.gpu_type == gpu_type)
        rows = list(session.scalars(query).all())
        return {"items": [pool_book.pool_out(session, p) for p in rows]}

    return await db.run_sync(_list)


@router.post("", status_code=201, summary="Create a homogeneous pool inside a cluster")
async def create_pool(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    cluster_ref = (
        body.get("cluster_id") if body.get("cluster_id") is not None else body.get("cluster")
    )
    if cluster_ref is None or str(cluster_ref).strip() == "":
        raise ApiError(
            422,
            "invalid",
            "a pool must belong to a cluster",
            [{"path": "/cluster_id", "message": "required"}],
        )

    def _create(session: Session) -> int:
        try:
            pool = pool_book.create_pool(
                session,
                cluster_ref=cluster_ref,
                name=str(body.get("name") or ""),
                gpu_type=_gpu_type(body),
                node_selector=str(body.get("node_selector") or ""),
                gang_mode=str(body.get("gang_mode") or GangMode.DYNAMIC.value),
                gang_groups=list(body.get("gang_groups") or []),
                nccl_env=dict(body.get("nccl_env") or {}),
                dist_port=int(body.get("dist_port") or 0),
                extra_env=dict(body.get("extra_env") or {}),
                extra_volumes=dict(body.get("extra_volumes") or {}),
                description=str(body.get("description") or ""),
                actor=principal.actor,
            )
            return pool.id
        except pool_book.PlacementRefused as exc:
            raise _refused(exc) from exc

    pool_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: pool_book.pool_out(s, s.get(Pool, pool_id)))


@router.post("/preflight", summary="Preflight a {pool, nodes} placement pin")
async def preflight_placement(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    pool_ref = body.get("pool") if body.get("pool") is not None else body.get("pool_id")
    try:
        return await _preflight(db, body, pool_ref)
    except pool_book.PlacementRefused as exc:
        raise _refused(exc) from exc


async def _preflight(db: AsyncSession, body: dict, pool_ref):
    node_refs = body.get("nodes", body.get("pinned_node_ids", body.get("node_ids", [])))
    if not isinstance(node_refs, list):
        raise ApiError(422, "invalid", "nodes must be a list")
    shape = pool_book.placement_shape(body, default_cards=0)

    def _load(session: Session):
        try:
            pool, pinned = pool_book.resolve_placement(
                session, pool_ref=pool_ref, node_refs=node_refs
            )
        except pool_book.PlacementRefused as exc:
            raise _refused(exc) from exc
        assert pool is not None
        return pool, pinned or pool_book.pool_nodes(session, pool.id, include_away=True)

    pool, nodes = await db.run_sync(_load)
    images = [str(i) for i in body.get("images") or []]
    model = str(body.get("model_path") or "")

    def _inspect():
        result = pool_book.preflight_pool(
            nodes, model_path=model, images=images, min_cards=shape.cards_per_node,
            nodes_count=shape.nodes_count, gang_name=shape.gang_name, max_gpus=shape.max_gpus,
        )
        if shape.gang_name and pool.driver == "ssh_docker" and result["choices"]:
            from app.control.launch import preflight

            ordered = {n.id: n for n in nodes}
            ranked = [(i, pool_book.MachineInfo.of(ordered[nid]))
                      for i, nid in enumerate(result["choices"][0]["node_ids"])]
            checks = preflight.inspect_group(
                pool_book.get_driver(pool.driver, cluster_id=pool.cluster_id), ranked,
                image=images[0] if images else "", model_path=model,
                volumes=pool.extra_volumes or {}, service_port=28200, nccl_env=pool.nccl_env or {},
            )
            by_name = {v["machine"]: v for v in checks}
            for item in result["nodes"]:
                if item["node"] in by_name:
                    report = by_name[item["node"]]
                    item["checks"].extend(report["checks"])
                    item["ok"] = item["ok"] and report["ok"]
            if not all(row["ok"] for row in checks):
                result.update(ok=False, all_ok=False, choices=[])
        return {"pool": pool.name, **result}

    return await anyio.to_thread.run_sync(_inspect)



@router.get("/{pool_ref}", summary="Get one pool, its nodes, and PP gang topology status")
async def get_pool(
    pool_ref: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    return await db.run_sync(lambda s: pool_book.pool_out(s, _get_or_404(s, pool_ref)))


@router.patch("/{pool_ref}", summary="Edit pool metadata, gang topologies, or interconnect config")
async def update_pool(
    pool_ref: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _update(session: Session) -> int:
        pool = _get_or_404(session, pool_ref)
        if "description" in body and body["description"] is not None:
            pool.description = str(body["description"]).strip()
        if "gpu_type" in body and body["gpu_type"] is not None:
            pool.gpu_type = _gpu_type(body)
        if "node_selector" in body and body["node_selector"] is not None:
            pool.node_selector = str(body["node_selector"]).strip()
        if "gang_mode" in body and body["gang_mode"] is not None:
            mode = str(body["gang_mode"]).strip()
            if mode not in {m.value for m in GangMode}:
                raise ApiError(
                    422,
                    "invalid",
                    f"gang_mode must be 'dynamic' or 'explicit', got {mode!r}",
                    [{"path": "/gang_mode", "message": "invalid"}],
                )
            pool.gang_mode = mode
        if "gang_groups" in body and body["gang_groups"] is not None:
            try:
                groups = pool_book.validate_gang_groups(
                    session, pool.id, list(body["gang_groups"])
                )
            except pool_book.PlacementRefused as exc:
                raise _refused(exc) from exc
            changed = {g["name"] for g in pool.gang_groups or [] if g not in groups}
            if changed:
                campaign = session.scalar(select(Campaign.id).where(
                    Campaign.node_group.in_(changed),
                    Campaign.status.in_((CampaignStatus.ACTIVE, CampaignStatus.SCHEDULED)),
                ))
                job = session.scalar(select(Job.id).where(
                    Job.pool_id == pool.id, Job.gang_name.in_(changed),
                    Job.status.not_in(JOB_TERMINAL),
                ))
                allocation = session.scalar(select(Allocation.id).where(
                    Allocation.pool_id == pool.id, Allocation.gang_name.in_(changed),
                    Allocation.status != AllocationStatus.RELEASED,
                ))
                if campaign or job or allocation:
                    raise ApiError(409, "conflict", "a campaign, job or allocation pins this gang")
            pool.gang_groups = groups
        if "nccl_env" in body and body["nccl_env"] is not None:
            pool.nccl_env = dict(body["nccl_env"])
        if "dist_port" in body and body["dist_port"] is not None:
            pool.dist_port = int(body["dist_port"])
        if "extra_env" in body and body["extra_env"] is not None:
            pool.extra_env = dict(body["extra_env"])
        if "extra_volumes" in body and body["extra_volumes"] is not None:
            pool.extra_volumes = dict(body["extra_volumes"])
        session.add(
            Event(actor=principal.actor, kind="pool_updated", payload={"pool": pool.name})
        )
        return pool.id

    pool_id = await db.run_sync(_update)
    await db.commit()
    return await db.run_sync(lambda s: pool_book.pool_out(s, s.get(Pool, pool_id)))


@router.delete("/{pool_ref}", summary="Delete an empty pool")
async def delete_pool(
    pool_ref: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _delete(session: Session) -> str:
        pool = _get_or_404(session, pool_ref)
        count = (
            session.scalars(select(func.count(Node.id)).where(Node.pool_id == pool.id)).first()
            or 0
        )
        if count > 0:
            raise ApiError(
                409,
                "conflict",
                f"pool {pool.name!r} still contains {count} node(s); move or delete them first",
            )
        name = pool.name
        session.delete(pool)
        session.add(
            Event(actor=principal.actor, kind="pool_deleted", payload={"pool": name})
        )
        return name

    name = await db.run_sync(_delete)
    await db.commit()
    return {"removed": name}


@router.post("/{pool_ref}/preflight", summary="Run preconditions check across nodes in a pool")
async def preflight_pool_route(
    pool_ref: str,
    body: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    try:
        return await _preflight(db, body, pool_ref)
    except pool_book.PlacementRefused as exc:
        raise _refused(exc) from exc
