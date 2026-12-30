"""Agent hosting: the platform runs a hosted agent kind's pod for a workspace.

One StatefulSet per workspace on the cluster named in `agent_hosting`.
The platform creates a Secret with a fresh workspace token and the configured
LLM endpoint credentials. A pause removes the StatefulSet, a stop also removes
the Secret, and a restart replaces only the pod. Agents that declare mounts
get a persistent volume shared across restarts and resumes. Ordinary workspaces
retain the volume on stop. Managed evaluations delete it with the StatefulSet.

A hosted kind declares its pod (`AgentKindRow.pod`): containers, each with
an image, a command, env and mounts of the volume. An env value may name
what the platform fills in: `{api}`, `{workspace}`, `{token}`,
`{llm.base_url}`, `{llm.model}`, `{llm.api_key}`, `{params.<name>}`. The
token and the key are never written into the StatefulSet: they come from the
Secret.

The worker calls `reconcile` each tick. What it saw of the pod is kept on the
workspace (`hosting`), so reading a workspace never asks the cluster.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import ipaddress
import json
import logging
import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import now
from app.core import platform_settings as ps
from app.core.auth import managed_evaluation
from app.db.models import AgentKindRow, Cluster, LlmEndpoint, PlatformSetting, Workspace
from app.db.models import WorkspaceStatus as St
from app.workspaces import metering

logger = logging.getLogger(__name__)

SETTING = "agent_hosting"
UP = (St.RUNNING.value, St.STOPPING.value)
SECRET_FIELDS = {"{token}": "token", "{llm.api_key}": "llm_api_key"}
_PLACEHOLDER = re.compile(r"\{(api|workspace|llm\.base_url|llm\.model|params\.[A-Za-z0-9_]+)\}")


class HostingRefused(ValueError):
    """Hosting is not set up, or a kind's pod cannot be made."""


# -- the setting ------------------------------------------------------------------------


def settings(session: Session) -> dict[str, Any]:
    row = session.get(PlatformSetting, SETTING)
    try:
        conf = json.loads(row.value) if row is not None and row.value else {}
        return conf if isinstance(conf, dict) else {}
    except ValueError:
        return {}


def cluster_id(value: object) -> int | None:
    """Hosting accepts a cluster id as either a number or a decimal string."""
    value = str(value or "")
    return int(value) if value.isdecimal() else None


def check_settings(
    session: Session, raw: dict[str, Any], *, lock_cluster: bool = False,
) -> dict[str, Any]:
    """The setting as stored, or HostingRefused with what is wrong."""
    if not isinstance(raw, dict):
        raise HostingRefused("hosting settings are an object")
    cluster = cluster_id(raw.get("cluster"))
    # This reference is stored in JSON. Serialize binding with cluster deletion.
    if cluster is None or session.get(Cluster, cluster, with_for_update=lock_cluster) is None:
        raise HostingRefused("name the cluster agents' pods run on (a cluster id)")
    endpoint = raw.get("llm_endpoint")
    if endpoint is not None and (not str(endpoint).isdigit()
                                 or session.get(LlmEndpoint, int(str(endpoint))) is None):
        raise HostingRefused(f"no LLM endpoint {endpoint}")
    api = str(raw.get("api_url") or "").rstrip("/")
    if not re.match(r"^https?://", api):
        raise HostingRefused("api_url is how the pods reach this platform's /api/v1, "
                             "an http(s) URL")
    tolerations = raw.get("tolerations") or []
    selector = raw.get("node_selector") or {}
    if not isinstance(tolerations, list) or not isinstance(selector, dict):
        raise HostingRefused("node_selector is an object and tolerations a list")
    conf = {
        "cluster": cluster, "namespace": str(raw.get("namespace") or ""),
        "llm_endpoint": int(str(endpoint)) if endpoint is not None else None,
        "api_url": api, "node_selector": {str(k): str(v) for k, v in selector.items()},
        "tolerations": tolerations, "storage_class": str(raw.get("storage_class") or ""),
        "volume_gi": int(raw.get("volume_gi") or 10),
    }
    if raw.get("arena") is not None:
        conf["arena"] = _arena_settings(session, conf, raw["arena"])
    return conf


