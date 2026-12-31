"""Clusters — the apiservers the platform may launch onto.

Before this, the k8s driver was one cluster per worker: the kubeconfig,
namespace and workload kind were process-wide `AUTOTUNE_K8S_*` settings, so a
second cluster could only be served by pointing the whole worker at it. A
machine now binds to a cluster row, and `AUTOTUNE_K8S_*` is just the DEFAULT
cluster's values (a machine whose `cluster_id` is null).

The kubeconfig is stored encrypted at rest (`app.core.secrets`, keyed off
JWT_SECRET) and is write-only through this API: it goes in as plaintext and
never comes back out.

The probe is the "before you promise a date" step — it answers the questions
that silently produced Pending pods on the first cluster: is the namespace
reachable, can this credential read nodes (capacity probe + endpoint), is the
operator's CRD installed when workload_kind=custom.
"""

from datetime import UTC

import anyio
import yaml
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.control.launch.base import MachineInfo
from app.control.launch.clusters import K8sClusterSettings, invalidate_cluster
from app.control.launch.k8s import K8sDriver, _node_takes_pods
from app.control.launch.k8s_api import forget_transport, get_k8s_api
from app.control.launch.locality import ANOTHER_CLUSTER, same_cluster, unreachable_by_name
from app.core.auth import get_current_user, require_admin
from app.core.config import get_settings
from app.core.secrets import encrypt_secret
from app.db.base import get_async_session
from app.db.models import (
    TERMINAL_RUN_STATES,
    TERMINAL_SESSION_STATES,
    Campaign,
    Cluster,
    Event,
    Node,
    NodeState,
    PolicySession,
    Pool,
    Run,
    RunNode,
    User,
    Workspace,
)
from app.hardware import normalize_gpu_type, record_capacity
from app.schemas.clusters import (
    ClusterIn,
    ClusterOut,
    LocalityIn,
    LocalityOut,
    MachineScope,
    RegisterNodes,
    RegisterPools,
)
from app.workspaces import hosting

router = APIRouter(prefix="/clusters", tags=["clusters"])

_GPU_PRODUCT_LABEL = "nvidia.com/gpu.product"
_HOSTNAME_LABEL = "kubernetes.io/hostname"


def _kubeconfig_namespace(kubeconfig: str, context: str = "") -> str:
    """The namespace the kubeconfig's context (or its current one) names."""
    try:
        doc = yaml.safe_load(kubeconfig) or {}
    except yaml.YAMLError:
        return ""
    if not isinstance(doc, dict):
        return ""
    wanted = context or doc.get("current-context") or ""
    for entry in doc.get("contexts") or []:
        if isinstance(entry, dict) and entry.get("name") == wanted:
            return str((entry.get("context") or {}).get("namespace") or "").strip()
    return ""


def _out(row: Cluster, pool_count: int = 0, node_count: int = 0) -> ClusterOut:
    out = ClusterOut.model_validate(row)
    return out.model_copy(
        update={
            "has_kubeconfig": bool(row.kubeconfig_enc),
            "pool_count": pool_count,
            "node_count": node_count,
            "same_cluster": (
                same_cluster(K8sClusterSettings.from_row(row, get_settings()))
                if (row.driver or "k8s") == "k8s"
                else None
            ),
        }
    )


def _refuse_unreachable(row: Cluster) -> None:
    if (row.driver or "k8s") != "k8s":
        return
    if unreachable_by_name(K8sClusterSettings.from_row(row, get_settings())):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{row.name} cannot reach runs by Service name: {ANOTHER_CLUSTER}",
        )


async def _counts(session: AsyncSession) -> tuple[dict[int, int], dict[int, int]]:
    pool_rows = (
        await session.execute(select(Pool.cluster_id, func.count()).group_by(Pool.cluster_id))
    ).all()
    node_rows = (
        await session.execute(
            select(Pool.cluster_id, func.count(Node.id))
            .join(Node, Node.pool_id == Pool.id)
            .group_by(Pool.cluster_id)
        )
    ).all()
    return ({cid: n for cid, n in pool_rows}, {cid: n for cid, n in node_rows})


