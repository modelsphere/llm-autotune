"""k8s driver — the GPU-cluster deployment substrate.

The bare-metal driver (ssh_docker) reaches a machine it controls: it picks the
GPUs, runs the container, stops production, puts it back. None of that is true
on the cluster. Here the scheduler owns placement — we *ask* for a workload of
N GPUs and *poll* it; we never choose a node or a device, never ssh anywhere,
and never stop the production services (the cluster's gitops owns those). So
this driver is deliberately thinner than the ssh one: render a LaunchSpec into
a workload, submit it, watch its status, delete it.

Shape (deliberately uncommitted — the cluster design is still TBD). The driver
commits only to the *lifecycle shape*: render a LaunchSpec into some object(s),
`apply` them, poll status, `attach()` by deterministic name, `teardown()` by
deleting them, and gate readiness on the workload being Ready. WHAT object it
renders is a setting, `k8s_workload_kind`:

- "deployment" (default): a plain Deployment with a Service. In-cluster DNS
  uses ClusterIP, while external and fixed-port launches use NodePort. The
  universal k8s primitive — works on any cluster, needs no CRD or operator, and
  is the right shape for single-node. This is the concrete path we can run
  today (validated against a local k3d cluster).
- "custom": a `TuningRun` the autotune-operator reconciles (see
  operator/ in this repository). We hand it image + argv + port + GPU count + the
  model mount; the operator builds the pod, its NodePort Service, and the
  /v1/models readiness probe, then reports `status.phase` and `status.endpoint`,
  which state()/attach() read back. Group/version/kind come from settings.

When the design solidifies, only `render_workload`, the status mapping, and the
`AUTOTUNE_K8S_*` settings change; nothing above the driver moves.

What is NOT here on purpose:
- No node/device selection: `spec.gpu_indices` becomes a *count*; the cluster
  assigns actual devices. Packing several runs onto specific cards of one box
  is a bare-metal concern — on k8s the scheduler bin-packs.
- Nothing but our own workloads: production keeps running elsewhere in the
  cluster, and the baseline is measured by *relaunching* its config.
"""

from __future__ import annotations

import json
import logging
import secrets
import shlex
import socket
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.control.engines import MODEL_MOUNT, get_adapter
from app.control.launch.base import (
    DeploymentDriver,
    DeploymentHandle,
    DeploymentState,
    LaunchDeferred,
    LaunchSpec,
    MachineInfo,
    SmokeSteps,
    WaitingFor,
    WorkloadSpec,
    WorkloadState,
    merge_volumes,
    smoke_check,
)
from app.control.launch.clusters import K8sClusterSettings, as_cluster, resolve_cluster
from app.control.launch.failures import NO_MATCHING_NODE, TRANSIENT_PLACEMENT_FAILURES
from app.control.launch.k8s_api import (
    HAMI_DEVICES,
    HamiInventoryMissing,
    K8sApi,
    K8sError,
    K8sForbidden,
    get_k8s_api,
    port_taken,
)
from app.control.launch.locality import ANOTHER_CLUSTER, same_cluster, unreachable_by_name
from app.core.config import Settings, get_settings
from app.hardware import normalize_gpu_type

logger = logging.getLogger(__name__)

# Same runtime env the ssh driver sets; declared here rather than imported so
# the two substrates can diverge (a cluster image may bake these in). Keep in
# sync deliberately, not accidentally.
DEFAULT_ENV = {
    "NVIDIA_DISABLE_REQUIRE": "1",
    "PYTORCH_ALLOC_CONF": "expandable_segments:True",
}

# Labels our objects (and, via the pod template, their pods) carry, so
# logs/state/exit-info find the pieces of one run without knowing any operator's
# naming scheme.
RUN_LABEL = "autotune.modelsphere.dev/run"
MANAGED_LABEL = "autotune.modelsphere.dev/managed"
HOSTNAME_LABEL = "kubernetes.io/hostname"

# Label operators we can decide without guessing; Gt/Lt are skipped.
_LABEL_OPERATORS = frozenset({"In", "NotIn", "Exists", "DoesNotExist"})
# A policy container's Job and its pod. Distinct from RUN_LABEL: a policy is not
# a run, and its pods must never be selected by an engine's log or state read.
POLICY_LABEL = "autotune.modelsphere.dev/policy"

# TuningRun status.phase values (custom mode) that mean the workload is dead,
# not still coming up. "failed"/"expired" are the operator's; the rest are
# tolerated in case a different operator reports a raw k8s reason as the phase.
_FAILED_PHASES = {
    "failed", "expired", "error", "crashloopbackoff", "unschedulable",
    "imagepullbackoff", "errimagepull", "evicted",
}

# Pod container "waiting" reasons (deployment mode) that will never resolve on
# their own — a workload stuck in one of these is CRASHED, not STARTING.
_POD_FAILED_REASONS = {
    "CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "InvalidImageName",
    "CreateContainerError", "CreateContainerConfigError", "RunContainerError",
}

# Pod *event* reasons (kubelet Warnings) that wedge a pod BEFORE any container
# starts, so they never show up as a container "waiting" reason and never reach
# the operator's phase. A pod stuck here (a hostPath model missing from the
# node, a volume that will not attach) never becomes ready — surface it. These
# are terminal for our workloads: we mount weights as a hostPath (no CSI attach
# to retry), so FailedMount here means the path is simply not on the node.
_POD_FAILED_EVENT_REASONS = {
    "FailedMount", "FailedAttachVolume", "FailedCreatePodSandBox",
}


def _pod_ready(pod: dict) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in (pod.get("status") or {}).get("conditions") or []
    )


def _restarted_before_ready(container: dict) -> bool:
    """A container the cluster restarted while the pod was never ready: the
    engine process died during startup, whatever its exit code (an OOM at
    CUDA-graph capture exits 0). The Deployment restarts it with the same
    config, so it dies the same way — and each restart resets the container's
    `startedAt`, which the ready timeout counts from, so without this a
    config that dies after ten minutes loops on its cards all night. Runs
    have no liveness probe, so nothing else restarts a loading engine."""
    return int(container.get("restartCount") or 0) > 0 and bool(
        (container.get("lastState") or {}).get("terminated")
    )


def _failure_class_for(reason: str) -> str:
    """Map a k8s pod/event reason onto the platform's failure vocabulary."""
    return {
        "ImagePullBackOff": "image_pull",
        "ErrImagePull": "image_pull",
        "InvalidImageName": "image_pull",
        "CreateContainerConfigError": "config_error",
        "CreateContainerError": "config_error",
        "RunContainerError": "config_error",
        "CrashLoopBackOff": "crash_loop",
        "FailedMount": "mount_failed",
        "FailedAttachVolume": "mount_failed",
        "FailedCreatePodSandBox": "sandbox_failed",
    }.get(reason, reason.lower())


# Failure classes that are really "not placed YET", not "wedged" — defined once
# in the substrate-neutral vocabulary (app/control/launch/failures.py) and
# aliased here for the driver's own use. An unschedulable pod is queued: it
# schedules the moment a node frees the GPUs it asked for. That happens
# routinely between our own rounds — the previous run's pod is still
# Terminating, so the cluster has not reclaimed its cards yet — and whenever
# production holds the cluster. Treating it as a crash turns a wait into a
# failed run (and an immediate, wasteful relaunch), so it reads as "still
# coming up" for as long as the machine's lease lasts. Placement that can
# never succeed is a different class ("unplaceable") and fails at once.
_TRANSIENT_FAILURE_CLASSES = TRANSIENT_PLACEMENT_FAILURES


def _cr_resource(settings: Settings) -> str:
    """The `plural.group` string that addresses our CR through kubectl/the API
    (e.g. `tuningruns.tuning.modelsphere.dev`)."""
    return f"{settings.k8s_cr_plural}.{settings.k8s_cr_group}"


def _gpu_count(spec: LaunchSpec) -> int:
    """Cards to request from the scheduler. `gpu_indices` is a count here, not a
    placement: len() when the packer assigned some, else the machine's full
    complement (empty has always meant "all")."""
    if spec.machine.cpu_only:
        return 0
    if spec.gpu_indices:
        return len(spec.gpu_indices)
    return spec.machine.gpu_count or 0


def _node_selector(spec: LaunchSpec, settings: Settings) -> dict[str, str]:
    """The nodeSelector constraining where this run's pod may land, as a dict.

    Sourced from the MACHINE ("k=v,k2=v2") — a k8s machine is a named node-slice,
    so its selector is a property of the machine, set on the Resources page — and
    falls back to the global AUTOTUNE_K8S_NODE_SELECTOR only when the machine
    declares none. One allowed node (Campaign.node_names) is pinned here by
    hostname; several need the affinity in `_node_affinity`."""
    selector = _node_selector_pairs(spec.machine.node_selector, settings)
    if len(spec.allowed_nodes) == 1:
        selector[HOSTNAME_LABEL] = spec.allowed_nodes[0]
    return selector


def _node_affinity(spec: LaunchSpec) -> dict[str, Any]:
    """Several allowed nodes, as a required node affinity on the hostname, on
    top of the machine's selector. Empty for none or one (that one is in the
    nodeSelector)."""
    if len(spec.allowed_nodes) < 2:
        return {}
    return {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {
        "nodeSelectorTerms": [{"matchExpressions": [{
            "key": HOSTNAME_LABEL, "operator": "In", "values": list(spec.allowed_nodes),
        }]}],
    }}}


def _node_selector_pairs(raw: str, settings: Settings) -> dict[str, str]:
    """Parse "k=v,k2=v2" into a dict, falling back to the global selector when
    empty. Tolerant of stray spaces and empty/degenerate entries."""
    raw = raw or settings.k8s_node_selector
    out: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        key, value = (part.strip() for part in pair.split("=", 1))
        if key:
            out[key] = value
    return out


def _labels(spec: LaunchSpec) -> dict[str, str]:
    return {MANAGED_LABEL: "true", RUN_LABEL: str(spec.run_id)}


def render_workload(spec: LaunchSpec, settings: Settings | None = None) -> list[dict]:
    """A LaunchSpec as the k8s object(s) to apply for one run.

    Returns a LIST because a workload is not always one object (a Deployment
    travels with its Service). Declarative and pure — the k8s analogue of
    `render_docker_command`. The engine argv comes from the same adapter the
    ssh driver uses (`app.control.engines`), so a config serves identically on
    both substrates; only the envelope differs.

    Dispatches on `k8s_workload_kind`; each branch is the single place its
    object schema is assumed, and the only thing that changes when the cluster
    design solidifies.
    """
    settings = settings or get_settings()
    if settings.k8s_workload_kind == "deployment":
        return [_render_deployment(spec, settings), _render_service(spec, settings)]
    return [_render_cr(spec, settings)]


def _guarded_command(command: list[str]) -> list[str]:
    """The engine launch, preceded by a one-line check that the model weights are
    actually at the mount before the engine starts.

    On k8s the scheduler places the pod, and the weights are a per-node hostPath
    today — so a pod can land on a node that is missing the model. Without this
    the engine (sglang/vllm) starts, spends a minute or more discovering the
    weights are absent, and only then crashes. The guard fails in ~1s instead,
    with a log line that says why, so the run is classified and retried (or
    surfaced) immediately rather than burning the ready window. `exec` hands the
    engine PID 1 so signals/teardown behave exactly as before. Covers both the
    "dir missing" and "mounted but empty" cases, in both deployment and custom
    mode (it rides in the container command, not the pod shape)."""
    engine = " ".join(shlex.quote(part) for part in command)
    mount = shlex.quote(MODEL_MOUNT)
    guard = (
        f'if [ -z "$(ls -A {mount} 2>/dev/null)" ]; then '
        f'echo "FATAL: no model weights at {MODEL_MOUNT} — this node is missing the '
        f'model hostPath; failing fast instead of starting the engine" >&2; exit 66; fi; '
        f'exec {engine}'
    )
    return ["/bin/sh", "-c", guard]


def _engine_container(spec: LaunchSpec, settings: Settings) -> dict:
    """The serving container, shared by the Deployment (and reusable by a CRD
    that takes a raw pod template)."""
    command = get_adapter(spec.engine).build_command(spec)
    if not spec.machine.cpu_only:
        command = _guarded_command(command)
    env = {
        **(DEFAULT_ENV if settings.k8s_gpu_resource.startswith("nvidia.com/") else {}),
        **spec.env,
    }
    pod_volumes, mounts = _engine_volumes(spec, settings)
    container: dict[str, Any] = {
        "name": "engine",
        "image": spec.image,
        # Prefer an image already on the node (the production manifests all do):
        # engine images are large and often pre-pulled, and a pull inside the
        # run's clock is how a large image turns into a readiness timeout.
        "imagePullPolicy": "IfNotPresent",
        # element 0 is the entrypoint; the rest are args — same split the ssh
        # driver's `--entrypoint` makes.
        "command": [command[0]],
        "args": command[1:],
        "ports": [{"containerPort": spec.port}],
        "env": [{"name": k, "value": str(v)} for k, v in sorted(env.items())],
        # Readiness is the k8s-native signal: kubelet probes /v1/models from
        # inside the cluster (where the pod is always reachable), so the driver
        # does not need to reach the endpoint itself to know it is up. No
        # livenessProbe — a big model loads for minutes and would be killed.
        "readinessProbe": {
            "httpGet": {"path": "/v1/models", "port": spec.port},
            "initialDelaySeconds": 10,
            "periodSeconds": 10,
            "failureThreshold": 120,  # ~20 min of loading tolerated
        },
        "volumeMounts": mounts,
    }
    # GPU-ness is per machine, exactly as in the ssh driver: only a machine with
    # cards gets the configured resource request and runtimeClass. This is also
    # what lets the driver run on a GPU-less test cluster.
    gpus = _gpu_count(spec)
    pod_spec: dict[str, Any] = {
        "containers": [container], "volumes": pod_volumes, "automountServiceAccountToken": False,
    }
    if spec.machine.cpu_only:
        pod_spec["automountServiceAccountToken"] = False
        container["resources"] = {
            "requests": {
                "cpu": settings.k8s_engine_cpu_request or "100m",
                "memory": settings.k8s_engine_memory_request or "128Mi",
            },
            "limits": {
                "cpu": settings.k8s_engine_cpu_limit or "1",
                "memory": settings.k8s_engine_memory_limit or "1Gi",
            },
        }
    pull_secrets = _image_pull_secrets(settings)
    if pull_secrets:
        pod_spec["imagePullSecrets"] = pull_secrets
    if gpus > 0:
        limits: dict[str, Any] = {settings.k8s_gpu_resource: gpus}
        requests: dict[str, Any] = {settings.k8s_gpu_resource: gpus}
        if settings.k8s_engine_cpu_limit:
            limits["cpu"] = settings.k8s_engine_cpu_limit
        if settings.k8s_engine_memory_limit:
            limits["memory"] = settings.k8s_engine_memory_limit
        if settings.k8s_engine_cpu_request:
            requests["cpu"] = settings.k8s_engine_cpu_request
        if settings.k8s_engine_memory_request:
            requests["memory"] = settings.k8s_engine_memory_request
        # A namespace with a LimitRange/quota that demands cpu/memory requests
        # rejects a pod that only limits the GPU, so emit requests when the
        # cluster asks for them. Left empty, the manifest is exactly what it
        # was before these knobs existed.
        container["resources"] = (
            {"limits": limits, "requests": requests} if len(requests) > 1 else {"limits": limits}
        )
        if settings.k8s_runtime_class:
            pod_spec["runtimeClassName"] = settings.k8s_runtime_class
        # The safe substitute for the ssh driver's `--ipc=host`: a sized in-memory
        # /dev/shm, so NCCL/multi-GPU has the shared memory it needs without
        # sharing the node's IPC namespace (which hostIPC:true would).
        if settings.k8s_shm_size_mb > 0:
            container["volumeMounts"].append({"name": "dshm", "mountPath": "/dev/shm"})
            pod_spec["volumes"].append({
                "name": "dshm",
                "emptyDir": {"medium": "Memory", "sizeLimit": f"{settings.k8s_shm_size_mb}Mi"},
            })
    selector = _node_selector(spec, settings)
    if selector:
        pod_spec["nodeSelector"] = selector
    affinity = _node_affinity(spec)
    if affinity:
        pod_spec["affinity"] = affinity
    # A CPU mock may still be pinned to a tainted GPU node.
    tolerations = _tolerations(1 if spec.machine.cpu_only else gpus, settings)
    if tolerations:
        pod_spec["tolerations"] = tolerations
    return pod_spec


