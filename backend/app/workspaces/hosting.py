"""Agent hosting: the platform runs a hosted agent kind's pod for a workspace.

One StatefulSet per workspace, with its own volume, on the cluster the admin
names for agents (setting `agent_hosting`):

- made when the workspace runs, with a fresh workspace token and the LLM
  endpoint the settings name, both in the pod's own Secret;
- deleted when the workspace pauses (the volume stays, so it picks up where
  it was on resume) and when it stops (its Secret too; the volume stays for
  whoever wants to read it);
- restarted on request (the pod is deleted; the StatefulSet makes a new one
  on the same volume).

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
import json
import logging
import re
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import now
from app.core import platform_settings as ps
from app.db.models import AgentKindRow, Cluster, LlmEndpoint, PlatformSetting, Workspace
from app.db.models import WorkspaceStatus as St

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
        return json.loads(row.value) if row is not None and row.value else {}
    except ValueError:
        return {}


def check_settings(session: Session, raw: dict[str, Any]) -> dict[str, Any]:
    """The setting as stored, or HostingRefused with what is wrong."""
    if not isinstance(raw, dict):
        raise HostingRefused("hosting settings are an object")
    cluster = raw.get("cluster")
    if not str(cluster or "").isdigit() or session.get(Cluster, int(str(cluster))) is None:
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
    return {
        "cluster": int(str(cluster)), "namespace": str(raw.get("namespace") or ""),
        "llm_endpoint": int(str(endpoint)) if endpoint is not None else None,
        "api_url": api, "node_selector": {str(k): str(v) for k, v in selector.items()},
        "tolerations": tolerations, "storage_class": str(raw.get("storage_class") or ""),
        "volume_gi": int(raw.get("volume_gi") or 10),
    }


def put_settings(session: Session, value: dict[str, Any], user_id: int | None) -> dict:
    existing = settings(session)
    checked = check_settings(session, value)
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
            image.startswith(prefix) or fnmatch.fnmatchcase(image, prefix)
            for prefix in allowlist
        )
        if not matched:
            raise HostingRefused(
                f"image {image!r} is not in allowed_image_registries ({', '.join(allowlist)})"
            )
    m = _DIGEST_RE.search(image)
    if limits.get("require_digest_pin") and not m:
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
        for _, sub in mounts.items():
            sub_str = str(sub).strip()
            p = PurePosixPath(sub_str)
            if not sub_str or p.is_absolute() or ".." in p.parts:
                raise HostingRefused(
                    f"container {cname}: mount subPath {sub_str!r} must be a safe relative path"
                )
        mem = str(c.get("memory") or "2Gi").strip()
        cpu = str(c.get("cpu") or "").strip()
        if lim:
            mem_gi = _parse_memory_gi(mem)
            max_c_mem = lim.get("max_container_memory_gi")
            if max_c_mem is not None and mem_gi > float(max_c_mem):
                raise HostingRefused(
                    f"container {cname}: memory {mem} exceeds limit {max_c_mem}Gi"
                )
            total_mem_gi += mem_gi
            cpu_cores = _parse_cpu_cores(cpu) if cpu else 1.0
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


def name_of(ws: Workspace) -> str:
    return f"agent-ws{ws.id}"


def _llm(session: Session, conf: dict[str, Any], ws: Workspace) -> LlmEndpoint | None:
    chosen = (ws.agent.get("llm") or {}).get("endpoint") or conf.get("llm_endpoint")
    return session.get(LlmEndpoint, int(chosen)) if chosen is not None else None


def manifests(session: Session, ws: Workspace, kind: AgentKindRow, conf: dict[str, Any],
              token: str) -> tuple[dict, dict]:
    """The pod's Secret and its StatefulSet."""
    name = name_of(ws)
    llm = _llm(session, conf, ws)
    metered = bool((ws.agent.get("llm") or {}).get("metered"))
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
                env.append({"name": key, "value": _PLACEHOLDER.sub(
                    lambda m: values.get(m.group(1), ""), value)})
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
            "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                          "limits": limits_spec},
        })
    dirs = " ".join(f"/data/{d}" for d in sorted(mounts_needed)) or "/data"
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
                                         "runAsGroup": 1000, "fsGroup": 1000},
                     "initContainers": [{"name": "volume", "image": containers[0]["image"],
                                         "command": ["sh", "-c", f"mkdir -p {dirs}"],
                                         "volumeMounts": [{"name": "data",
                                                           "mountPath": "/data"}]}],
                     "containers": containers}},
                 "volumeClaimTemplates": [{"metadata": {"name": "data", "labels": labels}, "spec": {
                     "accessModes": ["ReadWriteOnce"],
                     **({"storageClassName": conf["storage_class"]}
                        if conf.get("storage_class") else {}),
                     "resources": {"requests": {"storage": f"{conf.get('volume_gi', 10)}Gi"}}}}]},
    }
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
    if not conf:
        for ws in live:
            _set(ws, error="agent hosting is not set up (PUT /api/v1/agents/hosting)")
        return
    try:
        kube = kube_for(session, conf)
    except Exception as exc:  # noqa: BLE001 - said on each workspace, tried next tick
        for ws in live:
            _set(ws, error=f"the agents' cluster: {exc}"[:500])
        return
    for ws in live:
        try:
            with session.begin_nested():
                _one(session, kube, conf, ws)
        except Exception as exc:  # noqa: BLE001
            logger.exception("hosting workspace %d failed", ws.id)
            _set(ws, error=str(exc)[:500])