def _arena_settings(session: Session, conf: dict, raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise HostingRefused("arena hosting must be an object")
    cluster = session.get(Cluster, conf["cluster"])
    namespace = str(raw.get("namespace") or "")
    if (not cluster or cluster.driver != "k8s"
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,61}[a-z0-9]|[a-z]", namespace)
            or namespace in (cluster.namespace, conf.get("namespace"), "default")
            or namespace.startswith("kube-")):
        raise HostingRefused("use a dedicated Arena namespace on a Kubernetes cluster")
    api = str(raw.get("api_url") or "").rstrip("/")
    try:
        ip = ipaddress.IPv4Address(str(raw.get("gateway_ip")))
        host = urlsplit(api).hostname
        product_host = urlsplit(conf["api_url"]).hostname
    except ValueError as exc:
        raise HostingRefused("invalid Arena gateway") from exc
    if (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified
            or ip.is_reserved or not host or host == product_host
            or not re.fullmatch(r"[a-z][a-z0-9.-]*[.][a-z][a-z0-9-]*", host)
            or api != f"https://{host}/api/v1"):
        raise HostingRefused("use a dedicated Arena HTTPS gateway and a fixed IPv4 address")
    isolated = {"namespace": namespace, "api_url": api, "gateway_ip": str(ip),
                "cni_verified": raw.get("cni_verified") is True}
    if "gateway_namespace" in raw:
        gateway = raw["gateway_namespace"]
        if (not isinstance(gateway, str) or gateway == namespace
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", gateway)):
            raise HostingRefused("gateway_namespace must name a separate Kubernetes namespace")
        isolated["gateway_namespace"] = gateway
    return isolated


def arena_policies(ip: str, gateway_namespace: str | None = None) -> dict:
    """Expected full set of policy specs. Kubernetes combines all allowances."""
    # Some CNIs treat ipBlock as external IPs only. Keep both selectors in ONE
    # peer (AND), never two peers (OR), and never add the IP as a fallback.
    peer = {"ipBlock": {"cidr": f"{ip}/32"}} if gateway_namespace is None else {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": gateway_namespace}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "autotune-arena-gateway"}},
    }
    return {
        "arena-deny": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
        "arena-gateway": {
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "autotune-agent"}},
            "policyTypes": ["Egress"],
            "egress": [{"to": [peer], "ports": [{"protocol": "TCP", "port": 443}]}],
        },
    }


def _arena_host(session: Session, conf: dict):
    if not conf.get("cluster") or not conf.get("arena"):
        raise HostingRefused("configure isolated Arena hosting")
    isolated = _arena_settings(session, conf, conf["arena"])
    if not isolated["cni_verified"]:
        raise HostingRefused("verify Arena CNI enforcement before dispatch")
    merged = {**conf, **isolated}
    kube = kube_for(session, merged)
    expected = arena_policies(isolated["gateway_ip"], isolated.get("gateway_namespace"))
    policies = kube.list("networkpolicies")
    names = {item["metadata"]["name"] for item in policies}
    if len(policies) != len(expected) or names != expected.keys() or any(
        item["metadata"].get("deletionTimestamp")
        or item["spec"] != expected[item["metadata"]["name"]] for item in policies
    ):
        raise HostingRefused("Arena network policies missing, changed or additive")
    return kube, merged


def arena_hosting_ready(session: Session) -> bool:
    conf = settings(session)
    if not conf.get("arena"):
        return False
    try:
        _arena_host(session, conf)
    except Exception as exc:
        logger.warning("Arena dispatch suspended (%s)", type(exc).__name__)
        return False
    return True


def put_settings(session: Session, value: dict[str, Any], user_id: int | None) -> dict:
    existing = settings(session)
    checked = check_settings(
        session, {"arena": existing.get("arena"), **value}, lock_cluster=True,
    )
    if existing.get("arena") and "arena" not in value and (
        existing.get("cluster") != checked["cluster"]
    ):
        raise HostingRefused("reconfigure Arena isolation for the new hosting cluster")
    # Preserve admin-configured registration envelope keys when updated via /agents/hosting.
    preserved = {
        k: existing[k]
        for k in ps.AGENT_REGISTRATION_DEFAULTS
        if k in existing and k not in checked
    }
    merged = {**preserved, **checked}
    row = session.get(PlatformSetting, SETTING)
    if row is None:
        row = PlatformSetting(key=SETTING, value="", secret="")
        session.add(row)
    row.value = json.dumps(merged)
    row.updated_by_id = user_id
    return merged