def _tolerations(gpus: int, settings: Settings) -> list[dict[str, Any]]:
    """Which node taints this pod may ignore.

    A GPU taint keeps pods that do not want cards OFF a GPU node; it is not
    meant to keep GPU work away. Every GPU workload on a typical cluster — production
    serving, the device plugins, the RDMA daemons — carries the matching
    toleration, so a pod that asks for cards gets it too. Anything else is
    declared explicitly in `k8s_tolerations`.
    """
    out: list[dict[str, Any]] = []
    if gpus > 0 and settings.k8s_tolerate_gpu_taint:
        out.append(
            {"key": settings.k8s_gpu_resource, "operator": "Exists", "effect": "NoSchedule"}
        )
    for raw in (settings.k8s_tolerations or "").split(","):
        raw = raw.strip()
        if not raw:
            continue
        key, _, effect = raw.partition(":")
        key, sep, value = key.partition("=")
        entry: dict[str, Any] = {"key": key.strip()}
        if sep:
            entry["operator"] = "Equal"
            entry["value"] = value.strip()
        else:
            entry["operator"] = "Exists"
        if effect.strip():
            entry["effect"] = effect.strip()
        out.append(entry)
    return out


def _image_pull_secrets(settings: Settings) -> list[dict[str, str]]:
    """Registry credentials for every pod we create. Usually empty — nodes
    often already hold credentials for the registry the engine image lives in
    — and when it is, the field must not be rendered at all: an empty list is
    not the same as no field to a strict admission webhook."""
    return [
        {"name": name.strip()}
        for name in (settings.k8s_image_pull_secrets or "").split(",")
        if name.strip()
    ]


def _model_subpath(host_path: str, settings: Settings) -> str:
    """The campaign's absolute model path, expressed relative to the PVC root.

    A shared weights claim is mounted once and each run exposes only its own
    directory, so `/mnt/disk0/models/modelforge/r1` under a claim rooted at
    `/mnt/disk0/models` becomes subPath `modelforge/r1`. A path that does not
    live under the declared root is passed through with its leading slash
    stripped rather than silently rewritten: it will be visibly wrong in the
    manifest instead of quietly mounting the wrong directory.
    """
    root = (settings.k8s_model_pvc_root or "").rstrip("/")
    path = host_path
    if root and (path == root or path.startswith(root + "/")):
        path = path[len(root) :]
    return path.strip("/")