async def _get(cluster_id: int, session: AsyncSession, *, lock: bool = False) -> Cluster:
    row = await session.get(Cluster, cluster_id, with_for_update=lock)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such cluster")
    return row


@router.get("", response_model=list[ClusterOut])
async def list_clusters(
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    rows = (await session.execute(select(Cluster).order_by(Cluster.id))).scalars().all()
    p_counts, n_counts = await _counts(session)
    return [_out(row, p_counts.get(row.id, 0), n_counts.get(row.id, 0)) for row in rows]


def _check_workload(row: Cluster, previous_kind: str | None = None) -> None:
    if (row.driver == "k8s" and row.workload_kind == "deployment"
            and previous_kind != "deployment" and not get_settings().k8s_allow_legacy_deployment):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "Deployment is disabled. Register an LLMService cluster instead.",
        )


@router.post("", response_model=ClusterOut, status_code=status.HTTP_201_CREATED)
async def create_cluster(
    body: ClusterIn,
    check: bool = False,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    """Add a cluster. With `check`, probe it first the way a launch will use
    it: one the platform cannot reach is not kept, so a wrong kubeconfig never
    lingers as a cluster nobody can use."""
    clash = (
        await session.execute(select(Cluster).where(Cluster.name == body.name))
    ).scalar_one_or_none()
    if clash is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "cluster name taken")
    data = body.model_dump(exclude={"kubeconfig"})
    if body.driver == "k8s":
        data["namespace"] = body.namespace or _kubeconfig_namespace(body.kubeconfig, body.context)
        if not data["namespace"]:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "the kubeconfig's context names no namespace: give the namespace engine "
                "pods should run in",
            )
    row = Cluster(**data, kubeconfig_enc=encrypt_secret(body.kubeconfig) if body.kubeconfig else "")
    _check_workload(row)
    _refuse_unreachable(row)
    session.add(row)
    await session.flush()
    if check and body.driver == "k8s":
        from datetime import datetime

        cluster = K8sClusterSettings.from_row(row, get_settings())
        result = await anyio.to_thread.run_sync(_probe, cluster)
        forget_transport(row.id)
        if not result["reachable"]:
            await session.rollback()
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                {"message": f"could not reach {body.name} with this kubeconfig; nothing "
                            "was saved", "probe": result},
            )
        row.last_probe = result
        row.last_probe_at = datetime.now(UTC)
    session.add(
        Event(actor=user.username, kind="cluster_added", payload={"name": row.name})
    )
    await session.commit()
    await session.refresh(row)
    return _out(row)


@router.put("/{cluster_id}", response_model=ClusterOut)
async def update_cluster(
    cluster_id: int,
    body: ClusterIn,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    row = await _get(cluster_id, session)
    clash = (
        await session.execute(
            select(Cluster).where(Cluster.name == body.name, Cluster.id != cluster_id)
        )
    ).scalar_one_or_none()
    if clash is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "cluster name taken")
    # Only what the request names: a form that does not show a setting (in_cluster
    # on the platform's own cluster, the deprecated kinds' fields) must not reset
    # it to the schema's default by saving.
    data = body.model_dump(exclude={"kubeconfig"}, exclude_unset=True)
    data["namespace"] = (body.namespace or _kubeconfig_namespace(body.kubeconfig, body.context)
                         or row.namespace)
    moved = [f for f in ("workload_kind", "namespace")
             if data.get(f, getattr(row, f)) != getattr(row, f)]
    if moved:
        live = await _live_work(session, row.id)
        if live["runs"] or live["sessions"]:
            # The platform finds its pods by kind and namespace: changing either
            # under live work would leave those pods holding GPUs, unreachable.
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                {"message": f"cannot change {' and '.join(moved)} of {row.name} while "
                            "it has live work: finish or stop it first",
                 "fields": moved, **live},
            )
    previous_kind = row.workload_kind if row.driver == "k8s" else None
    for field, value in data.items():
        setattr(row, field, value)
    # Empty = keep the stored credential (the form cannot re-send what it never
    # received). Anything non-empty rotates it.
    if body.kubeconfig.strip():
        row.kubeconfig_enc = encrypt_secret(body.kubeconfig)
    try:
        _check_workload(row, previous_kind)
        _refuse_unreachable(row)
    except HTTPException:
        await session.rollback()
        raise
    session.add(
        Event(actor=user.username, kind="cluster_updated", payload={"name": row.name})
    )
    await session.commit()
    await session.refresh(row)
    invalidate_cluster(cluster_id)
    forget_transport(cluster_id)
    p_counts, n_counts = await _counts(session)
    return _out(row, p_counts.get(row.id, 0), n_counts.get(row.id, 0))