# -- a kind's pod -------------------------------------------------------------------------


_MEM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(Ki|Mi|Gi|Ti|K|M|G|T)?$")
_CPU_RE = re.compile(r"^(\d+(?:\.\d+)?)(m)?$")
_DIGEST_RE = re.compile(r"@(sha256:[0-9a-f]{64})$")


def _parse_memory_gi(text: str) -> float:
    m = _MEM_RE.match(text.strip())
    if not m:
        raise HostingRefused(f"invalid memory quantity {text!r} (expected e.g. '2Gi', '512Mi')")
    val = float(m.group(1))
    unit = m.group(2) or ""
    factors = {
        "": 1.0 / (1024**3),
        "Ki": 1.0 / (1024**2),
        "Mi": 1.0 / 1024.0,
        "Gi": 1.0,
        "Ti": 1024.0,
        "K": 1e3 / (1024**3),
        "M": 1e6 / (1024**3),
        "G": 1e9 / (1024**3),
        "T": 1e12 / (1024**3),
    }
    return val * factors[unit]


def _parse_cpu_cores(text: str) -> float:
    m = _CPU_RE.match(text.strip())
    if not m:
        raise HostingRefused(f"invalid cpu quantity {text!r} (expected e.g. '500m', '2')")
    val = float(m.group(1))
    return val / 1000.0 if m.group(2) == "m" else val


def _check_image_policy(image: str, limits: dict[str, Any]) -> str:
    """Validate registry allowlist & optional digest pin; return sha256 digest if present."""
    allowlist = [
        str(p).strip() for p in (limits.get("allowed_image_registries") or []) if str(p).strip()
    ]
    if allowlist:
        matched = any(
            image.startswith(prefix.rstrip("/") + "/") or fnmatch.fnmatchcase(image, prefix)
            for prefix in allowlist
        )
        if not matched:
            raise HostingRefused(
                f"image {image!r} is not in allowed_image_registries ({', '.join(allowlist)})"
            )
    m = _DIGEST_RE.search(image)
    if limits.get("require_digest_pin") and not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image):
        raise HostingRefused(
            f"image {image!r} must be pinned by @sha256:<64-hex> digest (require_digest_pin is on)"
        )
    return m.group(1) if m else ""