def _engine_volumes(
    spec: LaunchSpec, settings: Settings
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(pod volumes, container mounts) for the engine, paired by construction.

    Every mount is a hostPath except the model, which becomes a subPath of a
    shared PVC when one is configured — the difference between "this run can
    only go where someone staged the weights" and "the scheduler may place it
    anywhere". Volumes and mounts are derived from the SAME ordered pairs:
    naming them from two independent sorts (of host paths and of container
    paths) happens to agree for the single model mount and can mispair the
    moment a campaign declares a second volume.
    """
    if spec.machine.cpu_only:
        return [], []
    pvc = (settings.k8s_model_pvc or "").strip()
    volumes: list[dict[str, Any]] = []
    mounts: list[dict[str, Any]] = []
    pairs = sorted(merge_volumes({spec.model_path: MODEL_MOUNT}, spec.volumes).items())
    for i, (host_path, container_path) in enumerate(pairs):
        name = _vol_name(i)
        container_path, _, options = container_path.partition(":")
        mount: dict[str, Any] = {"name": name, "mountPath": container_path}
        if container_path.rstrip("/") == MODEL_MOUNT or "ro" in options.split(","):
            mount["readOnly"] = True
        if pvc and container_path.rstrip("/") == MODEL_MOUNT:
            volumes.append({"name": name, "persistentVolumeClaim": {"claimName": pvc}})
            sub = _model_subpath(host_path, settings)
            if sub:
                mount["subPath"] = sub
        else:
            volumes.append({"name": name, "hostPath": {"path": host_path}})
        mounts.append(mount)
    return volumes, mounts


def _vol_name(i: int) -> str:
    return "vol-0" if i == 0 else f"vol-{i}"


def _render_deployment(spec: LaunchSpec, settings: Settings) -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": spec.container_name,  # deterministic: autotune-run-<id>
            "namespace": settings.k8s_namespace,
            "labels": _labels(spec),
        },
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {RUN_LABEL: str(spec.run_id)}},
            "template": {
                "metadata": {"labels": _labels(spec)},
                "spec": _engine_container(spec, settings),
            },
        },
    }


def node_port_taken(settings: K8sClusterSettings | Settings, holder: str = "") -> str:
    """Why a run waits for its cluster's fixed NodePort, naming the Service
    that holds it when that is known."""
    by = (
        f"Service {settings.k8s_namespace}/{holder}" if holder
        else "a Service outside AutoTune's runs"
    )
    return (
        f"node port {settings.k8s_service_nodeport} on cluster "
        f"{getattr(settings, 'cluster_name', 'default')} is held by {by}; "
        "the run launches once it is free"
    )


def _deployment_dns(settings: Settings | K8sClusterSettings) -> bool:
    """The cluster defines how every Deployment is reached, including CPU checks."""
    return (
        settings.k8s_in_cluster
        and settings.k8s_endpoint == "dns"
        and not settings.k8s_service_nodeport
        and not settings.k8s_node_host
    )


def _render_service(spec: LaunchSpec, settings: Settings) -> dict:
    port: dict[str, Any] = {"name": "http", "port": spec.port, "targetPort": spec.port}
    internal = _deployment_dns(settings)
    if not internal and settings.k8s_service_nodeport:
        port["nodePort"] = settings.k8s_service_nodeport
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": spec.container_name,
            "namespace": settings.k8s_namespace,
            "labels": _labels(spec),
        },
        "spec": {
            "type": "ClusterIP" if internal else "NodePort",
            "selector": {RUN_LABEL: str(spec.run_id)},
            "ports": [port],
        },
    }


def render_policy_job(spec: WorkloadSpec, settings: Settings) -> dict:
    """One policy container as a `batch/v1` Job.

    A Job, not a Deployment or a TuningRun, because of what a policy IS. A
    TuningRun describes something that SERVES — port, readiness probe, NodePort
    Service, weights — and a policy has none of those; forcing it in would mean
    a fake port and a readiness probe that can never pass. A Deployment would
    resurrect a policy that finished its night cleanly. A Job is "run this to
    completion and stop", which is exactly `docker run -d` with no `--restart`,
    the semantics the ssh driver already has.

    Placement is conditional, and that is the point of running the controller
    here at all: a delegated-only policy (gpu_indices None, no volumes) asks for
    no cards, inherits no nodeSelector and mounts nothing, so the scheduler may
    put it on any node — including a CPU one — instead of parking it on
    contended GPU hardware. A self-serving policy runs engines inside its own
    container, so it takes the cards, the machine's node selector and the model
    mount, like an engine would.
    """
    name = spec.name
    gpus = len(spec.gpu_indices) if spec.gpu_indices else 0
    wants_hardware = spec.gpu_indices is not None

    container: dict[str, Any] = {
        "name": "policy",
        "image": spec.image,
        "env": [{"name": k, "value": str(v)} for k, v in sorted(spec.env.items())],
        # Not BestEffort: a policy with no requests is first to be evicted under
        # node pressure, and losing the controller at 3am ends the night.
        "resources": {
            "requests": {
                "cpu": settings.k8s_policy_cpu_request,
                "memory": settings.k8s_policy_memory_request,
            }
        },
    }
    if spec.command:
        container["command"] = list(spec.command)
    if gpus:
        container["resources"]["limits"] = {settings.k8s_gpu_resource: gpus}

    volumes, mounts = _workload_volumes(spec)
    if mounts:
        container["volumeMounts"] = mounts

    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        # A policy image is user-supplied — that is the whole point of
        # policy-as-code — and must never be handed a credential to the cluster
        # API. Its only credential is the scoped AUTOTUNE_API_KEY in its env.
        "automountServiceAccountToken": False,
        "containers": [container],
    }
    pull_secrets = _image_pull_secrets(settings)
    if pull_secrets:
        pod_spec["imagePullSecrets"] = pull_secrets
    if volumes:
        pod_spec["volumes"] = volumes
    if wants_hardware:
        selector = _node_selector_pairs(spec.machine.node_selector, settings)
        if selector:
            pod_spec["nodeSelector"] = selector
        if gpus and settings.k8s_runtime_class:
            pod_spec["runtimeClassName"] = settings.k8s_runtime_class
    elif (settings.k8s_policy_node_selector or "").strip():
        # Not the machine's selector (that would park it on GPU hardware) nor
        # the global one: only where the install says controllers may run.
        selector = _node_selector_pairs(settings.k8s_policy_node_selector, settings)
        if selector:
            pod_spec["nodeSelector"] = selector
    # The same tolerations an engine with these cards would carry: a policy
    # that takes cards lands on a tainted GPU node like an engine does, and the
    # explicitly declared ones apply to every pod. Without them a self-serving
    # policy sat Pending on a GPU node's taint.
    tolerations = _tolerations(gpus, settings)
    if tolerations:
        pod_spec["tolerations"] = tolerations
    if settings.k8s_policy_priority_class:
        pod_spec["priorityClassName"] = settings.k8s_policy_priority_class

    job: dict[str, Any] = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "labels": {MANAGED_LABEL: "true", POLICY_LABEL: name},
        },
        "spec": {
            # An exit is final, exactly as it is on docker. The SDK cannot
            # currently resume a restarted container — its idempotency tags
            # restart at t1 and collide with the previous incarnation's, and its
            # in-flight launches are in-memory and would be orphaned holding the
            # session's own cards — so a retry would be worse than a clean death.
            "backoffLimit": 0,
            # Long enough to be a leak guard, never short enough to race the
            # post-mortem: the platform reads a dead policy's logs through
            # driver.logs(), and a reaped pod takes them with it.
            "ttlSecondsAfterFinished": settings.k8s_policy_ttl_after_finished,
            "template": {
                "metadata": {"labels": {MANAGED_LABEL: "true", POLICY_LABEL: name}},
                "spec": pod_spec,
            },
        },
    }
    if settings.k8s_policy_deadline_seconds:
        # A backstop, deliberately far beyond any real session. The platform's
        # own clocks (lease drain, window cutoff, idle strikes) end a session
        # gracefully and let it finalize; this one just kills the pod, so it
        # must never be the thing that fires first.
        job["spec"]["activeDeadlineSeconds"] = settings.k8s_policy_deadline_seconds
    return job


def _workload_volumes(spec: WorkloadSpec) -> tuple[list[dict], list[dict]]:
    """host path -> container path, as k8s hostPath volumes + mounts.

    The platform speaks docker's volume language; a cluster needs the pair split
    apart. ":ro" on the container path is respected, as it is on docker.
    """
    volumes: list[dict] = []
    mounts: list[dict] = []
    for index, (host_path, target) in enumerate(sorted((spec.volumes or {}).items())):
        mount_path, _, suffix = str(target).partition(":")
        volumes.append({"name": _vol_name(index), "hostPath": {"path": host_path}})
        mounts.append({
            "name": _vol_name(index),
            "mountPath": mount_path,
            "readOnly": suffix.strip() == "ro",
        })
    return volumes, mounts


def _render_cr(spec: LaunchSpec, settings: Settings) -> dict:
    """A `TuningRun` (tuning.modelsphere.dev) for the autotune-operator to reconcile.

    The operator is engine-agnostic: the argv is built by the SAME adapter the
    ssh/deployment paths use and passed through as command/args (element 0 the
    entrypoint, the rest args). The operator reads only the structured fields
    (port, gpuCount, the model mount) to build the pod, its NodePort Service,
    and the /v1/models readiness probe.

    One limitation vs deployment mode: the TuningRun models a single model mount
    (matching how the cluster serves today), so extra `spec.volumes` are not
    expressed. The common case — one model directory — is covered.
    """
    command = _guarded_command(get_adapter(spec.engine).build_command(spec))
    env = {
        **(DEFAULT_ENV if settings.k8s_gpu_resource.startswith("nvidia.com/") else {}),
        **spec.env,
    }
    cr_spec: dict[str, Any] = {
        "image": spec.image,
        "command": [command[0]],
        "args": command[1:],
        "port": spec.port,
        # A count, never device indices — the scheduler places them.
        "gpuCount": _gpu_count(spec),
        "gpuResourceName": settings.k8s_gpu_resource,
        # An explicit empty value disables the operator's NVIDIA default.
        "runtimeClassName": settings.k8s_runtime_class if _gpu_count(spec) > 0 else "",
        "modelMountPath": MODEL_MOUNT,
        "serviceType": "NodePort",
        "env": {k: str(v) for k, v in sorted(env.items())},
    }
    # Weights: a shared claim if the cluster offers one (any node can then take
    # the run), else the per-node host directory the campaign names.
    pvc = (settings.k8s_model_pvc or "").strip()
    if pvc:
        cr_spec["modelPVC"] = pvc
        sub = _model_subpath(spec.model_path, settings)
        if sub:
            cr_spec["modelSubPath"] = sub
    else:
        # host model dir -> the container path the argv already references.
        cr_spec["modelHostPath"] = spec.model_path
    # Which node taints this run may ignore. A CRD that predates the tolerations
    # field has the API server prune this silently, and a pod on a tainted GPU
    # pool stays Pending, naming nothing. INSTALL.md states the version this
    # backend expects.
    tolerations = _tolerations(_gpu_count(spec), settings)
    if tolerations:
        cr_spec["tolerations"] = tolerations
    pull_secrets = [s["name"] for s in _image_pull_secrets(settings)]
    if pull_secrets:
        cr_spec["imagePullSecrets"] = pull_secrets
    # Safe substitute for `--ipc=host`: the operator turns sharedMemoryMB into an
    # in-memory /dev/shm emptyDir (see ../../autotune_operator). GPU pods only.
    if _gpu_count(spec) > 0 and settings.k8s_shm_size_mb > 0:
        cr_spec["sharedMemoryMB"] = settings.k8s_shm_size_mb
    if settings.k8s_run_ttl_seconds:
        cr_spec["ttlSeconds"] = settings.k8s_run_ttl_seconds
    selector = _node_selector(spec, settings)
    if selector:
        cr_spec["nodeSelector"] = selector
    if _node_affinity(spec):
        # The TuningRun CRD has a nodeSelector and no affinity: several allowed
        # nodes cannot be said here, so the run may land on any node the
        # machine matches. Deployment mode says it.
        logger.warning(
            "run %s may use nodes %s, which a %s cannot express; set the cluster's "
            "workload kind to deployment", spec.run_id, spec.allowed_nodes, settings.k8s_cr_kind,
        )
    return {
        "apiVersion": f"{settings.k8s_cr_group}/{settings.k8s_cr_version}",
        "kind": settings.k8s_cr_kind,
        "metadata": {
            "name": spec.container_name,
            "namespace": settings.k8s_namespace,
            "labels": _labels(spec),
        },
        "spec": cr_spec,
    }


def _phase(cr: dict) -> str:
    """The CR's phase (custom mode), lower-cased, from whichever status field the
    operator populates. Tolerant by design: the schema is TBD."""
    status = (cr or {}).get("status") or {}
    for key in ("phase", "state"):
        value = status.get(key)
        if isinstance(value, str) and value:
            return value.lower()
    conditions = status.get("conditions") or []
    if conditions and isinstance(conditions[-1], dict):
        return str(conditions[-1].get("type", "")).lower()
    return ""


def _endpoint_from_cr(cr: dict | None, spec: LaunchSpec) -> str:
    """Custom mode: prefer a URL the operator publishes in status; fall back to
    the spec's host:port."""
    status = (cr or {}).get("status") or {}
    url = status.get("url") or status.get("endpoint")
    return url if isinstance(url, str) and url else spec.endpoint_url


# The node labels GPU-feature-discovery publishes, so capacity and card type are
# a read of the cluster rather than a hand-typed guess. `product` is the exact
# model ("NVIDIA-H100-80GB-HBM3"); allocatable `nvidia.com/gpu` is the count the
# scheduler will actually hand out.
_GPU_PRODUCT_LABEL = "nvidia.com/gpu.product"
_GPU_RESOURCE = "nvidia.com/gpu"

# The smoke test's probe pod only has to be SCHEDULED — placement is the
# question, and it is answered before any image is pulled — so the image is
# never waited on and an air-gapped node that cannot fetch it still answers.
SMOKE_POD_IMAGE = "registry.k8s.io/pause:3.9"
SMOKE_LABEL = "autotune.modelsphere.dev/smoke"
_SMOKE_POD_WAIT_SECONDS = 40
# A campaign preflight's probe Jobs: the campaign's own images, on the
# machine's node, and the model mounted the way a run mounts it.
PREFLIGHT_LABEL = "autotune.modelsphere.dev/preflight"
_PREFLIGHT_WAIT_SECONDS = 45
# A waiting reason that settles the image question: the node could not get it.
_IMAGE_PULL_FAILURES = {"ErrImagePull", "ImagePullBackOff", "InvalidImageName",
                        "ErrImageNeverPull"}
# The kubelet listens on every node, so a connect to it says whether the
# platform can route to the node's address at all — which a NodePort needs.
_KUBELET_PORT = 10250


def _credential_problem(exc: Exception) -> str:
    """A cluster error as the thing to go and fix."""
    text = str(exc)
    if "Unauthorized" in text:
        return (
            "the API server rejected the credential (401). A ServiceAccount token "
            "stops working when the account or its secret is deleted or rotated on "
            "the cluster's side — paste a fresh kubeconfig on the cluster"
        )
    if "Forbidden" in text:
        return f"authenticated, but not allowed: {text[:300]}"
    return f"cannot reach the API server: {text[:300]}"


def _node_addresses(node: dict) -> list[str]:
    return [
        str(addr.get("address") or "")
        for addr in (node.get("status") or {}).get("addresses") or []
        if addr.get("type") == "InternalIP"
    ]


def _node_ready(node: dict) -> bool:
    for cond in (node.get("status") or {}).get("conditions") or []:
        if cond.get("type") == "Ready":
            return cond.get("status") == "True"
    return False


def _tcp_reachable(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pod_gpu_request(pod: dict, resource: str) -> int:
    """GPUs this pod asks the scheduler for, summed over its containers and read
    from the pod's own spec — the number the scheduler actually weighed, not the
    one we believe we requested."""
    spec = pod.get("spec") or {}

    def requested(container: dict) -> int:
        resources = container.get("resources") or {}
        limits = resources.get("limits") or {}
        requests = resources.get("requests") or {}
        return _quantity_int(requests.get(resource, limits.get(resource, 0)))

    running = sum(requested(c) for c in spec.get("containers", []))
    sidecars = peak = 0
    for container in spec.get("initContainers", []):
        cards = requested(container)
        peak = max(peak, sidecars + cards)
        if container.get("restartPolicy") == "Always":
            sidecars += cards
    return max(peak, running + sidecars) + _quantity_int((spec.get("overhead") or {}).get(resource))


def _selector_requirement_matches(requirement: dict, attributes: dict) -> bool:
    key = requirement["key"]
    value = attributes.get(key)
    values = requirement.get("values") or []
    operator = requirement["operator"]
    if operator == "In":
        return value in values
    if operator == "NotIn":
        return value not in values
    if operator == "Exists":
        return key in attributes
    if operator == "DoesNotExist":
        return key not in attributes
    if operator in ("Gt", "Lt") and value is not None and len(values) == 1:
        try:
            actual, threshold = int(value), int(values[0])
        except ValueError:
            return False
        return actual > threshold if operator == "Gt" else actual < threshold
    return False


def _pod_matches_node(spec: dict, node: dict) -> bool:
    labels = (node.get("metadata") or {}).get("labels") or {}
    if any(labels.get(key) != value for key, value in (spec.get("nodeSelector") or {}).items()):
        return False
    affinity = (spec.get("affinity") or {}).get("nodeAffinity") or {}
    required = affinity.get("requiredDuringSchedulingIgnoredDuringExecution")
    if required is None:
        return True
    fields = {"metadata.name": _node_name(node)}
    for term in required.get("nodeSelectorTerms") or []:
        expressions = term.get("matchExpressions") or []
        field_rules = term.get("matchFields") or []
        if not expressions and not field_rules:
            continue
        if (all(_selector_requirement_matches(rule, labels) for rule in expressions)
                and all(_selector_requirement_matches(rule, fields) for rule in field_rules)):
            return True
    return False


def _hami_pool(labels: dict, annotations: dict) -> str:
    return (annotations.get("hami.io/resource-pool")
            or labels.get("compute.rise.io/pool")
            or annotations.get("compute.rise.io/pool") or "")


def _gpu_pods_fit(free: list[int], requests: dict[int, int]) -> bool:
    """Fit GPU pod counts by size. Only split prefill/decode has two GPU pod sizes."""
    sizes = sorted(requests, reverse=True)
    largest = sizes[0]
    needed = requests[largest]
    if sum(cards // largest for cards in free) < needed:
        return False
    if len(sizes) == 1:
        return True

    smaller = sizes[1]
    # For every count of larger pods placed so far, retain the maximum room
    # for smaller pods. Larger pods can leave different remainders on each node.
    small_slots = {0: 0}
    for cards in free:
        next_slots: dict[int, int] = {}
        for placed, slots in small_slots.items():
            for here in range(min(cards // largest, needed - placed) + 1):
                count = placed + here
                available = slots + (cards - here * largest) // smaller
                next_slots[count] = max(next_slots.get(count, 0), available)
        small_slots = next_slots
    return small_slots[needed] >= requests[smaller]


def _pod_allowed_nodes(pod: dict) -> set[str]:
    """The hostnames a pod is limited to (LaunchSpec.allowed_nodes), read back
    from its own spec: the nodeSelector's hostname, or the affinity's list."""
    spec = pod.get("spec") or {}
    pinned = (spec.get("nodeSelector") or {}).get(HOSTNAME_LABEL)
    if pinned:
        return {pinned}
    terms = (
        ((spec.get("affinity") or {}).get("nodeAffinity") or {})
        .get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    ).get("nodeSelectorTerms") or []
    out: set[str] = set()
    for term in terms:
        for expr in term.get("matchExpressions") or []:
            if expr.get("key") == HOSTNAME_LABEL and expr.get("operator") == "In":
                out.update(expr.get("values") or [])
    return out


def _pod_label_requirements(pod: dict) -> list[tuple[str, str, list[str]]]:
    """What the pod requires of a node's labels, as (key, operator, values).

    Its own `nodeSelector` (each pair is an equality requirement) plus the
    required node affinity's match expressions. The hostname key is left out:
    `_pod_allowed_nodes` already answers that one, and it is the only
    requirement we can check against node NAMES rather than labels.

    Operators we cannot evaluate exactly (Gt, Lt) are dropped rather than
    guessed — a requirement we misread would accuse the wrong label.
    """
    spec = pod.get("spec") or {}
    out: list[tuple[str, str, list[str]]] = [
        (key, "In", [str(value)])
        for key, value in (spec.get("nodeSelector") or {}).items()
        if key != HOSTNAME_LABEL
    ]
    terms = (
        ((spec.get("affinity") or {}).get("nodeAffinity") or {})
        .get("requiredDuringSchedulingIgnoredDuringExecution") or {}
    ).get("nodeSelectorTerms") or []
    for term in terms:
        for expr in term.get("matchExpressions") or []:
            key, operator = str(expr.get("key") or ""), str(expr.get("operator") or "")
            if key and key != HOSTNAME_LABEL and operator in _LABEL_OPERATORS:
                out.append((key, operator, [str(v) for v in expr.get("values") or []]))
    return out


def _label_satisfies(carried: str | None, operator: str, values: list[str]) -> bool:
    """Does a node carrying `carried` for the key (None = not labelled at all)
    satisfy this requirement?"""
    if operator == "In":
        return carried in values
    if operator == "NotIn":
        return carried is not None and carried not in values
    if operator == "Exists":
        return carried is not None
    return carried is None  # DoesNotExist


def _unmet_requirement(
    nodes: list[dict], requirements: list[tuple[str, str, list[str]]]
) -> tuple[tuple[str, str, list[str]], dict[str, str]] | None:
    """The first requirement NO candidate node satisfies, with what each of
    them carries for that key instead; None when every requirement has at least
    one node that meets it.

    One requirement at a time on purpose: a pod can ask for several labels, and
    naming the first unmet one with the values beside it is what a reader acts
    on. "No node matches" alone is what sent people to the wrong page.
    """
    if not nodes:
        return None
    for key, operator, values in requirements:
        labels = [((node.get("metadata") or {}).get("labels") or {}) for node in nodes]
        if any(_label_satisfies(ls.get(key), operator, values) for ls in labels):
            continue
        carried = {
            _node_name(node): str(ls.get(key)) if ls.get(key) is not None else "(unset)"
            for node, ls in zip(nodes, labels, strict=True)
        }
        return ((key, operator, values), carried)
    return None


def _requirement_text(key: str, operator: str, values: list[str]) -> str:
    if operator == "In":
        return f"{key}={values[0]}" if len(values) == 1 else f"{key} in {sorted(values)}"
    if operator == "NotIn":
        return f"{key} not in {sorted(values)}"
    return f"{key} {operator.lower()}"


def _node_name(node: dict) -> str:
    return str((node.get("metadata") or {}).get("name") or "")


def _node_gpu_count(node: dict, resource: str = _GPU_RESOURCE) -> int:
    """Allocatable GPUs on a node — what the scheduler can place, not the raw
    installed count (which a drained or partly-reserved node overstates)."""
    alloc = (node.get("status") or {}).get("allocatable") or {}
    try:
        return int(alloc.get(resource, 0) or 0)
    except (TypeError, ValueError):
        return 0


CORDON_TAINT = "node.kubernetes.io/unschedulable"


def _tolerates_cordon(settings: Settings | None) -> bool:
    """Whether this cluster's pods carry the cordon's toleration. An admin who
    cordons GPU nodes to keep everything else off them, for this platform to
    use, adds `node.kubernetes.io/unschedulable:NoSchedule` to the cluster's
    tolerations: the scheduler then places our pods there and nothing else."""
    return settings is not None and any(
        t["key"] == CORDON_TAINT and t.get("effect", "NoSchedule") == "NoSchedule"
        and not t.get("value")
        for t in _tolerations(0, settings)
    )


def _cordon_reason(nodes: list[dict], settings: Settings) -> str:
    if _tolerates_cordon(settings):
        return ""
    blocked = [_node_name(n) for n in nodes if (n.get("spec") or {}).get("unschedulable")
               and _node_ready(n)]
    if not blocked:
        return ""
    return (f"{blocked[0]} is cordoned and AutoTune cluster settings lack the "
            f"{CORDON_TAINT}:NoSchedule toleration")


def _node_takes_pods(node: dict, settings: Settings | None = None) -> bool:
    """Ready, and not cordoned unless our pods tolerate the cordon: a node the
    scheduler places our new pods on."""
    if (node.get("spec") or {}).get("unschedulable") and not _tolerates_cordon(settings):
        return False
    return any(
        cond.get("type") == "Ready" and cond.get("status") == "True"
        for cond in (node.get("status") or {}).get("conditions") or []
    )


def _node_gpu_type(node: dict, product_label: str = _GPU_PRODUCT_LABEL) -> str:
    """The node's canonical card type from its GPU product label, or "" if the
    label is absent or names a card the platform does not know yet."""
    labels = (node.get("metadata") or {}).get("labels") or {}
    return normalize_gpu_type(str(labels.get(product_label) or ""))


class K8sDriver(DeploymentDriver):
    name = "k8s"

    def __init__(
        self,
        api: K8sApi | None = None,
        settings: Settings | K8sClusterSettings | None = None,
        cluster_id: int | None = None,
    ):
        # `settings` is the pre-clusters / test injection path: a Settings (or an
        # already-resolved cluster) pins this driver to that one object. Real
        # callers pass `cluster_id` and the machine's cluster is resolved from
        # the `clusters` table, falling back to `AUTOTUNE_K8S_*` when it is None.
        self.settings = (
            as_cluster(settings) if settings is not None else resolve_cluster(cluster_id)
        )
        # Built lazily via the factory unless injected (tests pass a fake). The
        # default transport is `unavailable`, so a misconfigured platform fails
        # with a specific message rather than a cryptic connection error.
        self._api = api

    @property
    def api(self) -> K8sApi:
        if self._api is None:
            self._api = get_k8s_api(self.settings)
        return self._api

    @property
    def _mode(self) -> str:
        return self.settings.k8s_workload_kind

    @property
    def _resource(self) -> str:
        """The resource the run's primary object lives under — a Deployment, or
        the CR. get/attach/teardown address this."""
        return "deployment" if self._mode == "deployment" else _cr_resource(self.settings)

    def _run_selector(self, spec_or_handle) -> str:
        name = getattr(spec_or_handle, "container_name", "") or ""
        if getattr(spec_or_handle, "workload", False):
            # A policy container is a Job, and its pod carries our own policy
            # label. Falling through to the engine branches would be actively
            # wrong, not merely empty: in deployment mode the run id is parsed
            # off the end of the name, so `autotune-policy-5` would select
            # ENGINE run 5's pods and read another run's logs.
            return f"{POLICY_LABEL}={name}"
        if self._mode != "deployment":
            # Custom mode: the operator owns the pods and labels them its own way
            # (value = the run's object name), so logs/environment/exit-info must
            # select on THAT label — not the one the driver sets itself, which is
            # only on the objects the driver creates in deployment mode.
            return f"{self.settings.k8s_cr_pod_label}={name}"
        # Deployment mode: the driver labels its own pods by run id. A handle
        # carries the container name (autotune-run-<id>); recover the id from it
        # so logs/state work from either a spec or a handle.
        run = getattr(spec_or_handle, "run_id", None)
        if run is None:
            run = name.rsplit("-", 1)[-1] if name else ""
        return f"{RUN_LABEL}={run}"

    # -- DeploymentDriver ----------------------------------------------------

    def _pod_gpu_holds(
        self, resource: str, candidate_nodes: list[dict] | None = None, *, whole_pool: str = "",
    ) -> tuple[dict[str, int], int]:
        held: dict[str, int] = {}
        unbound = 0
        for pod in self.api.list_cluster_pods():
            spec = pod.get("spec") or {}
            cards = _pod_gpu_request(pod, resource)
            node = spec.get("nodeName")
            if node:
                held[node] = held.get(node, 0) + cards
                continue
            if whole_pool and cards:
                metadata = pod.get("metadata") or {}
                pod_pool = _hami_pool(
                    metadata.get("labels") or {}, metadata.get("annotations") or {},
                )
                if pod_pool and pod_pool != whole_pool:
                    continue
            if cards and (candidate_nodes is None or any(
                cards <= _node_gpu_count(candidate, resource) and _pod_matches_node(spec, candidate)
                for candidate in candidate_nodes
            )):
                unbound += cards
        return held, unbound

    def _free_whole_cards(self, pool: str) -> dict[str, int]:
        """HAMi RPM records the owning pool and allocations of each physical device."""
        free: dict[str, int] = {}
        for device in self.api.list(HAMI_DEVICES):
            spec = device["spec"]
            if (spec.get("poolRef") or {}).get("name") != pool:
                continue
            status = device.get("status") or {}
            if status.get("discovered") and status.get("healthy") and not status.get("allocations"):
                node = spec["identity"]["nodeName"]
                free[node] = free.get(node, 0) + 1
        return free

    def _check_pool_capacity(
        self, spec: LaunchSpec, selector: dict, allowed_nodes: list[str],
        resource: str, requests: dict[int, int], *, whole_pool: str = "",
    ) -> None:
        if not self.settings.k8s_check_pool_capacity or not requests:
            return
        # Namespace-only pools still need a fresh quota check before apply.
        selected = bool(selector or allowed_nodes or whole_pool)
        per_pod = max(requests)
        total = sum(cards * count for cards, count in requests.items())
        labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
        pool = labels or "any node"
        if whole_pool:
            pool = f"HAMi pool {whole_pool} on {pool}"
        reason = None
        waiting_for = WaitingFor.CARDS
        reading = "candidate nodes"
        try:
            nodes = self.api.list("nodes", label_selector=labels) if selected else []
            if allowed_nodes:
                pool += f" (hosts: {', '.join(allowed_nodes)})"
                nodes = [
                    n for n in nodes if (n["metadata"].get("labels") or {}).get(HOSTNAME_LABEL)
                    in allowed_nodes
                ]
            ready = [n for n in nodes if _node_takes_pods(n, self.settings)]
            held: dict[str, int] = {}
            unbound = 0
            by_node = None
            if whole_pool and ready:
                reading = "GPUDevice inventory"
                try:
                    by_node = self._free_whole_cards(whole_pool)
                except HamiInventoryMissing:
                    # Without per-device ownership only explicitly labelled nodes qualify.
                    ready = [
                        n for n in ready
                        if (n["metadata"].get("labels") or {}).get("compute.rise.io/pool")
                        == whole_pool
                    ]
            if by_node is not None:
                free = [min(_node_gpu_count(n, resource), by_node.get(_node_name(n), 0))
                        for n in ready]
                try:
                    _, unbound = self._pod_gpu_holds(resource, ready, whole_pool=whole_pool)
                except Exception as exc:
                    logger.warning(
                        "Run %s: pod occupancy unavailable for %s; using HAMi inventory: %s",
                        spec.run_id, pool, exc,
                    )
            else:
                if ready:
                    reading = "pod occupancy"
                    try:
                        held, unbound = self._pod_gpu_holds(resource, ready, whole_pool=whole_pool)
                    except (K8sForbidden, NotImplementedError):
                        # Allocatable is only an upper bound. Still check fit and quota.
                        logger.warning(
                            "Run %s: pod listing forbidden for %s, scheduler will check occupancy",
                            spec.run_id, pool,
                        )
                free = [max(0, _node_gpu_count(n, resource) - held.get(_node_name(n), 0))
                        for n in ready]
        except Exception as exc:
            if not whole_pool and isinstance(exc, (K8sForbidden, NotImplementedError)):
                # Read-only cluster visibility is optional for ordinary node pools.
                logger.warning("Run %s: capacity unknown for %s; using Kubernetes placement: %s",
                               spec.run_id, pool, exc)
            else:
                reason = f"{pool}: {reading} is unavailable ({exc})"
        else:
            if selected and not nodes:
                reason = f"no nodes match {pool}"
                waiting_for = WaitingFor.PLACEMENT
            elif selected and not ready:
                reason = _cordon_reason(nodes, self.settings) or (
                    f"no Ready, schedulable nodes in {pool}"
                )
            elif unbound:
                reason = (f"{pool} has {unbound} GPU(s) requested by pods not yet assigned "
                          "to a node; capacity is unknown until Kubernetes schedules them")
            elif ready and (sum(free) < total or not _gpu_pods_fit(free, requests)):
                reason = (f"{pool} has at most {max(free)} free on one node "
                          f"and {sum(free)} free in total")
        # A namespace Role can read quota even without cluster-wide node or pod access.
        if reason is None:
            try:
                quota = self._quota_budget(resource)
            except K8sError:
                reason = f"namespace {self.settings.k8s_namespace} GPU quota is unreadable"
            else:
                if quota is None or quota[1] >= total:
                    return
                reason = (f"namespace {self.settings.k8s_namespace} quota has "
                          f"{quota[1]} free for {pool}")
        # Recovery after an apply succeeded but its database transaction did not:
        # the existing workload may itself be using the last available cards.
        if self.api.get(self._resource, spec.container_name) is None:
            demand = ", ".join(
                f"{count} × {cards}" for cards, count in sorted(requests.items(), reverse=True)
            )
            raise LaunchDeferred(
                f"{reason}; need {per_pod} x {resource} on one node "
                f"(pods × cards: {demand}; {total} cards total)",
                waiting_for,
            )

    def launch(self, spec: LaunchSpec) -> tuple[DeploymentHandle, str]:
        if (self._mode == "deployment" and not spec.machine.cpu_only
                and not self.settings.k8s_allow_legacy_deployment):
            raise RuntimeError(
                "cluster setup: legacy Deployment engine launches are disabled. Use LLMService."
            )
        manifests = render_workload(spec, self.settings)
        cards = _gpu_count(spec)
        self._check_pool_capacity(
            spec, _node_selector(spec, self.settings),
            spec.allowed_nodes if self._mode == "deployment" else [],
            self.card_request_resource(), {cards: 1} if cards else {},
        )
        # apply, not create: idempotent, so a relaunch of the same run replaces
        # any stale objects rather than colliding on the name. A Service on the
        # cluster's fixed NodePort goes first: refused, nothing else is applied.
        fixed = self._mode == "deployment" and bool(self.settings.k8s_service_nodeport)
        ordered = (
            sorted(manifests, key=lambda m: m.get("kind") != "Service") if fixed else manifests
        )
        try:
            self.api.apply(ordered)
        except K8sError as exc:
            if not (fixed and port_taken(exc)):
                raise
            # A transport that applies the set in one call may have made the
            # Deployment anyway; it must not hold cards while the run waits.
            self.teardown(DeploymentHandle(
                driver=self.name, container_name=spec.container_name, machine=spec.machine,
                endpoint_url="",
            ))
            raise self._port_refused() from exc
        handle = DeploymentHandle(
            driver=self.name,
            container_name=spec.container_name,
            machine=spec.machine,
            endpoint_url=self._resolve_endpoint(spec),
        )
        # The "exact launch command" is the manifest set it was applied from —
        # the reproducible artifact, the way the docker run line is for ssh.
        return handle, f"kubectl apply -f - <<'EOF'\n{_yaml_ish(manifests)}\nEOF"

    def state(self, handle: DeploymentHandle) -> DeploymentState:
        primary = self.api.get(self._resource, handle.container_name)
        if primary is None:
            return DeploymentState.GONE
        if self._mode == "deployment":
            # Readiness comes from the pods' Ready condition — kubelet's own
            # /v1/models probe — not an HTTP call from the worker. That is both
            # more correct (kubelet reaches the pod IP; the worker may not) and
            # what lets this work without cluster-external networking.
            return self._pod_state(self._run_selector(handle))
        # custom mode: the operator owns readiness — it gates on the pod's own
        # /v1/models probe (kubelet, from inside the cluster) and reports the
        # result as status.phase. Trust that rather than probing the endpoint
        # ourselves, which the worker often cannot reach. Ready → READY; a
        # failed/expired phase → CRASHED; anything else (pending/starting) →
        # still coming up.
        phase = _phase(primary)
        if phase in _FAILED_PHASES:
            return DeploymentState.CRASHED
        if phase == "ready":
            return DeploymentState.READY
        # The operator reports "starting" until its own /v1/models probe passes,
        # which never happens for a pod wedged before the engine runs (a model
        # hostPath missing from the node, an unpullable image). The operator does
        # not surface those, so inspect the pod ourselves and fail fast with a
        # real reason — EXCEPT the transient ones (unschedulable), which are a
        # queue, not a wedge: those read as still-coming-up so the pod gets its
        # chance to schedule when a node frees GPUs, bounded by the startup
        # timeout rather than failed on the spot.
        reason = self.failure_reason(handle)
        if reason is not None and reason[0] not in _TRANSIENT_FAILURE_CLASSES:
            return DeploymentState.CRASHED
        return DeploymentState.STARTING

    def _pod_state(self, selector: str) -> DeploymentState:
        """READY/CRASHED/STARTING from the run's pods. Called only when the
        primary object exists, so 'no pods yet' is STARTING (scheduling), never
        GONE."""
        try:
            pods = self.api.list("pods", selector)
        except Exception:
            return DeploymentState.STARTING
        any_crashed = False
        for pod in pods:
            status = pod.get("status") or {}
            for cond in status.get("conditions") or []:
                if cond.get("type") == "Ready" and cond.get("status") == "True":
                    return DeploymentState.READY
            for container in status.get("containerStatuses") or []:
                waiting = (container.get("state") or {}).get("waiting") or {}
                if waiting.get("reason") in _POD_FAILED_REASONS:
                    any_crashed = True
                terminated = (container.get("state") or {}).get("terminated") or {}
                if terminated and terminated.get("exitCode") not in (0, None):
                    any_crashed = True
                if _restarted_before_ready(container):
                    any_crashed = True
        return DeploymentState.CRASHED if any_crashed else DeploymentState.STARTING

    def incarnation(self, handle: DeploymentHandle) -> str | None:
        """Every pod of the run with its containers' restart count. A
        Deployment brings a dead engine back under the same name, so a pod
        uid or a restart count that changed means a new engine process."""
        try:
            pods = self.api.list("pods", self._run_selector(handle))
        except Exception:
            return None
        parts = []
        for pod in pods:
            uid = (pod.get("metadata") or {}).get("uid") or ""
            restarts = sum(
                int(c.get("restartCount") or 0)
                for c in (pod.get("status") or {}).get("containerStatuses") or []
            )
            if uid:
                parts.append(f"{uid}:{restarts}")
        return ",".join(sorted(parts)) or None

    def logs(self, handle: DeploymentHandle, tail: int = 200) -> str:
        return self.api.logs(self._run_selector(handle), tail=tail)

    # The engine's container in a run's pod, by the name the charts and our
    # own Deployment give it; else the pod's first.
    _ENGINE_CONTAINER_NAMES = ("sglang", "vllm", "engine")

    def exec_in(self, handle: DeploymentHandle, command: str, timeout: int) -> tuple[int, str]:
        pods = [
            p for p in self.api.list("pods", self._run_selector(handle))
            if (p.get("status") or {}).get("phase") == "Running"
        ]
        if not pods:
            raise RuntimeError(f"no running pod for {handle.container_name}")
        # A gang's leader is rank 0; it sorts first by name.
        pod = sorted(pods, key=lambda p: p["metadata"]["name"])[0]
        names = [c.get("name", "") for c in (pod.get("spec") or {}).get("containers") or []]
        first = names[0] if names else ""
        container = next((n for n in names if n in self._ENGINE_CONTAINER_NAMES), first)
        try:
            return self.api.exec(
                pod["metadata"]["name"], container, ["sh", "-c", command], timeout
            )
        except K8sError as exc:
            raise RuntimeError(str(exc)) from exc

    def teardown(self, handle: DeploymentHandle) -> None:
        # Idempotent by contract; the transport treats NotFound as success.
        if handle.workload:
            # The transport deletes a Job with Background propagation, so the
            # pod goes with it rather than being orphaned still running.
            self.api.delete("job", handle.container_name)
            return
        self.api.delete(self._resource, handle.container_name)
        if self._mode == "deployment":
            # The Service shares the run's name; delete it too so a pool is not
            # slowly filled with orphan Services.
            self.api.delete("service", handle.container_name)

    def _port_refused(self) -> LaunchDeferred:
        """The deferral for a launch refused the cluster's fixed NodePort,
        naming the Service that holds it when it is in our namespace, and the
        AutoTune run it was made for when it carries one's labels."""
        holder = self._port_holder()
        name = str(((holder or {}).get("metadata") or {}).get("name") or "")
        labels = ((holder or {}).get("metadata") or {}).get("labels") or {}
        run = labels.get(RUN_LABEL) if labels.get(MANAGED_LABEL) == "true" else None
        return LaunchDeferred(
            node_port_taken(self.settings, name), WaitingFor.NODE_PORT,
            holder_service=name,
            holder_run=int(run) if run and str(run).isdigit() else None,
        )

    def _port_holder(self) -> dict | None:
        """The Service in our namespace on the fixed NodePort, None when none
        is (one in another namespace holds it) or the list cannot be read."""
        node_port = int(self.settings.k8s_service_nodeport or 0)
        try:
            services = self.api.list("service")
        except Exception:
            return None
        for svc in services:
            ports = (svc.get("spec") or {}).get("ports") or []
            if any(p.get("nodePort") == node_port for p in ports):
                return svc
        return None

    def release_orphan_port(self, service: str, run_id: int) -> bool:
        svc = self.api.get("service", service)
        if svc is None:
            return True
        labels = (svc.get("metadata") or {}).get("labels") or {}
        if labels.get(MANAGED_LABEL) != "true" or labels.get(RUN_LABEL) != str(run_id):
            return False
        self.api.delete("service", service)
        return self.api.get("service", service) is None

    def release_leftovers(self, spec: LaunchSpec) -> bool:
        """The run's Service on the cluster's fixed NodePort: deleted with the
        Deployment, but if that failed it would hold the port after the run."""
        if not (self._mode == "deployment" and self.settings.k8s_service_nodeport):
            return True
        self.api.delete("service", spec.container_name)
        return self.api.get("service", spec.container_name) is None

    def attach(self, spec: LaunchSpec) -> DeploymentHandle | None:
        if self.api.get(self._resource, spec.container_name) is None:
            return None
        return DeploymentHandle(
            driver=self.name,
            container_name=spec.container_name,
            machine=spec.machine,
            endpoint_url=self._resolve_endpoint(spec),
        )

    def exit_info(self, handle: DeploymentHandle) -> tuple[int | None, bool]:
        """Exit code + OOM flag from the run's pods, when the cluster still
        holds them. Best-effort."""
        try:
            pods = self.api.list("pods", self._run_selector(handle))
        except Exception:
            return (None, False)
        for key in ("state", "lastState"):
            # A container the cluster restarted runs again: its exit is the
            # last state, not the current one.
            for pod in pods:
                statuses = (pod.get("status") or {}).get("containerStatuses") or []
                for container in statuses:
                    terminated = (container.get(key) or {}).get("terminated")
                    if terminated:
                        code = terminated.get("exitCode")
                        oom = terminated.get("reason") == "OOMKilled"
                        return (code if isinstance(code, int) else None, oom)
        return (None, False)

    def failure_reason(self, handle: DeploymentHandle) -> tuple[str, str] | None:
        """Why the run's pod is wedged, as (failure_class, human message), read
        straight from the pod and its events — so a run that never produced a
        log still carries a real reason (FailedMount, ImagePullBackOff,
        Unschedulable, …) instead of a generic "not ready" timeout. None when
        nothing looks wrong. Best-effort: a transport that cannot read pods or
        events simply yields no reason."""
        try:
            pods = self.api.list("pods", self._run_selector(handle))
        except Exception:
            return None
        for pod in pods:
            status = pod.get("status") or {}
            for container in status.get("containerStatuses") or []:
                waiting = (container.get("state") or {}).get("waiting") or {}
                reason = waiting.get("reason")
                if reason in _POD_FAILED_REASONS:
                    return (_failure_class_for(reason), waiting.get("message") or reason)
                if not _pod_ready(pod) and _restarted_before_ready(container):
                    last = (container.get("lastState") or {}).get("terminated") or {}
                    return (
                        "crash_loop",
                        f"the engine exited before it was ready (exit code {last.get('exitCode')}"
                        f"{', ' + last['reason'] if last.get('reason') else ''}) and the cluster "
                        f"restarted it {int(container.get('restartCount') or 0)} time(s)",
                    )
                term = (container.get("state") or {}).get("terminated") or {}
                if term and term.get("exitCode") not in (0, None):
                    if term.get("reason") == "OOMKilled":
                        return ("oom", "engine container was OOMKilled")
                    return (
                        "engine_exited",
                        f"container exited with code {term.get('exitCode')} "
                        f"({term.get('reason') or 'Error'})",
                    )
            for cond in status.get("conditions") or []:
                if (
                    cond.get("type") == "PodScheduled"
                    and cond.get("status") == "False"
                    and cond.get("reason") == "Unschedulable"
                ):
                    message = cond.get("message") or "no node fits the pod"
                    return self._placement_verdict(handle, pod, message)
            # Scheduled but stuck before the container starts — the reason lives
            # only in the pod's Warning events (e.g. a hostPath model missing).
            event_failure = self._event_failure(pod)
            if event_failure is not None:
                return event_failure
        return None

    def _placement_verdict(
        self, handle: DeploymentHandle, pod: dict, message: str
    ) -> tuple[str, str]:
        """Unschedulable means one of two opposite things, and the difference
        decides whether the run waits or dies.

        BUSY — every node that could take this pod is full. Waiting is the
        whole answer: the pod schedules the moment production or a previous
        round gives cards back. This is the normal state of a shared cluster,
        and a lease on a k8s pool is a licence to sit in that queue.

        IMPOSSIBLE — no node could ever take it: a `node_selector` matching
        nothing (a typo, or a node that left the cluster), or more cards than
        the biggest matched node physically has. Waiting here is a campaign
        quietly doing nothing until its lease expires, so it fails now, with
        the arithmetic that proves it.

        The GPU request is read from the pod's own spec rather than from what
        we think we asked for — the operator renders the pod, so its spec is
        what the scheduler actually weighed. Anything we cannot read leaves
        the verdict at "busy": failing a run needs proof, waiting does not.
        """
        selector = (handle.machine.node_selector or self.settings.k8s_node_selector).strip()
        try:
            nodes = (
                self.api.list("nodes", label_selector=selector)
                if selector
                else self.api.list("nodes")
            )
        except Exception:
            return ("unschedulable", message)
        if selector and not nodes:
            return (
                "unplaceable",
                f"no cluster node matches this machine's node selector ({selector}); "
                "the pod can never be scheduled — fix the selector on the Resources page",
            )
        allowed = _pod_allowed_nodes(pod)
        if allowed:
            nodes = [n for n in nodes if _node_name(n) in allowed]
            if not nodes:
                return (
                    "unplaceable",
                    f"none of the nodes this run may use ({', '.join(sorted(allowed))}) "
                    f"is a node of this machine ({selector or 'any node'}); the pod can "
                    "never be scheduled",
                )
        resource = self.card_request_resource()
        want = _pod_gpu_request(pod, resource)
        if want > 0 and nodes:
            biggest = max((_node_gpu_count(node, resource) for node in nodes), default=0)
            if want > biggest:
                return (
                    "unplaceable",
                    f"pod asks for {want} x {resource} but the "
                    f"largest node matching {selector or 'this cluster'} has {biggest} "
                    "allocatable; no amount of waiting fits it",
                )
        # Cards are not the shortage: no node carries a label the pod requires.
        # Name the label and what the candidate nodes carry instead — this is
        # the difference between "the cluster is busy" (wait) and "this pod
        # asks for something that moved" (change the ask or the labels).
        unmet = _unmet_requirement(nodes, _pod_label_requirements(pod))
        if unmet is not None:
            (key, operator, values), carried = unmet
            carries = ", ".join(f"{name} has {value}" for name, value in sorted(carried.items()))
            return (
                NO_MATCHING_NODE,
                f"{message} — the pod requires "
                f"{_requirement_text(key, operator, values)}, which no node it may use "
                f"carries: {carries}. Waiting will not place it: change the ask or the "
                "node labels",
            )
        return ("unschedulable", message)

    def _event_failure(self, pod: dict) -> tuple[str, str] | None:
        """The newest terminal Warning event for a pod, as (failure_class,
        message). Best-effort — needs the transport to list events."""
        name = (pod.get("metadata") or {}).get("name")
        if not name:
            return None
        try:
            events = self.api.list("events")
        except Exception:
            return None
        best: tuple[str, str, str] | None = None  # (timestamp, reason, message)
        for event in events:
            if event.get("type") != "Warning":
                continue
            involved = event.get("involvedObject") or {}
            if involved.get("kind") != "Pod" or involved.get("name") != name:
                continue
            reason = event.get("reason")
            if reason not in _POD_FAILED_EVENT_REASONS:
                continue
            ts = event.get("lastTimestamp") or event.get("eventTime") or ""
            if best is None or ts >= best[0]:
                best = (ts, reason, event.get("message") or "")
        if best is None:
            return None
        _, reason, message = best
        return (_failure_class_for(reason), message or reason)

    def startup_status(self, handle: DeploymentHandle) -> dict[str, Any]:
        """Whether the run's pod is still coming up (scheduling / pulling its
        image) or has a container actually running.

        Read straight from the pod: any container with a `running` state means
        the image is pulled and the engine process is up (loading the model);
        anything else — no pods yet, or containers still `waiting` — is the
        pull/schedule phase. Best-effort; an unreadable pod reads as 'unknown'
        so the caller keeps its single-timeout behaviour."""
        try:
            pods = self.api.list("pods", self._run_selector(handle))
        except Exception:
            return {"phase": "unknown", "running_since": None}
        if not pods:
            # The primary object exists (checked before this is called) but no
            # pod is scheduled yet — still coming up, not wedged.
            return {"phase": "pulling", "running_since": None}
        running_since: str | None = None
        for pod in pods:
            for container in (pod.get("status") or {}).get("containerStatuses") or []:
                started = ((container.get("state") or {}).get("running") or {}).get("startedAt")
                if started and (running_since is None or started < running_since):
                    running_since = started  # earliest running container
        if running_since:
            return {"phase": "running", "running_since": running_since}
        return {"phase": "pulling", "running_since": None}

    def placement(self, handle: DeploymentHandle) -> str:
        """"placed" once the scheduler has bound a pod to a node, "queued"
        while it has not.

        `spec.nodeName` is the binding itself: set, and the cluster has
        committed this run's cards to it — the run owns hardware even while the
        image pulls. Unset (or no pod at all yet) means the request is still
        only a request, holding nothing and costing nothing to withdraw.

        A transport that cannot read pods answers "unknown", never "queued":
        callers withdraw queued runs, and withdrawing on a failed read would
        throw away live work.
        """
        try:
            pods = self.api.list("pods", self._run_selector(handle))
        except Exception:
            return "unknown"
        if not pods:
            return "queued"
        for pod in pods:
            if ((pod.get("spec") or {}).get("nodeName") or "").strip():
                return "placed"
        return "queued"

    def environment(self, handle: DeploymentHandle) -> dict[str, Any]:
        """Image + node the workload landed on, for provenance. Best-effort —
        a run must never fail because this could not be read."""
        snapshot: dict[str, Any] = {}
        try:
            resource = "job" if handle.workload else self._resource
            primary = self.api.get(resource, handle.container_name) or {}
            if handle.workload or self._mode == "deployment":
                # Both a Job and a Deployment carry a pod template; only the CR
                # puts the image at the top of its spec.
                containers = (
                    ((primary.get("spec") or {}).get("template") or {}).get("spec") or {}
                ).get("containers") or []
                image = containers[0].get("image") if containers else None
            else:
                image = (primary.get("spec") or {}).get("image")
            if image:
                snapshot["image_tag"] = image
            pods = self.api.list("pods", self._run_selector(handle))
            if pods:
                # The manifest digest the kubelet actually ran, e.g.
                # "registry.example.com/team/sglang@sha256:...": what a config
                # should pin so a moved tag cannot change what it deploys.
                for status_ in (pods[0].get("status") or {}).get("containerStatuses") or []:
                    image_id = str(status_.get("imageID") or "")
                    if status_.get("name") == "engine" and "@sha256:" in image_id:
                        snapshot["image_digest"] = image_id.split("://", 1)[-1]
                node = (pods[0].get("spec") or {}).get("nodeName")
                if node:
                    snapshot["k8s_node"] = node
                    # The card type of the node the pod ACTUALLY landed on — the
                    # ground truth for comparison, more reliable than the
                    # machine's declared type once a machine can span a node pool.
                    card_type = self._node_card_type(node)
                    if card_type:
                        snapshot["card_type"] = card_type
        except Exception as exc:
            logger.warning("k8s environment snapshot for %s failed: %s", handle.container_name, exc)
        return {k: v for k, v in snapshot.items() if v}

    # -- generic workloads (policy containers) --------------------------------

    def launch_workload(self, spec: WorkloadSpec) -> tuple[DeploymentHandle, str]:
        job = render_policy_job(spec, self.settings)
        # apply, not create: same idempotence as the ssh driver's `docker rm -f`
        # before `docker run` — a worker that died between launching and
        # committing relaunches safely onto the same name.
        self.api.apply(job)
        handle = DeploymentHandle(
            driver=self.name,
            container_name=spec.name,
            machine=spec.machine,
            endpoint_url="",  # a workload serves no endpoint the platform probes
            workload=True,
        )
        return handle, _yaml_ish([job])

    def workload_state(self, handle: DeploymentHandle) -> WorkloadState:
        """RUNNING / EXITED / GONE from the Job's own status.

        Mirrors the ssh driver's `docker inspect` exactly: a live container is
        RUNNING, a container that finished either way is EXITED, and an object
        that is not there at all is GONE. `active` is the pod count still
        running; `succeeded`/`failed` are terminal. A Job that exists but has
        not yet made a pod is still coming up, so it reads RUNNING — GONE ends
        the session, and losing one to a scheduling delay would be a lie.
        """
        job = self.api.get("job", handle.container_name)
        if job is None:
            return WorkloadState.GONE
        status = job.get("status") or {}
        if int(status.get("active") or 0) > 0:
            return WorkloadState.RUNNING
        if int(status.get("succeeded") or 0) or int(status.get("failed") or 0):
            return WorkloadState.EXITED
        return WorkloadState.RUNNING

    # -- helpers -------------------------------------------------------------

    def _resolve_endpoint(self, spec: LaunchSpec) -> str:
        if self._mode == "deployment":
            return self._deployment_endpoint(spec)
        cr = self.api.get(self._resource, spec.container_name)
        return _endpoint_from_cr(cr, spec)

    def _deployment_endpoint(self, spec: LaunchSpec) -> str:
        """Use internal DNS or the Service's NodePort on a reachable node.
        Falls back to the spec's host:port until the Service has a port
        (right after apply) or if no node IP can be read."""
        if _deployment_dns(self.settings):
            return f"http://{spec.container_name}.{self.settings.k8s_namespace}.svc:{spec.port}"
        # An existing Service keeps its allocated port when cluster defaults
        # change. Never point a running model at a newly configured port.
        svc = self.api.get("service", spec.container_name)
        ports = ((svc or {}).get("spec") or {}).get("ports") or []
        port = ports[0].get("nodePort") if ports else None
        if not port:
            port = self.settings.k8s_service_nodeport
        host = self.settings.k8s_node_host or self._first_node_ip()
        if host and port:
            return f"http://{host}:{port}"
        return spec.endpoint_url

    def _first_node_ip(self) -> str:
        try:
            nodes = self.api.list("nodes")
        except Exception:
            return ""
        for node in nodes:
            for addr in (node.get("status") or {}).get("addresses") or []:
                if addr.get("type") == "InternalIP":
                    return str(addr.get("address") or "")
        return ""

    # -- capacity ------------------------------------------------------------

    def probe_capacity(self, machine: MachineInfo) -> dict[str, Any]:
        """Read the node(s) this machine's selector matches and report GPU count
        and card type from the cluster — so a k8s machine's capacity is the
        cluster's truth, not a number someone typed.

        The machine's `node_selector` ("k=v,k2=v2") is already a valid k8s label
        selector, so it filters the node list directly. A selector may match one
        node (a hostname pin) or many (a `nvidia.com/gpu.product=...` type pool):
        the count is summed across matched nodes, and the type is the one they
        share — a selector that spans two card types is a mistake worth a loud
        warning, not a silently-averaged number.

        Each node's gpu_free subtracts unfinished pods across namespaces and
        stays unknown without that read. The top-level gpu_free is a budget
        for admission, capped by quota_free. A restricted account can use
        quota alone as an upper bound. Kubernetes decides actual placement.
        """
        selector = machine.node_selector or self.settings.k8s_node_selector
        warnings: list[str] = []
        if not selector.strip():
            return self._quota_capacity("no node selector set")
        try:
            nodes = self.api.list("nodes", label_selector=selector.strip())
        except (K8sForbidden, NotImplementedError):
            return self._quota_capacity("node listing unavailable")
        except Exception as exc:
            # Transport failures cannot establish that this selector still matches.
            issue = "tls" if "certificate_verify_failed" in str(exc).lower() else "unreachable"
            return {"supported": True, "node_count": 0, "gpu_count": 0, "gpu_free": None,
                    "gpu_type": "", "gpu_types": [], "nodes": [], "node_gpu_max": 0,
                    "capacity_issue": issue, "warnings": ["could not read nodes"]}

        resource = self.settings.k8s_gpu_resource
        held: dict[str, int] | None = None
        issue = None
        if nodes:
            try:
                held, _unbound = self._pod_gpu_holds(resource)
            except (K8sForbidden, NotImplementedError):
                warnings.append("cannot read other namespaces' pods, so free cards are unknown")
            except Exception:
                issue = "unreachable"
                warnings.append("pod occupancy unavailable")

        detail: list[dict[str, Any]] = []
        total = 0
        largest = 0
        free_total = 0
        types: set[str] = set()
        for node in nodes:
            count = _node_gpu_count(node, self.settings.k8s_gpu_resource)
            gpu_type = _node_gpu_type(node, self.settings.k8s_gpu_product_label)
            schedulable = _node_takes_pods(node, self.settings)
            used = None if held is None else held.get(_node_name(node), 0)
            cordoned = (node.get("spec") or {}).get("unschedulable")
            if cordoned and not _tolerates_cordon(self.settings):
                # Read as 0 cards, which says nothing about why. A node an
                # admin cordoned to hand it to this platform is used once the
                # cluster tolerates the cordon.
                warnings.append(
                    f"{_node_name(node)} is cordoned, so its {count} cards count as none; "
                    f"if it was cordoned for this platform, add the toleration "
                    f"{CORDON_TAINT}:NoSchedule to the cluster"
                )
            free = None if used is None else (max(count - used, 0) if schedulable else 0)
            if schedulable:
                # Only nodes that take new pods are capacity: a cordoned or
                # not-Ready node's cards cannot be planned against.
                total += count
                largest = max(largest, count)
                free_total += free or 0
            if gpu_type:
                types.add(gpu_type)
            else:
                labels = (node.get("metadata") or {}).get("labels") or {}
                raw = labels.get(self.settings.k8s_gpu_product_label)
                warnings.append(
                    f"{_node_name(node)}: unknown GPU product {raw!r} — add it to "
                    "app.hardware.GPU_TYPES" if raw
                    else f"{_node_name(node)}: no GPU product label"
                )
            detail.append({
                "node": _node_name(node), "gpu_count": count, "gpu_type": gpu_type,
                "schedulable": schedulable, "gpu_used": used, "gpu_free": free,
            })

        if not nodes:
            issue = "no_match"
            warnings.append(f"selector {selector!r} matched no nodes")
        elif not total:
            if _cordon_reason(nodes, self.settings):
                issue = "cordon"
            elif not any(_node_ready(n) for n in nodes):
                issue = "not_ready"
                warnings.append("no matched node is Ready")
            else:
                issue = "no_resource"
                warnings.append(f"no schedulable node reports {resource}")
        gpu_free = None if held is None else free_total
        # Workloads outside the selector share the same namespace quota.
        # Its remaining allowance matters even when its hard limit exceeds total.
        try:
            quota = self._quota_budget(self.card_request_resource()) if total else None
        except K8sError:
            issue = "unreachable"
            quota = gpu_free = None
            warnings.append("GPU quota is unreadable")
        if quota is not None:
            hard, spare = quota
            if hard < total:
                warnings.append(f"capped at the namespace's GPU quota ({hard} of {total} cards)")
                total = hard
                if not total:
                    issue = "quota"
            if gpu_free is None and not issue:
                warnings.append("using quota headroom only, the scheduler checks occupancy")
                gpu_free = total
            if gpu_free is not None:
                gpu_free = min(gpu_free, spare)
        if len(types) > 1:
            warnings.append(
                f"selector spans multiple card types {sorted(types)} — results "
                "across them are not comparable; pin one type or one node"
            )
        return {
            "supported": True,
            "gpu_count": total,
            "gpu_type": next(iter(types)) if len(types) == 1 else "",
            "gpu_types": sorted(types),
            "node_count": len(nodes),
            # The widest pod that could ever be placed here: the biggest node
            # that takes new pods.
            "node_gpu_max": largest,
            "capacity_issue": issue,
            "gpu_free": gpu_free,
            "quota_free": quota[1] if quota is not None else None,
            "nodes": detail,
            "warnings": warnings,
        }

    def _quota_limit(self) -> tuple[int, int] | None:
        """Keep actual usage for registration, even after a quota reduction."""
        try:
            quotas = self._card_quotas(self.card_request_resource())
        except K8sError:
            return None
        return min(quotas, key=lambda limit: limit[0], default=None)

    def _quota_budget(self, resource: str) -> tuple[int, int] | None:
        """Namespace-wide (hard, remaining). None means no applicable quota."""
        quotas = self._card_quotas(resource)
        if not quotas:
            return None
        return min(hard for hard, _ in quotas), max(0, min(hard - used for hard, used in quotas))

    def _card_quotas(self, resource: str) -> list[tuple[int, int]]:
        """Read unscoped (hard, used) pairs shared by all workloads."""
        keys = (f"requests.{resource}", resource)
        try:
            quotas = self.api.list("resourcequotas")
        except Exception as exc:
            raise K8sError("GPU quota is unreadable") from exc
        found = []
        for quota in quotas:
            spec = quota.get("spec") or {}
            if spec.get("scopes") or spec.get("scopeSelector"):
                continue
            status = quota.get("status") or {}
            requested = spec.get("hard") or {}
            limits = status.get("hard") or {}
            spent = status.get("used") or {}
            for key in keys:
                if key not in limits and key not in requested:
                    continue
                # During a quota change use the tighter limit until the
                # controller reconciles status. Missing usage is unknown.
                try:
                    current = int(limits[key])
                    hard = min(current, int(requested.get(key, current)))
                    used = int(spent[key])
                except (KeyError, ValueError, TypeError) as exc:
                    raise K8sError("GPU quota usage is not available yet") from exc
                found.append((hard, used))
                break
        return found

    def _quota_capacity(self, why: str) -> dict[str, Any]:
        """Capacity without node access: the namespace's GPU quota, which a
        namespace-scoped role can read. It bounds how many cards our pods may
        request at once, which is what admission needs; the cluster still
        places them. Node sizes and card type stay unknown, so the node-fit
        check passes and a pod no node can hold waits, then reads as
        unplaceable."""
        empty = {"supported": True, "gpu_count": 0, "gpu_type": "", "node_count": 0,
                 "node_gpu_max": 0, "gpu_free": None, "gpu_types": [], "nodes": []}
        try:
            quota = self._quota_budget(self.card_request_resource())
        except K8sError:
            return {**empty, "capacity_issue": "unreachable",
                    "warnings": [why, "GPU quota is unreadable"]}
        if quota is None:
            return {**empty, "warnings": [why, "the namespace has no GPU quota"]}
        hard, spare = quota
        return {
            **empty,
            "gpu_count": hard,
            "gpu_free": spare,
            "quota_free": spare,
            "quota": True,
            "warnings": [why + f"; capacity is the namespace's GPU quota ({hard})"],
        }

    # -- smoke test ----------------------------------------------------------

    def smoke_test(
        self, machine: MachineInfo, probe_pod: bool = False,
        progress: Callable[[dict], None] | None = None,
    ) -> dict[str, Any]:
        """Walk what a launch on this machine needs from the cluster: a
        transport, a credential the API server accepts, the RBAC to create the
        workload, the node(s) the selector names, an address to reach a
        NodePort on — and, with `probe_pod`, a pod actually placed there.

        The transport and the credential come first, since nothing else can be
        asked without them; the rest only need the credential, so they run side
        by side and the test takes as long as its slowest step."""
        s = self.settings
        steps = SmokeSteps(
            ["cluster", "credential", "permissions", "node", "endpoint"]
            + (["probe pod"] if probe_pod else []),
            progress,
        )
        where = f"cluster {s.cluster_name}, namespace {s.k8s_namespace}"
        transport: dict[str, K8sApi] = {}

        def cluster() -> dict:
            if not s.k8s_api_mode or s.k8s_api_mode == "unavailable":
                return smoke_check(
                    "cluster", "fail",
                    f"{where}: api_mode is 'unavailable' — the platform has no way to "
                    "talk to it; set api_mode and a kubeconfig on the cluster",
                )
            try:
                transport["api"] = self.api
            except Exception as exc:  # noqa: BLE001 — a smoke test reports, never raises
                return smoke_check("cluster", "fail", f"{where}: transport unavailable: {exc}")
            return smoke_check(
                "cluster", "pass", f"{where} ({s.k8s_api_mode}, {s.k8s_workload_kind} workloads)"
            )

        def credential() -> dict:
            try:
                pods = transport["api"].list("pods")
            except Exception as exc:  # noqa: BLE001
                return smoke_check("credential", "fail", _credential_problem(exc))
            return smoke_check(
                "credential", "pass", f"accepted; {len(pods)} pod(s) visible in {s.k8s_namespace}"
            )

        if steps.run("cluster", cluster)["status"] == "fail":
            return steps.result()
        if steps.run("credential", credential)["status"] == "fail":
            return steps.result()
        api = transport["api"]

        def node_then_endpoint() -> None:
            seen: list[dict] = []

            def node() -> dict:
                nodes, check = self._smoke_nodes(api, machine)
                seen.extend(nodes)
                return check

            steps.run("node", node)
            steps.run("endpoint", lambda: self._smoke_endpoint_host(seen))

        lanes = [
            lambda: steps.run("permissions", lambda: self._smoke_permissions(api, probe_pod)),
            node_then_endpoint,
        ]
        if probe_pod:
            lanes.append(
                lambda: steps.run("probe pod", lambda: self._smoke_probe_pod(api, machine))
            )
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            for future in [pool.submit(lane) for lane in lanes]:
                future.result()
        return steps.result()

    def _smoke_permissions(self, api: K8sApi, probe_pod: bool) -> dict:
        s = self.settings
        if s.k8s_workload_kind == "custom":
            needs = [("create", s.k8s_cr_plural, s.k8s_cr_group),
                     ("delete", s.k8s_cr_plural, s.k8s_cr_group)]
        elif s.k8s_workload_kind == "llmservice":
            # The object, and the reads the driver does itself: the chart's
            # Service (its endpoints are readiness) and the pods.
            needs = [("create", "llmservices", "serving.modelsphere.dev"),
                     ("delete", "llmservices", "serving.modelsphere.dev"),
                     ("get", "endpoints", ""), ("list", "pods", "")]
        else:
            needs = [("create", "deployments", "apps"), ("delete", "deployments", "apps"),
                     ("create", "services", ""), ("delete", "services", "")]
        needs.append(("get", "pods/log", ""))
        if probe_pod:
            needs += [("create", "pods", ""), ("get", "pods", ""), ("delete", "pods", "")]
        missing, unknown = [], 0
        # One round trip each, so asked together rather than one after another.
        with ThreadPoolExecutor(max_workers=len(needs)) as pool:
            futures = [pool.submit(api.can_i, verb, resource, group)
                       for verb, resource, group in needs]
        for (verb, resource, group), future in zip(needs, futures, strict=True):
            try:
                allowed = future.result()
            except Exception as exc:  # noqa: BLE001
                return smoke_check("permissions", "warn", f"could not ask the API server: {exc}")
            if allowed is None:
                unknown += 1
            elif not allowed:
                missing.append(f"{verb} {resource}{'.' + group if group else ''}")
        if missing:
            return smoke_check(
                "permissions", "fail",
                f"this credential may not: {', '.join(missing)} (in {s.k8s_namespace})",
            )
        if unknown == len(needs):
            return smoke_check("permissions", "skip", "this transport cannot ask the API server")
        granted = ", ".join(f"{verb} {resource}" for verb, resource, _ in needs)
        return smoke_check("permissions", "pass", f"may {granted}")

    def _smoke_nodes(self, api: K8sApi, machine: MachineInfo) -> tuple[list[dict], dict]:
        selector = (machine.node_selector or self.settings.k8s_node_selector).strip()
        if not selector:
            return [], smoke_check(
                "node", "warn",
                "no node selector: pods may land on any node; pin a hostname or a GPU-type label",
            )
        try:
            nodes = api.list("nodes", label_selector=selector)
        except Exception as exc:  # noqa: BLE001
            return [], smoke_check(
                "node", "skip",
                f"this credential cannot read nodes ({str(exc)[:120]}) — normal on a "
                f"cluster we are a guest on, but {selector!r} cannot be confirmed from "
                "here; run again with the probe pod",
            )
        if not nodes:
            return [], smoke_check("node", "fail", f"selector {selector!r} matches no node")
        parts = []
        for node in nodes:
            spec = node.get("spec") or {}
            count = _node_gpu_count(node, self.settings.k8s_gpu_resource)
            card_type = _node_gpu_type(node, self.settings.k8s_gpu_product_label)
            gpus = f"{count} × {card_type or 'accelerator'} allocatable"
            if not _node_ready(node):
                parts.append(f"{_node_name(node)}: NotReady")
            elif spec.get("unschedulable"):
                reason = _cordon_reason([node], self.settings)
                if reason:
                    parts.append(f"{reason}, {gpus}")
                else:
                    parts.append(f"{_node_name(node)}: cordon tolerated, {gpus}")
            else:
                parts.append(f"{_node_name(node)}: Ready, {gpus}")
        usable = sum(_node_takes_pods(n, self.settings) for n in nodes)
        status = "pass" if usable == len(nodes) else "warn" if usable else "fail"
        check = smoke_check("node", status, "; ".join(parts))
        if not usable and _cordon_reason(nodes, self.settings):
            check["blocker"] = "cordon"
        return nodes, check

    def _smoke_endpoint_host(self, nodes: list[dict]) -> dict:
        """A deployment-mode run is reached at <host>:<nodePort>. The host is
        the cluster's node_host, or a node IP read off the cluster."""
        s = self.settings
        if s.k8s_workload_kind == "custom":
            return smoke_check("endpoint", "skip", "custom workloads publish their own URL")
        if (
            s.k8s_workload_kind == "llmservice" and (s.k8s_endpoint or "dns") != "nodeport"
        ) or (s.k8s_workload_kind == "deployment" and _deployment_dns(s)):
            local = same_cluster(s)
            if local is False:
                return smoke_check(
                    "endpoint", "fail",
                    f"runs are reached by Service name in {s.k8s_namespace}, but {ANOTHER_CLUSTER}",
                )
            return smoke_check(
                "endpoint", "pass" if local else "warn",
                f"runs are reached by Service name in {s.k8s_namespace} (in-cluster DNS); "
                + ("this is the cluster AutoTune runs in" if local else
                   "AutoTune cannot tell whether this is its own cluster: the benchmark "
                   "must run in this cluster"),
            )
        host = s.k8s_node_host or self._first_node_ip()
        if not host:
            return smoke_check(
                "endpoint", "fail",
                "no node_host set and nodes are unreadable: a run cannot build its "
                "endpoint URL — set node_host on the cluster",
            )
        source = "the cluster's node_host" if s.k8s_node_host else "the first node's IP"
        if not _tcp_reachable(host, _KUBELET_PORT):
            return smoke_check(
                "endpoint", "warn",
                f"runs are reached at {host} ({source}), but the platform cannot open "
                f"a connection to {host}:{_KUBELET_PORT} (kubelet) — its NodePorts "
                "may be unreachable too",
            )
        detail = f"runs are reached at {host} ({source}); it answers"
        ips = {ip for node in nodes for ip in _node_addresses(node)}
        if ips and host not in ips:
            detail += (
                f" — not this machine's node ({', '.join(sorted(ips))}); a NodePort "
                f"is served on every node, so this holds only while {host} stays in the cluster"
            )
        return smoke_check("endpoint", "pass", detail)

    def _smoke_probe_pod(self, api: K8sApi, machine: MachineInfo) -> dict:
        """Place a pod that asks for nothing, with the engine's node selector
        and tolerations, and see where the scheduler puts it. Always deleted."""
        s = self.settings
        if api.can_i("delete", "pods") is False:
            return smoke_check("probe pod", "fail", "cannot delete a probe pod, none created")
        name = f"autotune-smoke-{secrets.token_hex(4)}"
        pod_spec: dict[str, Any] = {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "terminationGracePeriodSeconds": 0,
            "containers": [{
                "name": "smoke",
                "image": SMOKE_POD_IMAGE,
                # Requests AND limits: a namespace quota may demand either.
                "resources": {
                    "requests": {"cpu": "10m", "memory": "16Mi"},
                    "limits": {"cpu": "100m", "memory": "64Mi"},
                },
            }],
        }
        selector = _node_selector_pairs(machine.node_selector, s)
        if selector:
            pod_spec["nodeSelector"] = selector
        if s.k8s_workload_kind == "llmservice" and s.k8s_scheduler_name.strip():
            pod_spec["schedulerName"] = s.k8s_scheduler_name.strip()
        # The tolerations an ENGINE pod would carry (it asks for cards), so the
        # answer is about where a run would go, not where this pod may go.
        tolerations = _tolerations(1, s)
        if tolerations:
            pod_spec["tolerations"] = tolerations
        pull_secrets = _image_pull_secrets(s)
        if pull_secrets:
            pod_spec["imagePullSecrets"] = pull_secrets
        manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "labels": {MANAGED_LABEL: "true", SMOKE_LABEL: "true"}},
            "spec": pod_spec,
        }
        try:
            api.apply(manifest)
        except Exception as exc:  # noqa: BLE001
            return smoke_check("probe pod", "fail", f"could not create a pod: {str(exc)[:400]}")
        try:
            deadline = time.monotonic() + _SMOKE_POD_WAIT_SECONDS
            unschedulable = ""
            while True:
                pod = api.get("pod", name) or {}
                node = (pod.get("spec") or {}).get("nodeName")
                if node:
                    host_ip = (pod.get("status") or {}).get("hostIP") or ""
                    at = f" ({host_ip})" if host_ip else ""
                    return {
                        **smoke_check("probe pod", "pass", f"scheduled onto {node}{at}"),
                        "scheduled_node": node,
                    }
                for cond in (pod.get("status") or {}).get("conditions") or []:
                    if cond.get("type") == "PodScheduled" and cond.get("status") == "False":
                        unschedulable = cond.get("message") or cond.get("reason") or ""
                # It asks for nothing, so the scheduler's no is a selector,
                # taint or cordon — waiting out the clock will not change it.
                if unschedulable or time.monotonic() >= deadline:
                    break
                time.sleep(1)
            if unschedulable:
                return smoke_check("probe pod", "fail", f"not schedulable: {unschedulable[:400]}")
            return smoke_check(
                "probe pod", "fail", f"not scheduled within {_SMOKE_POD_WAIT_SECONDS}s"
            )
        finally:
            try:
                api.delete("pod", name)
            except Exception:  # noqa: BLE001 — labelled; findable by SMOKE_LABEL
                logger.warning("could not delete smoke pod %s", name)

    # -- campaign preflight --------------------------------------------------

    def preflight(
        self,
        machine: MachineInfo,
        *,
        image: str,
        model_path: str,
        policy_images: list[str] | tuple[str, ...] = (),
        widest_candidate_cards: int = 0,
        timeout: float = _PREFLIGHT_WAIT_SECONDS,
    ) -> list[Any]:
        """The campaign's checks, answered by the cluster itself: the node the
        machine pins, its cards, and probe Jobs on that node that pull every
        image the campaign runs and mount the model the way a run does. The
        node's own registry credentials and mirrors decide the pull, so the
        answer is the one a run would get. Never raises."""
        from app.control.launch import preflight as pf

        try:
            api = self.api
        except Exception as exc:  # noqa: BLE001 — a preflight reports, never raises
            return [pf.Check("cluster", "Cluster", pf.FAIL, f"transport unavailable: {exc}")]
        checks: list[Any] = []
        if unreachable_by_name(self.settings):
            # Every run would load its model and then fail its health check.
            checks.append(pf.Check(
                "endpoint", "Endpoint", pf.FAIL,
                f"runs on {self.settings.k8s_namespace} are reached by Service name, but "
                f"{ANOTHER_CLUSTER}",
                "Edit the cluster under Resources ▸ Clusters: NodePort, and its public host.",
            ))
        nodes, node = self._smoke_nodes(api, machine)
        checks.append(pf.Check("node", "Node", node["status"], node["detail"]))
        if widest_candidate_cards and nodes:
            resource = self.card_request_resource()
            biggest = max((_node_gpu_count(n, resource) for n in nodes
                           if _node_takes_pods(n, self.settings)), default=0)
            if widest_candidate_cards > biggest:
                checks.append(pf.Check(
                    "gpus", "GPUs", pf.FAIL,
                    f"the widest candidate needs {widest_candidate_cards} cards, "
                    f"{machine.name} has {biggest} on a schedulable node",
                    "Narrow the search space or pick a bigger machine.",
                ))
            else:
                checks.append(pf.Check("gpus", "GPUs", pf.PASS, f"{biggest} allocatable"))
        if node["status"] == "fail":
            return checks
        checks.extend(self._probe_job(api, machine, image, model_path, policy_images, timeout))
        return checks

    def run_in_image(
        self, machine: MachineInfo, image: str, command: str, timeout: int,
        model_path: str = "",
    ) -> tuple[str, str]:
        """A Job on the machine's node (render_image_job): its log, and the
        digest the node resolved the image to."""
        api = self.api
        name = f"autotune-vocab-{secrets.token_hex(4)}"
        api.apply(render_image_job(name, machine, image, command, self.settings, model_path))
        try:
            deadline = time.monotonic() + timeout
            while True:
                pods = api.list("pods", label_selector=f"{PREFLIGHT_LABEL}={name}")
                phase = ((pods[0].get("status") or {}).get("phase") if pods else "") or ""
                if phase in ("Succeeded", "Failed"):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"did not finish in {timeout}s (pod phase {phase or 'none'})"
                    )
                time.sleep(3)
            statuses = (pods[0].get("status") or {}).get("containerStatuses") or []
            digest = str((statuses[0] if statuses else {}).get("imageID") or "")
            digest = digest.removeprefix("docker-pullable://")
            out = api.logs(f"{PREFLIGHT_LABEL}={name}", tail=2000)
            if phase == "Failed":
                raise RuntimeError(f"the job failed: {out.strip()[-1500:]}")
            return out, digest
        finally:
            try:
                api.delete("job", name)
            except Exception:  # noqa: BLE001 — labelled; it reaps itself after 600 s
                logger.warning("could not delete vocabulary job %s", name)

    def card_request_resource(self) -> str:
        """The extended resource a run's pods ask their cards under."""
        return self.settings.k8s_gpu_resource

    def model_presence(
        self,
        machine: MachineInfo,
        *,
        image: str,
        model_path: str,
        timeout: float = _PREFLIGHT_WAIT_SECONDS,
    ) -> list[dict[str, Any]]:
        """Whether the weights are on each node this machine matches, by one
        probe Job per node that mounts the model the way a run does (the
        preflight's model probe, pinned to that node). A weights claim is the
        same on every node, so one probe answers for all of them. Cordoned and
        not-Ready nodes are left out: no run lands there. Never raises."""
        from app.control.launch import preflight as pf

        def unknown(detail: str) -> list[dict[str, Any]]:
            return [{"node": machine.name, "present": None, "detail": detail}]

        if not model_path:
            return unknown("nothing to check: no weights path")
        probe_image = weights_probe_image(self.settings, image)
        selector = (machine.node_selector or self.settings.k8s_node_selector).strip()
        if not selector:
            return unknown("no node selector set, so the machine's nodes are unknown")
        try:
            api = self.api
            matched = api.list("nodes", label_selector=selector)
            listed = [n for n in matched if _node_takes_pods(n, self.settings)]
            names = [_node_name(n) for n in listed]
            # What each node offers of the resource a run's pods ask for: a
            # node can hold the weights and none of the cards.
            resource = self.card_request_resource()
            cards = {_node_name(n): _node_gpu_count(n, resource) for n in listed}
        except K8sForbidden as exc:
            # A namespace-scoped account may lack cluster-wide node visibility.
            # The scheduler can still verify a mount on an exact hostname. Never
            # extrapolate from a random pool member, or infer its GPU capacity.
            pinned_host = _node_selector_pairs(selector, self.settings).get(HOSTNAME_LABEL)
            if not pinned_host:
                return unknown(f"could not read the machine's nodes: {str(exc)[:300]}")
            names, cards = [pinned_host], {}
        except Exception as exc:  # noqa: BLE001 — a probe reports, never raises
            return unknown(f"could not read the machine's nodes: {str(exc)[:300]}")
        if not names:
            return unknown(_cordon_reason(matched, self.settings)
                           or f"no schedulable node matches {selector}")
        shared = bool((self.settings.k8s_model_pvc or "").strip())
        targets = names[:1] if shared else names
        s = self.settings
        token = secrets.token_hex(4)
        images = [("engine", "Container image", "image", probe_image)]
        jobs: dict[str, tuple[str, bool]] = {}
        try:
            for i, node in enumerate(targets):
                name = f"autotune-weights-{token}-{i}"
                pinned = machine.model_copy(
                    update={"node_selector": f"{selector},{HOSTNAME_LABEL}={node}"})
                manifest, reads_log = render_preflight_job(name, pinned, images, model_path, s)
                api.apply(manifest)
                jobs[name] = (node, reads_log)
            verdicts = {name: ProbeVerdict() for name in jobs}
            deadline = time.monotonic() + timeout
            while True:
                for name in jobs:
                    pods = api.list("pods", label_selector=f"{PREFLIGHT_LABEL}={name}")
                    verdicts[name] = read_probe(pods, self._events_for(api, pods), ["engine"])
                if all(verdicts[n].mount_settled(jobs[n][1]) for n in jobs) or (
                    time.monotonic() >= deadline
                ):
                    break
                time.sleep(2)
            found: dict[str, dict[str, Any]] = {}
            for name, (node, reads_log) in jobs.items():
                log = None
                if reads_log:
                    try:
                        log = api.logs(f"{PREFLIGHT_LABEL}={name}", tail=5)
                    except Exception:  # noqa: BLE001
                        log = ""
                check = verdicts[name].model_check(model_path, node, log)
                found[node] = {
                    "node": node,
                    "present": {pf.PASS: True, pf.FAIL: False}.get(check.status),
                    "detail": check.detail,
                    "cards": cards.get(node),
                }
        except Exception as exc:  # noqa: BLE001
            return unknown(f"could not probe the nodes: {str(exc)[:300]}")
        finally:
            for name in jobs:
                try:
                    api.delete("job", name)
                except Exception:  # noqa: BLE001 — labelled; findable by PREFLIGHT_LABEL
                    logger.warning("could not delete weights probe job %s", name)
        if shared:
            only = found[targets[0]]
            return [{**only, "node": node, "cards": cards.get(node)} for node in names]
        return [found[node] for node in names]

    def _probe_job(
        self,
        api: K8sApi,
        machine: MachineInfo,
        image: str,
        model_path: str,
        policy_images: list[str] | tuple[str, ...],
        timeout: float,
    ) -> list[Any]:
        """Two probe Jobs on the machine's node: one pulls every image, the
        other mounts the model. A pod mounts its volumes before it pulls, so
        with one pod a missing path would hide whether the images are right."""
        from app.control.launch import preflight as pf

        s = self.settings
        name = f"autotune-preflight-{secrets.token_hex(4)}"
        images = [("engine", "Container image", "image", image)] if image else []
        images += [
            (f"policy-{i}", "Policy image", f"policy_image:{ref}", ref)
            for i, ref in enumerate(dict.fromkeys(p for p in policy_images if p))
        ]
        jobs: dict[str, tuple[dict, bool]] = {}
        if images:
            jobs[name] = render_preflight_job(name, machine, images, "", s)
        if model_path:
            model_images = [("engine", "Container image", "image", weights_probe_image(s, image))]
            jobs[f"{name}-model"] = render_preflight_job(
                f"{name}-model", machine, model_images, model_path, s)
        if not jobs:
            return []
        try:
            for manifest, _ in jobs.values():
                api.apply(manifest)
        except Exception as exc:  # noqa: BLE001
            for job_name in jobs:
                try:
                    api.delete("job", job_name)
                except Exception:  # noqa: BLE001
                    pass
            return [pf.Check("probe", "Probe pod", pf.SKIP,
                             f"could not create a probe Job: {str(exc)[:300]}")]
        pulls = ProbeVerdict()
        mount = ProbeVerdict() if f"{name}-model" in jobs else None
        reads_log = mount is not None and jobs[f"{name}-model"][1]
        log = ""
        deadline = time.monotonic() + timeout
        try:
            while True:
                if name in jobs:
                    pods = api.list("pods", label_selector=f"{PREFLIGHT_LABEL}={name}")
                    pulls = read_probe(pods, self._events_for(api, pods), [c for c, *_ in images])
                if mount is not None:
                    pods = api.list("pods", label_selector=f"{PREFLIGHT_LABEL}={name}-model")
                    mount = read_probe(pods, self._events_for(api, pods), ["engine"])
                done = (name not in jobs or pulls.settled) and (
                    mount is None or mount.mount_settled(reads_log))
                if done or time.monotonic() >= deadline:
                    break
                time.sleep(2)
            if reads_log and mount is not None and mount.finished.get("engine"):
                try:
                    log = api.logs(f"{PREFLIGHT_LABEL}={name}-model", tail=5)
                except Exception:  # noqa: BLE001
                    log = ""
        except Exception as exc:  # noqa: BLE001
            pulls.error = str(exc)[:300]
        finally:
            for job_name in jobs:
                # A pull still in flight is left to finish: the image lands on
                # the node for the first run, and the Job reaps itself.
                if job_name == name and pulls.pulling:
                    continue
                try:
                    api.delete("job", job_name)
                except Exception:  # noqa: BLE001 — labelled; findable by PREFLIGHT_LABEL
                    logger.warning("could not delete preflight job %s", job_name)
        where = pulls.node or (mount.node if mount else "") or machine.name
        checks = pulls.checks(images, where) if name in jobs else []
        if mount is not None:
            if mount.unschedulable and not pulls.unschedulable:
                checks.insert(0, mount.placement_check())
            checks.append(mount.model_check(
                model_path, mount.node or where, log if reads_log else None))
        return checks

    def _events_for(self, api: K8sApi, pods: list[dict]) -> list[dict]:
        names = {(p.get("metadata") or {}).get("name") for p in pods}
        if not names:
            return []
        try:
            events = api.list("events")
        except Exception:  # noqa: BLE001
            return []
        return [
            e for e in events
            if (e.get("involvedObject") or {}).get("kind") == "Pod"
            and (e.get("involvedObject") or {}).get("name") in names
        ]

    def _node_card_type(self, node_name: str) -> str:
        """The canonical card type of one node by name, for run provenance."""
        if not node_name:
            return ""
        try:
            nodes = self.api.list("nodes", label_selector=f"kubernetes.io/hostname={node_name}")
        except Exception:
            return ""
        for node in nodes:
            if _node_name(node) == node_name or len(nodes) == 1:
                return _node_gpu_type(node, self.settings.k8s_gpu_product_label)
        return ""


_FILE_SUFFIXES = (".gguf", ".safetensors", ".bin", ".pt", ".pth")


def _weights_mount(
    model_path: str, settings: Settings
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """(volumes, mounts, where the weights are in the container), mounted as a
    run mounts them: the shared weights claim at its subpath, else a hostPath
    with a type check, so a missing path fails the mount rather than appearing
    as an empty directory."""
    pvc = (settings.k8s_model_pvc or "").strip()
    if pvc:
        return (
            [{"name": "weights", "persistentVolumeClaim": {"claimName": pvc, "readOnly": True}}],
            [{"name": "weights", "mountPath": "/weights", "readOnly": True}],
            "/weights/" + _model_subpath(model_path, settings),
        )
    kind = "File" if model_path.endswith(_FILE_SUFFIXES) else "Directory"
    return (
        [{"name": "model", "hostPath": {"path": model_path, "type": kind}}],
        [{"name": "model", "mountPath": MODEL_MOUNT, "readOnly": True}],
        MODEL_MOUNT,
    )


DEFAULT_WEIGHTS_PROBE_IMAGE = "docker.io/library/busybox:1.37.0"


def weights_probe_image(settings: Settings | K8sClusterSettings, image: str = "") -> str:
    """Image used for a Kubernetes weights probe when no engine image is named.

    Uses the explicit image if provided, else the cluster/install fallback
    (`k8s_weights_probe_image`), else busybox. `render_preflight_job` still
    applies `k8s_image_mirror` to the resolved reference."""
    return (
        (image or "").strip()
        or (getattr(settings, "k8s_weights_probe_image", "") or "").strip()
        or DEFAULT_WEIGHTS_PROBE_IMAGE
    )


def render_preflight_job(
    name: str,
    machine: MachineInfo,
    images: list[tuple[str, str, str, str]],
    model_path: str,
    settings: Settings,
) -> tuple[dict, bool]:
    """A preflight probe Job: one container per image, each doing nothing, on
    the machine's node; given a model path, the engine's container mounts it
    as a run mounts it.

    A hostPath model is mounted with a type check, so a missing path fails the
    mount rather than appearing as an empty directory; the mount happens before
    any pull, so a pull that starts proves the path. On a weights claim the
    engine container looks for the path itself and says so in its log — the
    second value returned."""
    from app.control.recipe.compose import mirror_ref

    volumes: list[dict[str, Any]] = []
    mounts: list[dict[str, Any]] = []
    command = "exit 0"
    reads_log = False
    if model_path and images and images[0][0] == "engine":
        volumes, mounts, target = _weights_mount(model_path, settings)
        if (settings.k8s_model_pvc or "").strip():
            target = shlex.quote(target)
            command = f"if [ -e {target} ]; then echo model-present; else echo model-missing; fi"
            reads_log = True
    mirror = (getattr(settings, "k8s_image_mirror", "") or "").strip()
    containers = []
    for container_name, _, _, ref in images:
        resolved_ref = mirror_ref(ref, mirror) if container_name == "engine" and mirror else ref
        container: dict[str, Any] = {
            "name": container_name,
            "image": resolved_ref,
            "command": ["sh", "-c", command if container_name == "engine" else "exit 0"],
            # No cards: keep the NVIDIA runtime from handing it every GPU on the
            # node because the image says "all".
            "env": ([{"name": "NVIDIA_VISIBLE_DEVICES", "value": "void"},
                     {"name": "NVIDIA_DISABLE_REQUIRE", "value": "1"}]
                    if settings.k8s_gpu_resource.startswith("nvidia.com/") else []),
            "resources": {
                "requests": {"cpu": "10m", "memory": "16Mi"},
                "limits": {"cpu": "100m", "memory": "64Mi"},
            },
        }
        if container_name == "engine" and mounts:
            container["volumeMounts"] = mounts
        containers.append(container)
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "terminationGracePeriodSeconds": 0,
        "containers": containers,
    }
    if volumes:
        pod_spec["volumes"] = volumes
    selector = _node_selector_pairs(machine.node_selector, settings)
    if selector:
        pod_spec["nodeSelector"] = selector
    # Where an engine would go: it asks for cards, so it tolerates the GPU taint.
    tolerations = _tolerations(1, settings)
    if tolerations:
        pod_spec["tolerations"] = tolerations
    pull_secrets = _image_pull_secrets(settings)
    if pull_secrets:
        pod_spec["imagePullSecrets"] = pull_secrets
    labels = {MANAGED_LABEL: "true", PREFLIGHT_LABEL: name}
    job = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "labels": labels},
        "spec": {
            "backoffLimit": 0,
            # Left running only while a pull is still going; it reaps itself.
            "ttlSecondsAfterFinished": 600,
            "activeDeadlineSeconds": 3600,
            "template": {"metadata": {"labels": labels}, "spec": pod_spec},
        },
    }
    return job, reads_log