async def _live_work(session: AsyncSession, cluster_id: int) -> dict:
    nodes = dict(
        (await session.execute(
            select(Node.id, Node.name)
            .join(Pool, Pool.id == Node.pool_id)
            .where(Pool.cluster_id == cluster_id)
        )).all()
    )
    if not nodes:
        return {"runs": [], "sessions": []}
    done = [s.value for s in TERMINAL_RUN_STATES]
    runs = (
        await session.execute(
            select(Run, Campaign.name)
            .outerjoin(Campaign, Campaign.id == Run.campaign_id)
            .where(Run.node_id.in_(nodes),
                   or_(Run.status.not_in(done), Run.teardown_pending.is_(True)))
            .order_by(Run.id)
        )
    ).all()
    sessions = (
        await session.execute(
            select(PolicySession, Campaign.name)
            .join(Campaign, Campaign.id == PolicySession.campaign_id)
            .where(PolicySession.node_id.in_(nodes),
                   PolicySession.status.not_in([s.value for s in TERMINAL_SESSION_STATES]))
            .order_by(PolicySession.id)
        )
    ).all()
    return {
        "runs": [
            {"id": r.id, "campaign_id": r.campaign_id, "job_id": r.job_id,
             "campaign": name or (f"job {r.job_id}" if r.job_id is not None else ""),
             "node": nodes.get(r.node_id, ""), "status": r.status,
             "teardown_pending": bool(r.teardown_pending),
             "started_at": r.started_at.isoformat() if r.started_at else None}
            for r, name in runs
        ],
        "sessions": [
            {"id": p.id, "campaign_id": p.campaign_id, "campaign": name,
             "node": nodes.get(p.node_id, ""), "status": p.status,
             "started_at": p.started_at.isoformat() if p.started_at else None}
            for p, name in sessions
        ],
    }


@router.get("/{cluster_id}/live")
async def cluster_live_work(
    cluster_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    await _get(cluster_id, session)
    return await _live_work(session, cluster_id)


@router.delete("/{cluster_id}")
async def delete_cluster(
    cluster_id: int,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    row = await _get(cluster_id, session, lock=True)
    conf = await session.run_sync(hosting.settings)
    if hosting.cluster_id(conf.get("cluster")) == row.id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot remove {row.name} while it is used for agent hosting. "
            "Select another cluster in Agent hosting settings first.",
        )
    # Switching the site default does not move existing pods or paused Secrets.
    pending = await session.scalars(
        select(Workspace.hosting).where(Workspace.pod_applied.is_(True))
    )
    if any(
        hosting.cluster_id((state.get(key) or {}).get("cluster")) == row.id
        for state in pending if state
        for key in ("location", "retained_secret")
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot remove {row.name} while workspaces still have agent resources on it. "
            "Stop those workspaces and wait for agent cleanup.",
        )
    p_counts, _ = await _counts(session)
    in_use = p_counts.get(row.id, 0)
    if in_use:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot remove {row.name}: {in_use} pool(s) still belong to it. "
            "Remove its pools first.",
        )
    name = row.name
    await session.delete(row)
    session.add(Event(actor=user.username, kind="cluster_removed", payload={"name": name}))
    await session.commit()
    invalidate_cluster(cluster_id)
    forget_transport(cluster_id)
    return {"removed": name}