def _one(session: Session, kube, conf: dict[str, Any], ws: Workspace) -> None:
    from app.workspaces import core

    name = name_of(ws)
    state = _state(ws)
    if wanted(ws):
        if not state.get("applied"):
            kind = _kind(session, ws)
            if kind is None or not (kind.pod or {}).get("containers"):
                _set(ws, error="the agent kind declares no pod")
                return
            token = core.issue_token(session, ws)
            secret, statefulset = manifests(session, ws, kind, conf, token)
            kube.apply([secret, statefulset])
            _set(ws, applied=True, name=name, applied_at=now().isoformat(), error="")
            ws.pod_applied = True
            core._event(session, ws, "agent_started", pod=f"{name}-0")
        _observe(kube, ws)
        return
    # paused: the pod goes, the volume and the Secret stay; stopped: the Secret too
    kube.delete("statefulset", name)
    if ws.status == St.STOPPED.value:
        kube.delete("secret", name)
    _set(ws, applied=False, pod=None, removed_at=now().isoformat())
    ws.pod_applied = False
    core._event(session, ws, "agent_removed", status=ws.status)


def _observe(kube, ws: Workspace) -> None:
    pod = kube.get("pod", f"{name_of(ws)}-0")
    if pod is None:
        _set(ws, pod={"phase": "Pending", "ready": False, "restarts": 0})
        return
    statuses = (pod.get("status") or {}).get("containerStatuses") or []
    waiting = next((s["state"]["waiting"].get("reason") for s in statuses
                    if (s.get("state") or {}).get("waiting")), None)
    _set(ws, pod={
        "phase": (pod.get("status") or {}).get("phase"),
        "ready": bool(statuses) and all(s.get("ready") for s in statuses),
        "restarts": sum(int(s.get("restartCount") or 0) for s in statuses),
        "waiting": waiting, "node": (pod.get("spec") or {}).get("nodeName"),
    })


def restart(session: Session, ws: Workspace) -> None:
    """The pod is deleted; its StatefulSet makes a new one on the same volume."""
    if not _state(ws).get("applied"):
        raise HostingRefused("the agent has no pod running")
    kube_for(session, settings(session)).delete("pod", f"{name_of(ws)}-0")


def logs(session: Session, ws: Workspace, tail: int = 200) -> str:
    return kube_for(session, settings(session)).logs(
        f"autotune/workspace={ws.id}", tail=tail)