def check_pod(raw: Any, *, limits: dict[str, Any] | None = None) -> dict[str, Any]:
    """A hosted kind's pod as registered: its containers and their volume, checked
    against admin-configured global registration constraints when `limits` is given."""
    if not isinstance(raw, dict) or not isinstance(raw.get("containers"), list) \
            or not raw["containers"]:
        raise HostingRefused("a hosted kind declares its pod: {containers: [{name, image, "
                             "command, env, mounts}]}")
    lim = dict(limits or {})
    max_containers = lim.get("max_containers_per_agent")
    if max_containers is not None and len(raw["containers"]) > int(max_containers):
        raise HostingRefused(
            f"at most {int(max_containers)} container(s) per agent (got {len(raw['containers'])})"
        )
    out = []
    seen_names: set[str] = set()
    total_mem_gi = 0.0
    total_cpu = 0.0
    for i, c in enumerate(raw["containers"]):
        if not isinstance(c, dict) or not c.get("name") or not c.get("image"):
            raise HostingRefused(f"container {i} needs a name and an image")
        cname = str(c["name"]).strip()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", cname) or cname == "volume":
            raise HostingRefused(f"invalid or reserved container name {cname!r}")
        if cname in seen_names:
            raise HostingRefused(f"duplicate container name {cname!r}")
        seen_names.add(cname)
        image = str(c["image"]).strip()
        if lim:
            _check_image_policy(image, lim)
        env = c.get("env") or {}
        mounts = c.get("mounts") or {}
        if not isinstance(env, dict) or not isinstance(mounts, dict):
            raise HostingRefused(f"container {cname}: env and mounts are objects")
        if not isinstance(c.get("command") or [], list):
            raise HostingRefused("command must be an array")
        for path, sub in mounts.items():
            if not str(path).startswith("/") or ".." in PurePosixPath(str(path)).parts:
                raise HostingRefused(f"invalid mount path {path!r}")
            sub_str = str(sub).strip()
            p = PurePosixPath(sub_str)
            if not p.parts or p.is_absolute() or ".." in p.parts:
                raise HostingRefused(
                    f"container {cname}: mount subPath {sub_str!r} must be a safe relative path"
                )
        mem = str(c.get("memory") or "2Gi").strip()
        cpu = str(c.get("cpu") or "1").strip()
        if lim:
            mem_gi = _parse_memory_gi(mem)
            max_c_mem = lim.get("max_container_memory_gi")
            if max_c_mem is not None and mem_gi > float(max_c_mem):
                raise HostingRefused(
                    f"container {cname}: memory {mem} exceeds limit {max_c_mem}Gi"
                )
            total_mem_gi += mem_gi
            cpu_cores = _parse_cpu_cores(cpu) if cpu else 1.0
            if cpu_cores < 0.1 or mem_gi < 0.25:
                raise HostingRefused("containers require at least 100m CPU and 256Mi memory")
            max_c_cpu = lim.get("max_container_cpu_cores")
            if max_c_cpu is not None and cpu_cores > float(max_c_cpu):
                raise HostingRefused(
                    f"container {cname}: cpu {cpu} exceeds limit {max_c_cpu} cores"
                )
            total_cpu += cpu_cores
        entry: dict[str, Any] = {
            "name": cname,
            "image": image,
            "command": [str(x) for x in c.get("command") or []],
            "env": {str(k): str(v) for k, v in env.items()},
            "mounts": {str(k): str(v) for k, v in mounts.items()},
            "workdir": str(c.get("workdir") or ""),
            "memory": mem,
        }
        if cpu:
            entry["cpu"] = cpu
        out.append(entry)
    if lim:
        max_pod_mem = lim.get("max_pod_memory_gi")
        if max_pod_mem is not None and total_mem_gi > float(max_pod_mem):
            raise HostingRefused(
                f"pod total memory {total_mem_gi:.2f}Gi exceeds limit {max_pod_mem}Gi"
            )
        max_pod_cpu = lim.get("max_pod_cpu_cores")
        if max_pod_cpu is not None and total_cpu > float(max_pod_cpu):
            raise HostingRefused(
                f"pod total cpu {total_cpu:.2f} cores exceeds limit {max_pod_cpu} cores"
            )
    return {"containers": out}


def extract_digests(pod: dict[str, Any]) -> dict[str, str]:
    digests: dict[str, str] = {}
    for c in (pod or {}).get("containers") or []:
        m = _DIGEST_RE.search(str(c.get("image") or ""))
        if m:
            digests[str(c["name"])] = m.group(1)
    return digests


def agent_image_snapshot(row: AgentKindRow) -> dict[str, Any]:
    """Record declared container references. A tag alone gives no runtime digest."""
    snapshot: dict[str, Any] = {
        "image": {"tag": row.image, "digest": ""} if row.image else None,
    }
    pod = row.pod or {}
    if row.hosting == "hosted" and pod.get("containers"):
        snapshot["images"] = {c["name"]: c["image"] for c in pod["containers"]}
        snapshot["digest_map"] = extract_digests(pod)
    return snapshot


def name_of(ws: Workspace) -> str:
    return f"agent-ws{ws.id}"


def _llm(session: Session, conf: dict[str, Any], ws: Workspace) -> LlmEndpoint | None:
    row = metering.endpoint_for(session, ws, conf)
    if row is None and (metering.snapshot(ws) or {}).get("endpoint") is not None:
        raise HostingRefused("managed LLM endpoint or model changed after dispatch")
    return row