def _probe(cluster: K8sClusterSettings) -> dict:
    """Read-only capability check. Blocking k8s calls — run in a worker thread.

    Every failure is a warning, not an exception: the whole point is to report
    what a cluster *cannot* do before a run discovers it."""
    result: dict = {
        "api_mode": cluster.k8s_api_mode,
        "namespace": cluster.k8s_namespace,
        "workload_kind": cluster.k8s_workload_kind,
        "reachable": False,
        "namespace_readable": False,
        "nodes_readable": False,
        "node_count": 0,
        "gpu_types": [],
        "crd_present": None,
        "same_cluster": same_cluster(cluster),
        "warnings": [],
    }
    if unreachable_by_name(cluster):
        result["warnings"].append(f"runs are reached by Service name, but {ANOTHER_CLUSTER}")
    if not cluster.k8s_api_mode or cluster.k8s_api_mode == "unavailable":
        result["warnings"].append("api_mode is 'unavailable' — set it to client")
        return result
    try:
        api = get_k8s_api(cluster)
    except Exception as exc:  # noqa: BLE001 — report, never raise
        result["warnings"].append(f"transport unavailable: {exc}")
        return result

    try:
        pods = api.list("pods")
        result["reachable"] = True
        result["namespace_readable"] = True
        result["pods_visible"] = len(pods)
    except Exception as exc:  # noqa: BLE001
        result["warnings"].append(
            f"cannot list pods in {cluster.k8s_namespace}: {str(exc)[:300]}"
        )

    try:
        nodes = api.list("nodes")
        result["reachable"] = True
        result["nodes_readable"] = True
        result["node_count"] = len(nodes)
        types = set()
        for node in nodes:
            labels = (node.get("metadata") or {}).get("labels") or {}
            canon = normalize_gpu_type(str(labels.get(cluster.k8s_gpu_product_label) or ""))
            if canon:
                types.add(canon)
        result["gpu_types"] = sorted(types)
    except Exception as exc:  # noqa: BLE001
        result["warnings"].append(
            "cannot read nodes (cluster-scoped): capacity probe, endpoint "
            f"derivation and card-type provenance fall back — {str(exc)[:200]}"
        )
        if not cluster.k8s_node_host:
            result["warnings"].append(
                "no node_host set and nodes are unreadable: runs cannot build an "
                "endpoint URL — set node_host to a node/control-plane IP"
            )

    if cluster.k8s_workload_kind == "llmservice":
        from app.control.launch.k8s_api import LLMSVC_RESOURCE

        try:
            api.list(LLMSVC_RESOURCE)
            result["crd_present"] = True
        except Exception as exc:  # noqa: BLE001
            result["crd_present"] = False
            result["warnings"].append(
                f"workload_kind=llmservice but {LLMSVC_RESOURCE} cannot be listed — install "
                f"llm-operator, or grant this credential llmservices ({str(exc)[:160]})"
            )
    if cluster.k8s_workload_kind == "custom":
        cr = f"{cluster.k8s_cr_plural}.{cluster.k8s_cr_group}"
        try:
            api.list(cr)
            result["crd_present"] = True
        except Exception as exc:  # noqa: BLE001
            result["crd_present"] = False
            result["warnings"].append(
                f"workload_kind=custom but {cr} is not installed — use "
                f"'deployment' or install the operator ({str(exc)[:160]})"
            )
    return result


@router.post("/locality", response_model=LocalityOut)
async def cluster_locality(body: LocalityIn, _: User = Depends(require_admin)):
    """Is this kubeconfig's cluster the one AutoTune runs in? For the form,
    before saving: it decides whether runs can be reached by Service name.
    Reads the CA in the kubeconfig only; contacts nothing."""
    from types import SimpleNamespace

    cluster = SimpleNamespace(
        k8s_in_cluster=body.in_cluster, kubeconfig_content=body.kubeconfig,
        k8s_kubeconfig="", k8s_context=body.context,
    )
    return LocalityOut(same_cluster=same_cluster(cluster))