def render_image_job(
    name: str, machine: MachineInfo, image: str, command: str, settings: Settings,
    model_path: str = "",
) -> dict:
    """A Job that runs one shell line in `image` on the machine's node, with
    no cards: how the engine vocabulary (and, given a model path, the model's
    own config) is read. Room for importing an engine (torch included),
    nothing more. The weights, when given, are mounted as a run mounts them,
    at $MODEL_DIR."""
    volumes, mounts, model_dir = (
        _weights_mount(model_path, settings) if model_path else ([], [], "")
    )
    container: dict[str, Any] = {
        "name": "engine",
        "image": image,
        "command": ["sh", "-c", command],
        # "none", not "void": no cards, but the driver libraries, which an
        # engine's parser may load (vllm's CUDA platform needs libcuda).
        "env": ([{"name": "NVIDIA_VISIBLE_DEVICES", "value": "none"},
                 {"name": "NVIDIA_DISABLE_REQUIRE", "value": "1"}]
                if settings.k8s_gpu_resource.startswith("nvidia.com/") else []),
        "resources": {
            "requests": {"cpu": "500m", "memory": "2Gi"},
            "limits": {"cpu": "2", "memory": "8Gi"},
        },
    }
    if model_path:
        container["volumeMounts"] = mounts
        container["env"].append({"name": "MODEL_DIR", "value": model_dir})
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "terminationGracePeriodSeconds": 0,
        "containers": [container],
    }
    if volumes:
        pod_spec["volumes"] = volumes
    selector = _node_selector_pairs(machine.node_selector, settings)
    if selector:
        pod_spec["nodeSelector"] = selector
    tolerations = _tolerations(1, settings)
    if tolerations:
        pod_spec["tolerations"] = tolerations
    pull_secrets = _image_pull_secrets(settings)
    if pull_secrets:
        pod_spec["imagePullSecrets"] = pull_secrets
    labels = {MANAGED_LABEL: "true", PREFLIGHT_LABEL: name}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "labels": labels},
        "spec": {
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": 600,
            "activeDeadlineSeconds": 3600,
            "template": {"metadata": {"labels": labels}, "spec": pod_spec},
        },
    }


