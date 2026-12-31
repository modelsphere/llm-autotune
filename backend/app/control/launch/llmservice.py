"""The LLMService driver: one run, one LLMService.

A run is launched as the object a production deploy is: an LLMService
(llm-operator) installing the engine chart, with the run's recipe as its
catalog layer. What the tuner measured is therefore what the chart renders,
and a winning recipe drops into the model catalog with nothing translated.

The operator installs the chart and reports the Helm outcome, and nothing
more: no readiness, no endpoint, no logs. So this driver keeps reading the
pods itself, the way the k8s driver it extends always has (state, failure
reasons, logs, the environment), selecting them by the run label the run
layer puts on every pod the chart makes.

    launch    compose catalog + site + run layers, apply the LLMService
    state     the operator's phase (Failed is a config the chart refused),
              then the pods (crashed, wedged, still coming up), then the front
              door: READY when the chart's Service has a ready endpoint, which
              is the leader under lws and the routers under pd
    endpoint  in-cluster DNS by default, `<service>.<ns>.svc:<port>`; a cluster
              set to "nodeport" gets the Service's node port on a node
    teardown  delete the LLMService; gone only when it AND its pods are gone,
              because an operator before 0.5.1 drops the object at uninstall
              while the pods are still terminating on their cards
"""

from __future__ import annotations

import json
import logging
from typing import Any

import yaml

from app.control.launch.base import (
    DeploymentHandle,
    DeploymentState,
    LaunchSpec,
)
from app.control.launch.k8s import (
    RUN_LABEL,
    K8sDriver,
    _hami_pool,
    _model_subpath,
    _node_selector,
    _tolerations,
)
from app.control.launch.k8s_api import LLMSVC_RESOURCE, K8sError, port_taken
from app.control.launch.pod_keys import parse_pod_keys
from app.control.recipe import Recipe
from app.control.recipe.check import card_resource_problems, recipe_problems
from app.control.recipe.compose import (
    API_VERSION,
    DEFAULT_GPU_RESOURCE,
    GPU_RESOURCE_SINCE,
    KIND,
    MANAGED_LABEL,
    RunPlan,
    Site,
    effective_values,
    files_keys,
    get_value,
    llmservice,
    merge,
    service_name,
    service_port,
    unanswered_inputs,
)
from app.control.recipe.legacy import from_fields
from app.control.recipe.shape import accelerator_names, shape

logger = logging.getLogger(__name__)

# The engine container's name in each chart's pod (`sglang`/`vllm`); the
# others are the hang-watcher sidecar and, under pd, the router.
_ENGINE_CONTAINERS = ("sglang", "vllm")

# On the fixed-port Service while it only holds the port: no pod carries it,
# so the Service selects nothing until the chart's front door exists.
_CLAIM_LABEL = "autotune.modelsphere.dev/port-claim"


def _exact_version(text: str) -> tuple[int, ...] | None:
    """`0.9.4` as (0, 9, 4); None for a range or anything else, which the
    operator resolves and this driver cannot judge."""
    parts = text.strip().lstrip("v").split("-", 1)[0].split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def recipe_of(spec: LaunchSpec) -> Recipe:
    """The run's recipe: its own when the campaign stores one, else built from
    today's campaign fields (recipe/legacy.py)."""
    if spec.recipe:
        return Recipe.model_validate(spec.recipe)
    return from_fields(
        engine=spec.engine,
        image=spec.image,
        served_model_name=spec.served_model_name,
        engine_args=spec.engine_args,
        extra_env=spec.env,
        extra_volumes=spec.volumes,
        nodes=spec.nnodes,
    )


def files_configmap(release: str) -> str:
    """(1.9) The ConfigMap holding a run's mounted files."""
    return f"{release}-files"[:63].rstrip("-")