@router.post("/{cluster_id}/probe")
async def probe_cluster(
    cluster_id: int,
    _: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    """Test a cluster the way a launch will use it, and store the result so the
    Resources page can show it without re-probing on every load."""
    from datetime import datetime

    row = await _get(cluster_id, session)
    cluster = K8sClusterSettings.from_row(row, get_settings())
    result = await anyio.to_thread.run_sync(_probe, cluster)
    row.last_probe = result
    row.last_probe_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(row)
    return {"cluster": (await _cluster_out(session, row)).model_dump(mode="json"),
            "probe": result}


async def _cluster_out(session: AsyncSession, row: Cluster) -> ClusterOut:
    p_counts, n_counts = await _counts(session)
    return _out(row, p_counts.get(row.id, 0), n_counts.get(row.id, 0))


# -- the cluster's GPU nodes, as machines ------------------------------------------
#
# A machine on a cluster is one GPU node, pinned by its hostname label: model
# weights live on a node's disk, so a campaign picks the nodes that hold them,
# and the preflight and smoke test answer for that node. Adding a cluster lists
# its GPU nodes; registering one makes it a machine, not yet leased.


def _gpu_nodes(cluster: K8sClusterSettings) -> list[dict]:
    """Every node with GPUs (allocatable, or a GPU product label). Blocking k8s
    calls — run in a worker thread."""
    resource = cluster.k8s_gpu_resource or "nvidia.com/gpu"
    out = []
    for node in get_k8s_api(cluster).list("nodes"):
        meta = node.get("metadata") or {}
        labels = meta.get("labels") or {}
        status_ = node.get("status") or {}
        try:
            count = int((status_.get("allocatable") or {}).get(resource, 0) or 0)
        except (TypeError, ValueError):
            count = 0
        raw_type = str(labels.get(cluster.k8s_gpu_product_label) or "")
        if count <= 0 and not raw_type:
            continue
        name = str(meta.get("name") or "")
        ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                    for c in status_.get("conditions") or [])
        out.append({
            "node": name,
            "hostname": str(labels.get(_HOSTNAME_LABEL) or name),
            "gpu_count": count,
            "gpu_type": normalize_gpu_type(raw_type),
            "gpu_product": raw_type,
            "ready": ready,
            "schedulable": not (node.get("spec") or {}).get("unschedulable"),
            # Ready, and either not cordoned or cordoned for us with the
            # cluster tolerating it: a node our pods can land on.
            "takes_pods": _node_takes_pods(node, cluster),
        })
    return sorted(out, key=lambda n: n["node"])


def _pinned_hostname(node: Node) -> str:
    pairs = dict(
        p.split("=", 1) for p in (node.node_selector or "").split(",") if "=" in p
    )
    return pairs.get(_HOSTNAME_LABEL, "").strip() if len(pairs) == 1 else ""


def _forbidden(text: str) -> bool:
    lowered = text.lower()
    return "forbidden" in lowered or "403" in lowered


async def _nodes_view(row: Cluster, session: AsyncSession) -> dict:
    cluster = K8sClusterSettings.from_row(row, get_settings())
    cluster_pools = (
        await session.execute(select(Pool).where(Pool.cluster_id == row.id))
    ).scalars().all()
    existing_nodes = (
        await session.execute(
            select(Node)
            .join(Pool, Pool.id == Node.pool_id)
            .where(Pool.cluster_id == row.id)
        )
    ).scalars().all()
    try:
        nodes = await anyio.to_thread.run_sync(_gpu_nodes, cluster)
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if _forbidden(text):
            limit = await anyio.to_thread.run_sync(K8sDriver(settings=cluster)._quota_limit)
            return {
                "cluster": row.name, "namespace": row.namespace, "nodes_readable": False,
                "nodes": [], "pools": [], "gone": [],
                "quota": None if limit is None else {"gpus": limit[0], "used": limit[1]},
                "namespace_pool": next(
                    ({"id": p.id, "name": p.name} for p in cluster_pools if not p.node_selector),
                    None,
                ),
            }
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            f"could not read the cluster's nodes: {text[:300]}",
        ) from exc
    by_host = {_pinned_hostname(n): n for n in existing_nodes if _pinned_hostname(n)}
    present = {n["hostname"] for n in nodes}
    pools = _pools_of(nodes, cluster_pools, cluster.k8s_gpu_product_label)
    by_product = {n.effective_node_selector: n for n in existing_nodes if not _pinned_hostname(n)}
    for n in nodes:
        reg = by_host.get(n["hostname"])
        shared = by_product.get(_pool_selector(n["gpu_product"], cluster.k8s_gpu_product_label))
        n["shared_node"] = {"id": shared.id, "name": shared.name} if shared else None
        n["registered_node"] = (
            {"id": reg.id, "name": reg.name, "pool_id": reg.pool_id} if reg else None
        )
    for p in pools:
        members = [n for n in nodes if n["gpu_product"] == p["product"]]
        p["unregistered"] = sum(not (n["registered_node"] or n["shared_node"]) for n in members)
    gone = [
        {"id": n.id, "name": n.name, "hostname": host}
        for host, n in by_host.items() if host not in present
    ]
    return {
        "cluster": row.name, "namespace": row.namespace, "nodes_readable": True,
        "nodes": nodes, "gone": gone, "pools": pools, "quota": None,
        "namespace_pool": None,
    }