class ProbeVerdict:
    """What the preflight probe pod has shown so far."""

    def __init__(self) -> None:
        self.node = ""
        self.images: dict[str, tuple[bool, str]] = {}  # container -> (pulled, message)
        self.finished: dict[str, bool] = {}
        self.mounted = False
        self.mount_failed = ""
        self.unschedulable = ""
        self.error = ""
        self.containers: list[str] = []

    @property
    def settled(self) -> bool:
        if self.unschedulable or self.mount_failed:
            return True
        return bool(self.containers) and all(
            c in self.images and (not self.images[c][0] or self.finished.get(c))
            for c in self.containers
        )

    @property
    def pulling(self) -> bool:
        return not self.settled and not self.error and bool(self.containers)

    def mount_settled(self, reads_log: bool) -> bool:
        """The model probe has answered: the mount failed or worked and, on a
        weights claim, the engine container has looked for the path."""
        if self.unschedulable or self.mount_failed:
            return True
        engine = self.images.get("engine")
        if engine and not engine[0]:
            return True
        return self.mounted and (not reads_log or bool(self.finished.get("engine")))

    def placement_check(self) -> Any:
        from app.control.launch import preflight as pf

        return pf.Check(
            "probe", "Placement", pf.FAIL,
            f"no node took a pod with this machine's selector: {self.unschedulable[:300]}",
            "A run is placed the same way, so it would wait here too.",
        )

    def checks(self, images: list[tuple[str, str, str, str]], where: str) -> list[Any]:
        """One check per image the probe pulled."""
        from app.control.launch import preflight as pf

        out: list[Any] = [self.placement_check()] if self.unschedulable else []
        for container_name, label, key, ref in images:
            pulled = self.images.get(container_name)
            if pulled and pulled[0]:
                out.append(pf.Check(key, label, pf.PASS, f"{ref} is on {where}"))
            elif pulled:
                out.append(pf.Check(
                    key, label, pf.FAIL, f"{where} cannot pull {ref}: {pulled[1][:300]}",
                    "Check the name and tag, and that the nodes can reach the registry "
                    "(credentials go in the cluster's image pull secrets).",
                ))
            elif self.pulling:
                out.append(pf.Check(
                    key, label, pf.WARN,
                    f"{ref} is still being pulled on {where}; the pull goes on in the "
                    "background",
                    "Re-run the checks in a few minutes to confirm it landed.",
                ))
            else:
                out.append(pf.Check(key, label, pf.SKIP,
                                    f"{ref}: not checked{': ' + self.error if self.error else ''}"))
        return out

    def model_check(self, model_path: str, where: str, log: str | None) -> Any:
        """The model probe's answer: `log` is the engine container's output on
        a weights claim, None for a host path."""
        from app.control.launch import preflight as pf

        if self.mount_failed:
            return pf.Check(
                "model_path", "Model path", pf.FAIL,
                f"{model_path} is not on {where}: {self.mount_failed[:300]}",
                "Runs mount it from the node; put the weights there, or point the "
                "campaign at where they are.",
            )
        if log is not None and "model-present" in log:
            return pf.Check("model_path", "Model path", pf.PASS,
                            f"{model_path} is on the weights volume")
        if log is not None and "model-missing" in log:
            return pf.Check(
                "model_path", "Model path", pf.FAIL,
                f"{model_path} is not on the weights volume",
                "Runs mount it from the cluster's weights claim; check the path "
                "against the claim's root.",
            )
        if log is None and self.mounted:
            return pf.Check("model_path", "Model path", pf.PASS,
                            f"{model_path} exists on {where}")
        engine = self.images.get("engine")
        if engine and not engine[0]:
            return pf.Check("model_path", "Model path", pf.SKIP,
                            "not checked: the weights claim is read from inside the "
                            "engine image, which the node could not pull")
        return pf.Check("model_path", "Model path", pf.SKIP,
                        "not checked: the probe did not get that far")