class LLMServiceDriver(K8sDriver):
    name = "k8s"
    # (1.9) A launch's files go in a ConfigMap the chart mounts (`volumes`).
    mounts_files = True

    @property
    def _resource(self) -> str:
        return LLMSVC_RESOURCE

    def card_request_resource(self) -> str:
        s = self.settings
        return (s.k8s_gpu_request_resource or s.k8s_gpu_resource).strip()

    def _run_selector(self, spec_or_handle) -> str:
        if getattr(spec_or_handle, "workload", False):
            return super()._run_selector(spec_or_handle)
        run = getattr(spec_or_handle, "run_id", None)
        if run is None:
            name = getattr(spec_or_handle, "container_name", "") or ""
            run = name.rsplit("-", 1)[-1] if name else ""
        return f"{RUN_LABEL}={run}"

    # -- composition ---------------------------------------------------------

    def site(self, spec: LaunchSpec, recipe: Recipe) -> Site:
        s = self.settings
        extra: dict[str, Any] = {}
        if s.k8s_shm_size_mb:
            extra["shm"] = {"enabled": True, "sizeLimit": f"{int(s.k8s_shm_size_mb)}Mi"}
        requests = {
            k: v
            for k, v in (("cpu", s.k8s_engine_cpu_request), ("memory", s.k8s_engine_memory_request))
            if v
        }
        limits = {
            k: v
            for k, v in (("cpu", s.k8s_engine_cpu_limit), ("memory", s.k8s_engine_memory_limit))
            if v
        }
        if requests or limits:
            extra["resources"] = {
                **({"requests": requests} if requests else {}),
                **({"limits": limits} if limits else {}),
            }
        if s.k8s_site_values.strip():
            try:
                site_values = json.loads(s.k8s_site_values)
            except ValueError as exc:
                raise RuntimeError(
                    f"cluster setup: the cluster's site values are not JSON ({exc})"
                ) from exc
            if not isinstance(site_values, dict):
                raise RuntimeError("cluster setup: the cluster's site values must be a JSON object")
            extra = merge(extra, site_values)
        # The cluster's pod keys, over the site values' own (a form field is
        # the more specific setting). The run's labels still go over these.
        for field, key, labels in ((s.k8s_pod_labels, "podLabels", True),
                                   (s.k8s_pod_annotations, "podAnnotations", False)):
            try:
                keys = parse_pod_keys(field, labels=labels)
            except ValueError as exc:
                raise RuntimeError(f"cluster setup: the cluster's {key}: {exc}") from exc
            if keys:
                extra = merge(extra, {key: keys})
        claim = s.k8s_model_pvc.strip()
        if claim:
            if recipe.topology == "pd":
                raise RuntimeError("cluster setup: PD model volumes require node-local weights")
            root = s.k8s_model_pvc_root.rstrip("/")
            path = spec.model_path.rstrip("/")
            outside = root and path != root and not path.startswith(root + "/")
            if not path.startswith("/") or outside:
                raise RuntimeError("cluster setup: model path is outside the configured PVC root")
            sub = _model_subpath(path, s)
            if any(part in {"", ".", ".."} for part in path.split("/")[1:]):
                raise RuntimeError("cluster setup: invalid model directory on the weights PVC")
            extra = merge(extra, {
                "model": {"existingClaim": claim, "subPath": sub, "localPath": ""},
            })
        gpus = max(1, recipe.gpus)
        return Site(
            namespace=s.k8s_namespace,
            chart_repo=s.k8s_chart_repo,
            chart_credentials_secret=s.k8s_chart_credentials_secret,
            model_local_path=spec.model_path,
            image_mirror=s.k8s_image_mirror,
            node_selector=_node_selector(spec, s),
            tolerations=_tolerations(gpus, s),
            gpu_resource=self.card_request_resource(),
            scheduler_name=s.k8s_scheduler_name.strip(),
            extra_values=extra,
            endpoint=s.k8s_endpoint or "dns",
        )

    def manifest(self, spec: LaunchSpec) -> tuple[Recipe, dict[str, Any]]:
        recipe = recipe_of(spec)
        model = recipe.values.get("model") or {}
        if "existingClaim" in model or "subPath" in model:
            raise RuntimeError(
                "the chart refuses this config: only the site selects the weights PVC"
            )
        blocking = recipe_problems(recipe)
        if blocking:
            raise RuntimeError(
                "the chart refuses this config: " + "; ".join(p["message"] for p in blocking)
            )
        run = RunPlan(
            run_id=spec.run_id,
            release=spec.container_name,
            allowed_nodes=list(spec.allowed_nodes),
            files=files_keys(spec.files),
            files_configmap=files_configmap(spec.container_name) if spec.files else "",
        )
        obj = llmservice(recipe, self.site(spec, recipe), run, spec.chart_version)
        self._check_composed(recipe, obj)
        return recipe, obj

    @staticmethod
    def _check_composed(recipe: Recipe, obj: dict[str, Any]) -> None:
        """What only shows once the cluster's layer is on the recipe, checked
        here so the run fails at launch with the reason, not minutes later on
        the cluster with the chart's."""
        values = effective_values(
            [(layer["name"], layer["values"]) for layer in obj["spec"]["layers"]]
        )
        blocking = card_resource_problems(values)
        if blocking:
            raise RuntimeError(
                "the chart refuses this config: " + "; ".join(p["message"] for p in blocking)
            )
        resource = str(get_value(values, "model.gpuResource") or "").strip()
        chart = obj["spec"]["chart"]
        since = GPU_RESOURCE_SINCE.get(str(chart.get("name") or ""))
        version = _exact_version(str(chart.get("version") or ""))
        if resource and resource != DEFAULT_GPU_RESOURCE and since and version:
            if version < _exact_version(since):
                raise RuntimeError(
                    f"cluster setup: this cluster's cards are requested as {resource}, which"
                    f" needs chart {chart['name']} {since} or newer (model.gpuResource), not"
                    f" {chart['version']}; name a chart version of at least {since}"
                )
        missing = unanswered_inputs(recipe, values)
        if missing:
            raise RuntimeError(
                "cluster setup: this recipe leaves "
                + ", ".join(missing)
                + " to the cluster; set "
                + ("it" if len(missing) == 1 else "them")
                + " in the cluster's site values"
            )

    # -- DeploymentDriver ----------------------------------------------------

    def launch(self, spec: LaunchSpec) -> tuple[DeploymentHandle, str]:
        recipe, obj = self.manifest(spec)
        values = effective_values(
            [(layer["name"], layer["values"]) for layer in obj["spec"]["layers"]]
        )
        effective = recipe.model_copy(update={"values": values})
        pods = shape(effective)
        resource = get_value(values, "model.gpuResource") or DEFAULT_GPU_RESOURCE
        explicit = accelerator_names(values)
        if explicit and not effective.gpus and effective.topology != "pd":
            resource = max(explicit, key=lambda key: max(
                int((values["resources"].get(section) or {}).get(key, 0))
                for section in ("requests", "limits")
            ))
        annotations = values.get("podAnnotations") or {}
        labels = values.get("podLabels") or {}
        whole_pool = ""
        if (annotations.get("hami.io/compute-mode") or
                annotations.get("device.rise.io/compute-mode")) == "whole":
            whole_pool = _hami_pool(labels, annotations)
        requests: dict[int, int] = {}
        for group in pods.groups:
            if group.gpus > 0 and group.count > 0:
                requests[group.gpus] = requests.get(group.gpus, 0) + group.count
        self._check_pool_capacity(
            spec, values.get("nodeSelector") or {}, spec.allowed_nodes,
            resource, requests, whole_pool=whole_pool,
        )
        fixed = self._fixed_port_mode()
        if fixed:
            # The port first: refused, nothing else is applied and the run
            # waits. Applying the engine first would create and withdraw an
            # LLMService on every tick of the wait.
            self._claim_port(spec, service_port(recipe))
        if spec.files:
            # Before the engine, so its pods never wait on a missing volume.
            self.api.apply(self._files_configmap(spec))
        try:
            self.api.apply(obj)
            if spec.files:
                self._own_files(spec)
            if fixed:
                # Owned by the LLMService from here, so it goes with the run
                # whichever way the run ends.
                self._own_port(spec, service_port(recipe))
        except BaseException:
            if fixed:
                self.api.delete("service", fixed_port_service(spec.container_name))
            if spec.files and self.api.get(self._resource, spec.container_name) is None:
                self.api.delete("configmap", files_configmap(spec.container_name))
            raise
        handle = DeploymentHandle(
            driver=self.name,
            container_name=spec.container_name,
            machine=spec.machine,
            endpoint_url=self._endpoint(spec, recipe),
        )
        return handle, "kubectl apply -f - <<'EOF'\n" + yaml.safe_dump(
            obj, sort_keys=False, width=1000
        ) + "EOF"

    def attach(self, spec: LaunchSpec) -> DeploymentHandle | None:
        obj = self.api.get(self._resource, spec.container_name)
        if obj is None:
            return None
        return DeploymentHandle(
            driver=self.name,
            container_name=spec.container_name,
            machine=spec.machine,
            endpoint_url=self._endpoint(spec, recipe_of(spec), obj),
        )

    def state(self, handle: DeploymentHandle) -> DeploymentState:
        obj = self.api.get(self._resource, handle.container_name)
        if obj is None:
            return DeploymentState.GONE
        if self._operator_failure(obj) is not None:
            return DeploymentState.CRASHED
        pods = self._pod_state(self._run_selector(handle))
        if pods == DeploymentState.CRASHED:
            return DeploymentState.CRASHED
        reason = self.failure_reason(handle)
        if reason is not None and reason[0] not in _transient():
            return DeploymentState.CRASHED
        ready = self._front_door_ready(obj, handle)
        if ready is None:
            # Endpoints unreadable: the pods' own readiness is the next best
            # signal. Not exact under lws, whose workers have no probe.
            return pods
        return DeploymentState.READY if ready else DeploymentState.STARTING

    def failure_reason(self, handle: DeploymentHandle) -> tuple[str, str] | None:
        try:
            obj = self.api.get(self._resource, handle.container_name)
        except Exception:
            obj = None
        failure = self._operator_failure(obj) if obj else None
        if failure is not None:
            return failure
        return super().failure_reason(handle)

    def launch_nodes(self, spec: LaunchSpec) -> tuple[DeploymentHandle, list[str]]:
        """One object, however many pods: the chart makes the gang (lws) or the
        role pair (pd) itself."""
        handle, command = self.launch(spec)
        return handle, [command]

    def teardown(self, handle: DeploymentHandle) -> None:
        if handle.workload:
            super().teardown(handle)
            return
        self.api.delete(self._resource, handle.container_name)
        # Owned by the LLMService, so collected with it anyway; a launch that
        # stopped between the two writes left it unowned.
        try:
            if self.api.get("configmap", files_configmap(handle.container_name)) is not None:
                self.api.delete("configmap", files_configmap(handle.container_name))
        except Exception:  # noqa: BLE001 - collected with its owner
            pass
        if self.settings.k8s_service_nodeport:
            # Owned by the LLMService, so collected with it anyway; deleted
            # here so the fixed port is free for the next run at once.
            try:
                self.api.delete("service", fixed_port_service(handle.container_name))
            except Exception:  # noqa: BLE001 - collected with its owner
                pass

    def is_gone(self, handle: DeploymentHandle) -> bool:
        if handle.workload:
            return super().is_gone(handle)
        if self.api.get(self._resource, handle.container_name) is not None:
            return False
        try:
            if self.api.list("pods", self._run_selector(handle)):
                return False
        except Exception:
            return False  # unproven: the cards stay held
        return self._port_released(handle.container_name)

    def release_leftovers(self, spec: LaunchSpec) -> bool:
        """The fixed-port Service, which k8s would collect with its LLMService
        in its own time: deleted now, and gone before the port reads as free."""
        if not self._fixed_port_mode():
            return True
        self.api.delete("service", fixed_port_service(spec.container_name))
        return self._port_released(spec.container_name)

    def _port_released(self, release: str) -> bool:
        if not self.settings.k8s_service_nodeport:
            return True
        try:
            return self.api.get("service", fixed_port_service(release)) is None
        except Exception:
            return False  # unproven: the port stays held

    def environment(self, handle: DeploymentHandle) -> dict[str, Any]:
        snapshot: dict[str, Any] = {}
        try:
            pods = self.api.list("pods", self._run_selector(handle))
            for pod in pods:
                for container in (pod.get("spec") or {}).get("containers") or []:
                    if container.get("name") in _ENGINE_CONTAINERS and container.get("image"):
                        snapshot.setdefault("image_tag", container["image"])
                for status in (pod.get("status") or {}).get("containerStatuses") or []:
                    image_id = str(status.get("imageID") or "")
                    if status.get("name") in _ENGINE_CONTAINERS and "@sha256:" in image_id:
                        snapshot.setdefault("image_digest", image_id.split("://", 1)[-1])
                node = (pod.get("spec") or {}).get("nodeName")
                if node and "k8s_node" not in snapshot:
                    snapshot["k8s_node"] = node
                    card_type = self._node_card_type(node)
                    if card_type:
                        snapshot["card_type"] = card_type
            obj = self.api.get(self._resource, handle.container_name) or {}
            chart = (obj.get("status") or {}).get("chart") or {}
            if chart.get("version"):
                snapshot["chart"] = f"{chart.get('name')}-{chart['version']}"
                # What the operator resolved: the campaign pins it (supervisor).
                snapshot["chart_version"] = str(chart["version"])
        except Exception as exc:
            logger.warning("llmservice environment for %s failed: %s", handle.container_name, exc)
        return {k: v for k, v in snapshot.items() if v}

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _operator_failure(obj: dict[str, Any]) -> tuple[str, str] | None:
        """The operator's own verdict, when it is final.

        `Failed` covers three different things. The chart refusing these values
        (a render guard: Helm's "execution error", or its values schema) is a
        verdict on the config.
        A repository it may not use or cannot resolve, a release it does not
        own, is the cluster's setup, and every config would meet it. Any other
        apply error the operator retries with backoff, so it is not final."""
        status = obj.get("status") or {}
        if status.get("phase") != "Failed":
            return None
        reason = ""
        for condition in status.get("conditions") or []:
            if condition.get("type") == "Applied" and condition.get("status") == "False":
                reason = condition.get("reason") or ""
        message = str(status.get("message") or reason or "the operator could not apply the chart")
        # A render guard ("execution error") or the chart's values.schema.json
        # refusing a value: either way these values, not the cluster.
        refused = "execution error" in message or "meet the specifications of the schema" in message
        if refused or reason == "Failed":
            return ("bad_config", f"the chart refuses this config: {message}"[:2000])
        if reason in ("ChartRepoNotAllowed", "ChartResolveFailed", "Drift", "PendingRelease"):
            return ("cluster_setup", f"cluster setup: {reason}: {message}"[:2000])
        return None

    def _front_door_ready(self, obj: dict[str, Any], handle: DeploymentHandle) -> bool | None:
        name = service_name(self._recipe_from_obj(obj), handle.container_name)
        try:
            endpoints = self.api.get("endpoints", name)
        except Exception:
            return None
        if endpoints is None:
            return False
        return any(subset.get("addresses") for subset in endpoints.get("subsets") or [])

    @staticmethod
    def _recipe_from_obj(obj: dict[str, Any]) -> Recipe:
        spec = obj.get("spec") or {}
        catalog = next(
            (layer for layer in spec.get("layers") or [] if layer.get("name") == "catalog"), {}
        )
        chart = (spec.get("chart") or {}).get("name") or "sglang"
        return Recipe(engine=chart, chart={"name": chart}, values=catalog.get("values") or {})

    def _endpoint(
        self, spec: LaunchSpec, recipe: Recipe, owner: dict[str, Any] | None = None
    ) -> str:
        name = service_name(recipe, spec.container_name)
        port = service_port(recipe)
        if (self.settings.k8s_endpoint or "dns") != "nodeport":
            return f"http://{name}.{self.settings.k8s_namespace}.svc:{port}"
        svc = self.api.get("service", name)
        host = self.settings.k8s_node_host or self._first_node_ip()
        if svc is not None and self._fixed_port_mode():
            try:
                node_port = self._fixed_port(spec, svc, port, owner)
            except K8sError as exc:
                # Not raised: attach() is how a teardown finds the run, and a
                # port Service that will not update must not keep it running.
                logger.warning("fixed port of %s not pointed at its front door: %s",
                               spec.container_name, exc)
                return ""
        else:
            ports = ((svc or {}).get("spec") or {}).get("ports") or []
            node_port = ports[0].get("nodePort") if ports else None
        if host and node_port:
            return f"http://{host}:{node_port}"
        # The operator creates the Service after the apply returns; attach()
        # re-resolves once the run is ready.
        return ""

    def _fixed_port_mode(self) -> bool:
        return (self.settings.k8s_endpoint or "dns") == "nodeport" and bool(
            self.settings.k8s_service_nodeport
        )

    def _claim_port(self, spec: LaunchSpec, port: int) -> None:
        """Take the cluster's fixed NodePort on a Service that selects nothing
        yet. Held by anything else, in any namespace, the launch is deferred
        with nothing applied, naming the holder when it is in our namespace.
        A claim this run already has (an attempt that stopped before its
        engine was applied) is kept as it is."""
        if self.api.get("service", fixed_port_service(spec.container_name)) is not None:
            return
        try:
            self.api.apply(self._port_service(
                spec, port, {RUN_LABEL: str(spec.run_id), _CLAIM_LABEL: "true"},
            ))
        except K8sError as exc:
            if not port_taken(exc):
                raise
            raise self._port_refused() from exc

    def _own_port(self, spec: LaunchSpec, port: int) -> None:
        """Hand the claim to the LLMService just applied, keeping its address."""
        owner = self.api.get(self._resource, spec.container_name) or {}
        uid = (owner.get("metadata") or {}).get("uid", "")
        current = self.api.get("service", fixed_port_service(spec.container_name))
        if not uid or current is None:
            return
        selector = dict((current.get("spec") or {}).get("selector") or {})
        self.api.apply(self._port_service(spec, port, selector, uid, current))

    def _files_configmap(self, spec: LaunchSpec, owner_uid: str = "") -> dict[str, Any]:
        keys = files_keys(spec.files)
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": files_configmap(spec.container_name),
                "namespace": self.settings.k8s_namespace,
                "labels": {RUN_LABEL: str(spec.run_id), MANAGED_LABEL: "true"},
                "ownerReferences": [{
                    "apiVersion": API_VERSION, "kind": KIND,
                    "name": spec.container_name, "uid": owner_uid,
                }] if owner_uid else [],
            },
            "data": {keys[path]: content for path, content in spec.files.items()},
        }

    def _own_files(self, spec: LaunchSpec) -> None:
        """Hand the files to the LLMService just applied, so they go with it."""
        owner = self.api.get(self._resource, spec.container_name) or {}
        uid = (owner.get("metadata") or {}).get("uid", "")
        if uid:
            self.api.apply(self._files_configmap(spec, uid))

    def _fixed_port(
        self, spec: LaunchSpec, front: dict[str, Any], port: int,
        owner: dict[str, Any] | None = None,
    ) -> int | None:
        """The cluster's fixed NodePort, on a Service of AutoTune's own: the
        engine charts take no `nodePort`, so the one a firewall lets through
        cannot be asked of theirs. Claimed at launch, it is pointed here at
        what the chart's front door selects (the leader under lws, the routers
        under pd). None when the claim is gone.

        Only ever repointed, never made: attach() runs on every tick of a
        teardown too, and a claim made again here, after teardown deleted it
        and while the LLMService waits on its finalizer, held the port after
        the run was over."""
        node_port = int(self.settings.k8s_service_nodeport)
        current = self.api.get("service", fixed_port_service(spec.container_name))
        if current is None:
            return None
        selector = dict((front.get("spec") or {}).get("selector") or {})
        if (current.get("spec") or {}).get("selector") == selector:
            return node_port
        owner = owner if owner is not None else self.api.get(self._resource, spec.container_name)
        meta = (owner or {}).get("metadata") or {}
        if not meta or meta.get("deletionTimestamp"):
            return node_port  # going: nothing to point at
        self.api.apply(self._port_service(
            spec, port, selector, meta.get("uid", ""), current,
        ))
        return node_port

    def _port_service(
        self, spec: LaunchSpec, port: int, selector: dict[str, str],
        owner_uid: str = "", current: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "type": "NodePort",
            "selector": selector,
            "ports": [{
                "name": "http-inference", "port": port, "targetPort": port,
                "nodePort": int(self.settings.k8s_service_nodeport),
            }],
        }
        # An update keeps the address the claim was given.
        for key in ("clusterIP", "clusterIPs"):
            if ((current or {}).get("spec") or {}).get(key):
                body[key] = current["spec"][key]
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": fixed_port_service(spec.container_name),
                "namespace": self.settings.k8s_namespace,
                "labels": {RUN_LABEL: str(spec.run_id), MANAGED_LABEL: "true"},
                "ownerReferences": [{
                    "apiVersion": API_VERSION, "kind": KIND,
                    "name": spec.container_name, "uid": owner_uid,
                }] if owner_uid else [],
            },
            "spec": body,
        }


def fixed_port_service(release: str) -> str:
    """AutoTune's NodePort Service for a run on a cluster with a fixed port."""
    return f"{release[:60].rstrip('-')}-np"


def _transient() -> frozenset[str]:
    from app.control.launch.failures import TRANSIENT_PLACEMENT_FAILURES

    return frozenset(TRANSIENT_PLACEMENT_FAILURES)