def _pool_selector(product: str, product_label: str = _GPU_PRODUCT_LABEL) -> str:
    return f"{product_label}={product}"


def _pools_of(
    nodes: list[dict], existing_pools: list[Pool], product_label: str = _GPU_PRODUCT_LABEL,
) -> list[dict]:
    by_selector = {(p.node_selector or "").replace(" ", ""): p for p in existing_pools}
    pools: dict[str, dict] = {}
    for n in nodes:
        if not n["gpu_product"]:
            continue
        pool = pools.setdefault(n["gpu_product"], {
            "product": n["gpu_product"], "gpu_type": n["gpu_type"], "nodes": [],
            "gpu_count": 0, "gpu_total": 0, "nodes_usable": 0, "node_gpu_max": 0,
        })
        pool["nodes"].append(n["node"])
        pool["gpu_total"] += n["gpu_count"]
        if n.get("takes_pods", n["ready"] and n["schedulable"]):
            pool["gpu_count"] += n["gpu_count"]
            pool["nodes_usable"] += 1
            pool["node_gpu_max"] = max(pool["node_gpu_max"], n["gpu_count"])
    for pool in pools.values():
        p = by_selector.get(_pool_selector(pool["product"], product_label))
        pool["pool"] = {"id": p.id, "name": p.name} if p else None
    return sorted(pools.values(), key=lambda p: p["product"])


async def _ensure_pool(
    session: AsyncSession,
    row: Cluster,
    gpu_type: str,
    product: str = "",
    node_selector: str = "",
    actor: str = "",
) -> Pool:
    existing = (
        await session.execute(
            select(Pool).where(Pool.cluster_id == row.id, Pool.gpu_type == gpu_type,
                               Pool.node_selector == node_selector)
        )
    ).scalars().first()
    if existing is not None:
        return existing
    taken = set((await session.execute(select(Pool.name))).scalars().all())
    base = f"{row.name}-{(gpu_type or _slug(product) or 'default').lower()}"[:120]
    name = base if base not in taken else f"{row.name}-{_slug(product) or 'default'}"[:120]
    if name in taken:
        name = next(f"{base}-{i}" for i in range(2, len(taken) + 3) if f"{base}-{i}" not in taken)
    pool = Pool(
        cluster_id=row.id,
        name=name,
        gpu_type=gpu_type,
        node_selector=node_selector,
        created_by=actor[:128],
    )
    session.add(pool)
    await session.flush()
    return pool