def manifests(session: Session, ws: Workspace, kind: AgentKindRow, conf: dict[str, Any],
              token: str) -> tuple[dict, dict]:
    """The pod's Secret and its StatefulSet."""
    name = name_of(ws)
    llm = _llm(session, conf, ws)
    managed = managed_evaluation(ws)
    metered = managed or bool((ws.agent.get("llm") or {}).get("metered"))
    llm_base = (
        f"{conf['api_url'].rstrip('/')}/llm-proxy"
        if metered
        else (llm.base_url.rstrip("/") if llm else "")
    )
    llm_secret_key = token if metered else (llm.api_key_value() if llm else "")
    values = {
        "api": conf["api_url"], "workspace": str(ws.id),
        "llm.base_url": llm_base,
        "llm.model": llm.model if llm else "",
        **{f"params.{k}": str(v) for k, v in (ws.agent.get("params") or {}).items()},
    }
    secret = {"apiVersion": "v1", "kind": "Secret",
              "metadata": {"name": name, "labels": _labels(ws)}, "type": "Opaque",
              "stringData": {"token": token, "llm_api_key": llm_secret_key}}
    containers = []
    mounts_needed: set[str] = set()
    for c in (kind.pod or {}).get("containers") or []:
        env = []
        for key, value in c["env"].items():
            if value in SECRET_FIELDS:
                env.append({"name": key, "valueFrom": {"secretKeyRef": {
                    "name": name, "key": SECRET_FIELDS[value]}}})
            else:
                bound = _PLACEHOLDER.sub(lambda m: values.get(m.group(1), ""), value)
                env.append({"name": key, "value": bound.replace("$", "$$") if managed else bound})
        mounts = [{"name": "data", "mountPath": path, "subPath": sub}
                  for path, sub in c["mounts"].items()]
        mounts_needed.update(c["mounts"].values())
        limits_spec: dict[str, str] = {"memory": c["memory"]}
        if c.get("cpu"):
            limits_spec["cpu"] = str(c["cpu"])
        containers.append({
            "name": c["name"], "image": c["image"],
            **({"command": c["command"]} if c["command"] else {}),
            **({"workingDir": c["workdir"]} if c["workdir"] else {}),
            "env": env, "volumeMounts": mounts,
            "securityContext": {"allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]}},
            "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                          "limits": limits_spec},
        })
    labels = _labels(ws)
    statefulset = {
        "apiVersion": "apps/v1", "kind": "StatefulSet",
        "metadata": {"name": name, "labels": labels},
        "spec": {"replicas": 1, "serviceName": name, "selector": {"matchLabels": labels},
                 "template": {"metadata": {"labels": labels}, "spec": {
                     "automountServiceAccountToken": False, "enableServiceLinks": False,
                     "nodeSelector": conf.get("node_selector") or {},
                     "tolerations": conf.get("tolerations") or [],
                     "securityContext": {"runAsNonRoot": True, "runAsUser": 1000,
                                         "runAsGroup": 1000, "fsGroup": 1000,
                                         "seccompProfile": {"type": "RuntimeDefault"}},
                     "containers": containers}}},
    }
    pod = statefulset["spec"]["template"]["spec"]
    if mounts_needed:
        # Stateless agents can use minimal images without mkdir or a storage class.
        dirs = [f"/data/{d}" for d in sorted(mounts_needed)]
        pod["initContainers"] = [{
            "name": "volume", "image": containers[0]["image"],
            "command": ["mkdir", "-p", *dirs],
            "securityContext": containers[0]["securityContext"],
            "resources": containers[0]["resources"],
            "volumeMounts": [{"name": "data", "mountPath": "/data"}],
        }]
        statefulset["spec"]["volumeClaimTemplates"] = [{
            "metadata": {"name": "data", "labels": labels},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                **({"storageClassName": conf["storage_class"]}
                   if conf.get("storage_class") else {}),
                "resources": {"requests": {"storage": f"{conf.get('volume_gi', 10)}Gi"}},
            },
        }]
        if managed:
            statefulset["spec"]["persistentVolumeClaimRetentionPolicy"] = {"whenDeleted": "Delete"}
    if managed:
        pod.update(dnsPolicy="None", dnsConfig={"nameservers": ["127.0.0.1"]},
                   hostAliases=[{"ip": conf["gateway_ip"],
                                 "hostnames": [urlsplit(conf["api_url"]).hostname]}])
    return secret, statefulset