def read_probe(pods: list[dict], events: list[dict], containers: list[str]) -> ProbeVerdict:
    """Read the preflight probe's pod and its events into a verdict."""
    verdict = ProbeVerdict()
    verdict.containers = list(containers)
    for pod in pods[:1]:
        verdict.node = (pod.get("spec") or {}).get("nodeName") or ""
        status = pod.get("status") or {}
        for cond in status.get("conditions") or []:
            if (cond.get("type") == "PodScheduled" and cond.get("status") == "False"
                    and cond.get("reason") == "Unschedulable"):
                verdict.unschedulable = cond.get("message") or "Unschedulable"
        for container in status.get("containerStatuses") or []:
            name = container.get("name")
            state = container.get("state") or {}
            waiting = state.get("waiting") or {}
            reason = waiting.get("reason") or ""
            if reason in _IMAGE_PULL_FAILURES:
                verdict.images[name] = (False, waiting.get("message") or reason)
            elif state.get("running") or state.get("terminated") or (
                reason and reason not in ("ContainerCreating", "PodInitializing")
            ):
                # Running, finished, or failing past the pull (no shell in the
                # image): either way the node has the image.
                verdict.images[name] = (True, "")
                verdict.finished[name] = bool(state.get("terminated")) or bool(
                    reason and not state.get("running"))
                verdict.mounted = True
    # The kubelet starts a pod's containers one after another, pulling each
    # image in turn, and the pod's status is not refreshed until it is through
    # them all: while the second image pulls, the first container reads
    # "ContainerCreating" though it has long since run. Its events say so.
    for event in sorted(events, key=lambda e: e.get("lastTimestamp") or e.get("eventTime") or ""):
        reason = event.get("reason")
        message = event.get("message") or reason or ""
        path = (event.get("involvedObject") or {}).get("fieldPath") or ""
        name = path[path.find("{") + 1:path.rfind("}")] if "{" in path else ""
        if reason == "FailedMount":
            verdict.mount_failed = message
        elif reason in ("Pulling", "Pulled", "Created", "Started"):
            # Volumes are mounted before any image is pulled.
            verdict.mounted = True
        if not name or name in verdict.images:
            continue
        if reason in ("Pulled", "Created", "Started"):
            verdict.images[name] = (True, "")
            # Its command is `exit 0`: started is as good as finished.
            verdict.finished[name] = reason == "Started"
        elif reason == "Failed" and "pull" in message.lower():
            verdict.images[name] = (False, message)
    if verdict.mounted:
        verdict.mount_failed = ""
    return verdict


def _yaml_ish(manifests: list[dict]) -> str:
    """A readable rendering of the applied manifests for the launch-command
    record. Not a YAML serializer — JSON is valid YAML — just indented so the
    stored command reads like what an operator would apply by hand."""
    return json.dumps(manifests, indent=2, sort_keys=True)


def _quantity_int(value: Any) -> int:
    """A quota quantity as a card count ("8", 8; GPUs are whole numbers)."""
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return 0