@router.get("/{cluster_id}/nodes")
async def cluster_nodes(
    cluster_id: int,
    _: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    return await _nodes_view(await _get(cluster_id, session), session)


@router.put("/{cluster_id}/nodes/{node_id}/scope")
async def change_node_scope(
    cluster_id: int,
    node_id: int,
    body: MachineScope,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    """Retarget a registered machine in place, keeping its identity and lease."""

    from app.control.pools import _busy_by_node

    # Registration and scope changes must agree on who owns each node.
    row = await _get(cluster_id, session, lock=True)
    machine = await session.scalar(select(Node).where(Node.id == node_id).with_for_update(of=Node))
    if not machine or machine.cluster_id != cluster_id or machine.driver != "k8s":
        raise HTTPException(404, "no such Kubernetes machine on this cluster")
    if machine.node_selector != body.current_selector:
        raise HTTPException(409, "machine scope changed, refresh the cluster and try again")
    if machine.state == NodeState.RESERVED:
        raise HTTPException(409, "a live run holds this node")
    if await session.run_sync(lambda db: _busy_by_node(db, [node_id]).get(node_id)):
        raise HTTPException(409, "cannot change the scope of a busy node")
    live = await session.scalar(
        select(Run.id).join(RunNode, RunNode.run_id == Run.id).where(
            RunNode.node_id == node_id,
            or_(Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]), Run.teardown_pending),
        ).limit(1)
    )
    policy = await session.scalar(select(PolicySession.id).where(
        PolicySession.node_id == node_id,
        PolicySession.status.not_in([s.value for s in TERMINAL_SESSION_STATES]),
    ).limit(1))
    if live or policy:
        raise HTTPException(409, "finish the machine's runs, cleanup and policy sessions first")

    view = await _nodes_view(row, session)
    members = [n for n in view["nodes"] if n["gpu_product"] == body.product]
    if not any((n["registered_node"] or n["shared_node"] or {}).get("id") == node_id
               for n in members):
        raise HTTPException(409, "machine no longer belongs to this product, refresh the cluster")
    targets = [n for n in members if body.hostname is None or n["hostname"] == body.hostname]
    if not targets:
        raise HTTPException(422, "choose a node of the same GPU product")
    for node in targets:
        owner = node["registered_node"] or node["shared_node"]
        if owner and owner["id"] != node_id:
            raise HTTPException(409, f"{node['node']} already belongs to {owner['name']}")
    if not any(n["takes_pods"] and n["gpu_count"] for n in targets):
        raise HTTPException(409, "no schedulable cards in the selected scope")
    settings = K8sClusterSettings.from_row(row, get_settings())
    selector = (f"{_HOSTNAME_LABEL}={body.hostname}" if body.hostname else
                _pool_selector(body.product, settings.k8s_gpu_product_label))
    info = MachineInfo.of(machine).model_copy(update={"node_selector": selector})
    driver = K8sDriver(api=get_k8s_api(settings), settings=settings)
    probe = await anyio.to_thread.run_sync(driver.probe_capacity, info)
    if not probe.get("node_count") or not probe.get("gpu_count"):
        raise HTTPException(409, "could not confirm capacity on the selected nodes")
    if {n["node"] for n in probe["nodes"]} != {n["node"] for n in targets}:
        raise HTTPException(409, "cluster nodes changed, refresh and try again")
    if machine.gpu_type and probe["gpu_type"] != machine.gpu_type:
        raise HTTPException(409, "cannot change the machine's GPU type")
    machine.node_selector = selector
    record_capacity(machine, probe)
    session.add(Event(actor=user.username, kind="machine_scope_changed", payload={
        "cluster": row.name, "machine": machine.name, "before": body.current_selector,
        "after": selector, "gpu_count": machine.gpu_count,
    }))
    await session.commit()
    return {"id": node_id, "selector": selector, "gpu_count": machine.gpu_count}


@router.post("/{cluster_id}/nodes")
async def register_nodes(
    cluster_id: int,
    body: RegisterNodes,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    """Register discovered K8s GPU nodes into homogeneous Pools inside this Cluster."""
    row = await _get(cluster_id, session, lock=True)
    view = await _nodes_view(row, session)
    nodes = {n["hostname"]: n for n in view["nodes"]}
    unknown = sorted(set(body.nodes) - set(nodes))
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"not GPU nodes of {row.name}: {', '.join(unknown)}",
        )
    taken = set((await session.execute(select(Node.name))).scalars().all())
    registered = []
    for hostname in dict.fromkeys(body.nodes):
        node = nodes[hostname]
        if node["registered_node"] or node["shared_node"]:
            continue
        pool = await _ensure_pool(
            session, row, node["gpu_type"], product=node["gpu_product"],
            node_selector=(_pool_selector(node["gpu_product"], row.gpu_product_label)
                           if node["gpu_product"] else ""),
            actor=user.username,
        )
        name = node["node"] if node["node"] not in taken else f"{row.name}-{node['node']}"
        if name in taken or len(name) > 64:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"no free node name for {node['node']}: rename {name}",
            )
        taken.add(name)
        session.add(Node(
            pool_id=pool.id,
            name=name,
            host="",
            node_selector=f"{_HOSTNAME_LABEL}={hostname}",
            gpu_count=node["gpu_count"],
            state=NodeState.AWAY.value,
        ))
        registered.append(name)
    session.add(Event(
        actor=user.username, kind="cluster_nodes_registered",
        payload={"cluster": row.name, "nodes": registered},
    ))
    await session.commit()
    return {"registered": registered, **(await _nodes_view(row, session))}