def _labels(ws: Workspace) -> dict[str, str]:
    return {"app.kubernetes.io/name": "autotune-agent", "autotune/workspace": str(ws.id)}


# -- the cluster -------------------------------------------------------------------------------


def kube_for(session: Session, conf: dict[str, Any]):
    """The K8sApi on the agents' cluster, in their namespace."""
    from app.control.launch.clusters import K8sClusterSettings
    from app.control.launch.k8s_api import get_k8s_api
    from app.core.config import get_settings

    row = session.get(Cluster, conf["cluster"])
    if row is None:
        raise HostingRefused(f"no cluster {conf['cluster']}")
    cluster = K8sClusterSettings.from_row(row, get_settings())
    if conf.get("namespace"):
        cluster = dataclasses.replace(cluster, k8s_namespace=conf["namespace"])
    return get_k8s_api(cluster)


def _state(ws: Workspace) -> dict[str, Any]:
    return dict(ws.hosting or {})


def _set(ws: Workspace, **values: Any) -> None:
    ws.hosting = {**_state(ws), **values}


def _kind(session: Session, ws: Workspace) -> AgentKindRow | None:
    agent = ws.agent or {}
    if agent.get("hosting") != "hosted":
        return None
    return session.scalars(select(AgentKindRow).where(
        AgentKindRow.kind == agent.get("kind"), AgentKindRow.version == agent.get("version"),
    ).order_by(AgentKindRow.id.desc())).first()


def wanted(ws: Workspace) -> bool:
    """While it runs, while its agent writes its plan (Brief), and from a
    Brief on through the wait for cards: the pod that wrote the plan runs it."""
    from app.workspaces import brief

    if ws.status in UP or brief.in_brief(ws):
        return True
    return ws.status == St.WAITING.value and (ws.brief or {}).get("status") == brief.CONFIRMED


class _UncertainApply(Exception):
    """A failed apply may have created either or both objects."""

    def __init__(self, location: dict):
        self.location = location


def _location(session: Session, conf: dict) -> dict:
    cluster = conf["cluster"]
    namespace = conf.get("namespace")
    if not namespace:
        row = session.get(Cluster, cluster)
        if row is None:
            raise HostingRefused(f"no cluster {cluster}")
        namespace = row.namespace
    return {"cluster": cluster, "namespace": namespace}


def _owned(ws: Workspace, item: dict | None) -> bool:
    labels = ((item or {}).get("metadata") or {}).get("labels") or {}
    return all(labels.get(k) == v for k, v in _labels(ws).items())


def _discard_interrupted(kube, ws: Workspace) -> bool:
    # The write may never have reached Kubernetes. Do not infer ownership from a name.
    name = name_of(ws)
    removed = True
    for resource in ("statefulset", "secret"):
        item = kube.get(resource, name)
        if item is None:
            continue
        if not _owned(ws, item):
            raise HostingRefused(f"cannot clean up {resource}/{name}: agent labels do not match")
        if not item["metadata"].get("deletionTimestamp"):
            kube.delete(resource, name)
        if kube.get(resource, name) is not None:
            removed = False
    # StatefulSet deletion uses background propagation.
    return removed and kube.get("pod", f"{name}-0") is None


def reconcile(session: Session) -> None:
    """Every hosted agent's pod as its workspace wants it."""
    # A pod is wanted while the workspace runs, and removed once after.
    statuses = (*UP, St.READY.value, St.WAITING.value)
    live = [w for w in session.scalars(select(Workspace).where(or_(
        Workspace.status.in_(statuses), Workspace.pod_applied.is_(True),
    )).order_by(Workspace.id)).all() if (w.agent or {}).get("hosting") == "hosted"
        and (w.status in UP or w.pod_applied or wanted(w))]
    if not live:
        return
    conf = settings(session)
    if conf and any(wanted(w) and w.status != St.STOPPING.value and not _state(w).get("applied")
                    for w in live):
        # The destination lives in JSON. Hold the equivalent of a foreign key
        # lock through commit, even if a partial apply rolls back its savepoint.
        # A concurrent cluster deletion must see the pending cleanup record.
        target = cluster_id(conf.get("cluster"))
        if target is None or session.scalar(
            select(Cluster.id).where(Cluster.id == target)
            .with_for_update(read=True, key_share=True)
        ) is None:
            conf = {}
    for ws in live:
        try:
            with session.begin_nested():
                if managed_evaluation(ws):
                    _managed_tick(session, conf, ws)
                    continue
                state = _state(ws)
                pinned = state.get("location")
                if pinned and not state.get("applied"):
                    # The failed attempt's token was rolled back. Remove any pod
                    # using it before a later tick can retry with a fresh token.
                    if _discard_interrupted(kube_for(session, pinned), ws):
                        _set(ws, location=None, error="")
                        ws.pod_applied = False
                    continue
                retained = state.get("retained_secret")
                if retained:
                    stopped = ws.status == St.STOPPED.value
                    if not stopped and (not wanted(ws) or ws.status == St.STOPPING.value):
                        continue
                    # A resume in the same namespace replaces this Secret in place.
                    if stopped or (conf and _location(session, conf) != retained):
                        kube_for(session, retained).delete("secret", name_of(ws))
                        _set(ws, retained_secret=None, error="")
                        ws.pod_applied = False
                    if stopped:
                        continue
                dest = pinned or conf
                if dest:
                    _one(session, kube_for(session, dest), dest, ws)
                else:
                    _set(ws, error="agent hosting is not set up (PUT /api/v1/agents/hosting)")
        except _UncertainApply as exc:
            # The savepoint rolled back the new token, not any Kubernetes writes.
            ws.pod_applied = True
            _set(ws, location=exc.location, retained_secret=None, applied=False, pod=None,
                 error="agent deployment interrupted; cleanup pending")
            logger.warning("incomplete agent deployment for workspace %d", ws.id)
        except Exception as exc:
            logger.exception("hosting workspace %d failed", ws.id)
            _set(ws, error=str(exc)[:500])


def _managed_tick(session: Session, conf: dict, ws: Workspace) -> None:
    from app.workspaces import core

    pinned = _state(ws).get("location")
    if ws.status == St.RUNNING.value:
        try:
            kube, isolated = _arena_host(session, conf)
            location = {key: isolated[key] for key in (
                "namespace", "cluster", "gateway_ip", "api_url"
            )}
            if "gateway_namespace" in isolated:
                location["gateway_namespace"] = isolated["gateway_namespace"]
            if (pinned or ws.pod_applied) and pinned != location:
                raise HostingRefused("Arena host changed during a run")
        except Exception:
            core.request_stop(session, ws, by="platform", reason="isolation")
            _set(ws, error="Arena isolation unavailable")
        else:
            _set(ws, location=location)
            try:
                _one(session, kube, isolated, ws)
            except Exception:
                # A partial apply can leave a Secret or StatefulSet behind.
                ws.pod_applied = True
                core.request_stop(session, ws, by="platform", reason="hosting")
                _set(ws, error="Arena hosting failed")
                logger.exception("managed host failed for workspace %d", ws.id)
            return
    if not ws.pod_applied:
        return
    if not pinned:
        _set(ws, error="untracked legacy pod; clean up on the original host")
        return
    # Continue cleanup against the original destination even after a settings change.
    try:
        kube = kube_for(session, pinned)
        kube.delete("statefulset", name_of(ws))
        kube.delete("secret", name_of(ws))
    except Exception:
        logger.exception("retry managed cleanup for workspace %d", ws.id)
        return
    _set(ws, applied=False, pod=None, removed_at=now().isoformat())
    ws.pod_applied = False
    core._event(session, ws, "agent_removed", status=ws.status)