@router.post("/{cluster_id}/pools")
async def register_pools(
    cluster_id: int,
    body: RegisterPools,
    user: User = Depends(require_admin),
    session: AsyncSession = Depends(get_async_session),
):
    """Register GPU products as Pools (and their K8s nodes as Nodes inside each Pool)."""
    row = await _get(cluster_id, session, lock=True)
    view = await _nodes_view(row, session)
    if body.namespace:
        return await _register_namespace_pool(row, view, user, session)
    if not body.products:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "name at least one product")
    pools = {p["product"]: p for p in view["pools"]}
    unknown = sorted(set(body.products) - set(pools))
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"no GPU nodes of {row.name} have the product: {', '.join(unknown)}",
        )
    taken_nodes = set((await session.execute(select(Node.name))).scalars().all())
    registered = []
    registered_nodes = []
    for product in dict.fromkeys(body.products):
        info = pools[product]
        pool = await _ensure_pool(
            session,
            row,
            info["gpu_type"],
            product=product,
            node_selector=_pool_selector(product, row.gpu_product_label),
            actor=user.username,
        )
        before = len(registered_nodes)
        for disc in view["nodes"]:
            if disc["gpu_product"] != product or disc["registered_node"] or disc["shared_node"]:
                continue
            nname = (
                disc["node"] if disc["node"] not in taken_nodes else f"{row.name}-{disc['node']}"
            )
            if nname in taken_nodes or len(nname) > 64:
                raise HTTPException(409, f"no free node name for {disc['node']}")
            taken_nodes.add(nname)
            registered_nodes.append(nname)
            session.add(Node(
                pool_id=pool.id,
                name=nname,
                host="",
                node_selector=f"{_HOSTNAME_LABEL}={disc['hostname']}",
                gpu_count=disc["gpu_count"],
                state=NodeState.AWAY.value,
            ))
        if len(registered_nodes) > before:
            registered.append(pool.name)
    session.add(Event(
        actor=user.username, kind="cluster_pools_registered",
        payload={"cluster": row.name, "pools": registered},
    ))
    await session.commit()
    return {"registered": registered, "registered_nodes": registered_nodes,
            **(await _nodes_view(row, session))}


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


async def _register_namespace_pool(
    row: Cluster, view: dict, user: User, session: AsyncSession
) -> dict:
    if view["nodes_readable"]:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "this credential can read nodes: register pools or nodes instead",
        )
    if view["quota"] is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{row.namespace} has no readable GPU quota to size a pool by",
        )
    if view.get("namespace_pool"):
        raise HTTPException(409, "this namespace already has a quota pool")
    pool = await _ensure_pool(session, row, "", actor=user.username)
    taken_nodes = set((await session.execute(select(Node.name))).scalars().all())
    nname = next((c for c in (f"{row.name}-ns", f"{row.name}-quota") if c not in taken_nodes), "")
    if not nname:
        raise HTTPException(409, "no free node name for this namespace")
    if nname:
        session.add(Node(
            pool_id=pool.id,
            name=nname,
            host="",
            node_selector="",
            gpu_count=view["quota"]["gpus"],
            gpu_free=max(view["quota"]["gpus"] - view["quota"]["used"], 0),
            state=NodeState.AWAY.value,
        ))
    session.add(Event(
        actor=user.username, kind="cluster_pools_registered",
        payload={"cluster": row.name, "pools": [pool.name], "namespace": True},
    ))
    await session.commit()
    return {"registered": [pool.name], "registered_nodes": [nname] if nname else [],
            **(await _nodes_view(row, session))}