def _one(session: Session, kube, conf: dict[str, Any], ws: Workspace) -> None:
    from app.workspaces import core

    name = name_of(ws)
    state = _state(ws)
    managed = managed_evaluation(ws)
    if wanted(ws):
        if not state.get("applied"):
            if ws.status == St.STOPPING.value:
                return  # Only an existing agent needs the shutdown grace period.
            kind = _kind(session, ws)
            if kind is None or not (kind.pod or {}).get("containers"):
                _set(ws, error="the agent kind declares no pod")
                return
            if managed:
                from app.workspaces.agent_manifest import export_agent

                export_agent(kind, ws.agent.get("params", {}))
                limits = {**ps.agent_hosting_settings(session), "require_digest_pin": True}
                check_pod(kind.pod, limits=limits)
            token = core.issue_token(session, ws)
            secret, statefulset = manifests(session, ws, kind, conf, token)
            location = None if managed else _location(session, conf)
            try:
                kube.apply([secret, statefulset])
            except Exception as exc:
                if location is None:
                    raise
                raise _UncertainApply(location) from exc
            if location:
                _set(ws, location=location, retained_secret=None)
            _set(ws, applied=True, name=name, applied_at=now().isoformat(), error="")
            ws.pod_applied = True
            core._event(session, ws, "agent_started", pod=f"{name}-0")
        try:
            pod = _observe(kube, ws)
        except Exception:
            if managed:
                raise
            # A failed read must not roll back a successful launch or its token.
            _set(ws, pod=None, error="could not read the agent pod")
        else:
            _set(ws, error="")
            if (not managed and state.get("applied") and not state.get("location")
                    and _owned(ws, pod)):
                # Adopt a pre-upgrade pod only after confirming its labels.
                _set(ws, location=_location(session, conf))
        return
    # paused: the pod goes, the volume and the Secret stay; stopped: the Secret too
    kube.delete("statefulset", name)
    if ws.status == St.STOPPED.value:
        kube.delete("secret", name)
        ws.pod_applied = False
    else:
        # Keep the worker's cleanup index set until the last Secret goes.
        _set(ws, retained_secret=_location(session, conf))
    _set(ws, location=None, applied=False, pod=None, removed_at=now().isoformat())
    core._event(session, ws, "agent_removed", status=ws.status)


def _observe(kube, ws: Workspace) -> dict | None:
    pod = kube.get("pod", f"{name_of(ws)}-0")
    if pod is None:
        _set(ws, pod={"phase": "Pending", "ready": False, "restarts": 0})
        return None
    statuses = (pod.get("status") or {}).get("containerStatuses") or []
    waiting = next((s["state"]["waiting"].get("reason") for s in statuses
                    if (s.get("state") or {}).get("waiting")), None)
    _set(ws, pod={
        "phase": (pod.get("status") or {}).get("phase"),
        "ready": bool(statuses) and all(s.get("ready") for s in statuses),
        "restarts": sum(int(s.get("restartCount") or 0) for s in statuses),
        "waiting": waiting, "node": (pod.get("spec") or {}).get("nodeName"),
    })
    return pod


def restart(session: Session, ws: Workspace) -> None:
    """Replace the pod and keep any existing workspace volume."""
    if not wanted(ws) or ws.status == St.STOPPING.value or not _state(ws).get("applied"):
        raise HostingRefused("the agent has no pod running or is stopping")
    if managed_evaluation(ws):
        from app.workspaces import core

        kube, conf = _arena_host(session, settings(session))
        pinned = _state(ws).get("location")
        if not pinned or any(conf[k] != v for k, v in pinned.items()):
            raise HostingRefused("Arena host changed")
        secret, _ = manifests(session, ws, _kind(session, ws), conf, core.issue_token(session, ws))
        kube.apply([secret])
        kube.delete("pod", f"{name_of(ws)}-0")
        return
    conf = _state(ws).get("location") or settings(session)
    kube_for(session, conf).delete("pod", f"{name_of(ws)}-0")


def logs(session: Session, ws: Workspace, tail: int = 200) -> str:
    state = _state(ws)
    conf = state.get("location")
    if not conf and not managed_evaluation(ws):
        conf = state.get("retained_secret") or settings(session)
    if not conf:
        raise HostingRefused("no hosted pod location")
    return kube_for(session, conf).logs(
        f"autotune/workspace={ws.id}", tail=tail)
