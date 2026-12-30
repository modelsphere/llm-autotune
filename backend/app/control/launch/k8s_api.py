"""The cluster transport, isolated behind a narrow interface.

The k8s driver's *logic* — render a LaunchSpec into a workload, map its status
onto a DeploymentState, find it again by name, delete it idempotently — is
worth testing now, before a cluster exists. What that logic cannot have baked
in is *how the API is actually reached*: shelling out to kubectl, an in-cluster
Python client, or a REST call are all plausible and none is decided. So the
transport is this small ABC, and the driver is written against it.

Two shipping implementations:

- `KubectlApi` shells out to the `kubectl` binary, inheriting the worker's
  kubeconfig / service-account exactly as the ssh driver inherits ~/.ssh. It is
  the pragmatic first substrate: it works wherever a kubeconfig does, needs no
  Python client dependency, and its calls read like the commands an operator
  would run by hand.
- `UnavailableK8sApi` is the default until the migration lands. Every call
  raises `K8sUnavailable` with a message that says what to configure, so a
  half-configured platform fails loudly and specifically instead of with a
  cryptic connection error deep in a launch.

Tests supply their own in-memory fake — the whole reason the seam is this
shape.

Resources are addressed by a `resource` string (`get`/`delete`/`list`) so the
same transport reaches both the custom resource (`inferenceservices.<group>`)
and the pods the operator creates under it (`pods`); the driver knows the
names, the transport just runs the call.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from typing import Any

import yaml

from app.control.launch.clusters import K8sClusterSettings, as_cluster

logger = logging.getLogger(__name__)

# Pods that still hold what they asked for: a finished pod's requests no
# longer count against its node.
_UNFINISHED_PODS = "status.phase!=Succeeded,status.phase!=Failed"


def _unlink_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


HAMI_DEVICES = "gpudevices.resource.hami.io"

# An LLMService (llm-operator), addressed the way kubectl names it. Fixed, not a
# setting: unlike the TuningRun the old "custom" mode reconciled, its group and
# version are the operator's published API.
LLMSVC_GROUP = "serving.modelsphere.dev"
LLMSVC_VERSION = "v1alpha1"
LLMSVC_PLURAL = "llmservices"
LLMSVC_RESOURCE = f"{LLMSVC_PLURAL}.{LLMSVC_GROUP}"



def _why(exc) -> str:
    """An API error's reason and, when the server gave one, its message: a 422
    says which field it refused and why ("spec.chart.repo ... should match
    '^(https://|oci://).+'"), which the reason alone ("Unprocessable Entity")
    does not."""
    try:
        message = json.loads(exc.body or "{}").get("message", "")
    except (TypeError, ValueError, AttributeError):
        message = ""
    return f"{exc.reason}: {message[:1500]}" if message else str(exc.reason)

class K8sError(RuntimeError):
    """A cluster call failed. Raised as RuntimeError so the supervisor
    classifies it as an infrastructure failure (retryable) rather than letting
    it escape as an unexpected supervisor crash — same contract as the ssh
    driver's timeouts."""


class K8sForbidden(K8sError):
    """The service account lacks permission for this request."""


class HamiInventoryMissing(K8sError):
    """The cluster does not serve the GPUDevice collection."""


def port_taken(error: object) -> bool:
    """A Service refused for a NodePort that another Service already holds,
    in any namespace: the cluster says so in these words, whoever holds it."""
    return "provided port is already allocated" in str(error)


class K8sUnavailable(K8sError):
    """The k8s substrate was used but never configured. Distinct from a
    transient cluster error: this one never succeeds on retry."""


class K8sApi(ABC):
    """Everything the k8s driver needs from the cluster, and nothing more."""

    @abstractmethod
    def apply(self, manifest: dict | list[dict]) -> None:
        """Create-or-update a resource, or a list of them, from manifest(s)
        (server-side apply). Idempotent: relaunching the same run re-applies the
        same objects. A list is applied atomically enough for our purpose —
        a workload and its Service go up together."""

    @abstractmethod
    def get(self, resource: str, name: str) -> dict | None:
        """The named object as parsed JSON, or None if it does not exist."""

    @abstractmethod
    def delete(self, resource: str, name: str) -> None:
        """Delete the named object. Idempotent — a missing object is success,
        because teardown must succeed on a half-dead deployment."""

    @abstractmethod
    def list(self, resource: str, label_selector: str = "") -> list[dict]:
        """Objects of a kind, optionally narrowed by label selector."""

    def can_i(self, verb: str, resource: str, group: str = "") -> bool | None:
        """Whether this credential may `verb` `resource` in the namespace (a
        SelfSubjectAccessReview — asks the API server, creates nothing). None
        when the transport cannot ask, which a caller reads as "unknown"."""
        return None

    def list_cluster_pods(self) -> list[dict]:
        """Every pod in the cluster that is not finished, in all namespaces.
        Read-only, for counting the cards other workloads hold on a node. A
        transport without it raises NotImplementedError; a credential the
        cluster refuses raises K8sError."""
        raise NotImplementedError

    def exec(self, pod: str, container: str, command: list[str], timeout: int) -> tuple[int, str]:
        """Run `command` in a container of a running pod: (exit code, output,
        stdout then stderr). 124 when it ran out of time. Raises K8sError when
        the cluster refuses."""
        raise NotImplementedError

    @abstractmethod
    def logs(self, label_selector: str, tail: int = 200) -> str:
        """Recent logs from the pods matching a selector (the operator labels a
        CR's pods with its name), concatenated. Best-effort: returns '' rather
        than raising, because a log we cannot read must never fail a run."""


class UnavailableK8sApi(K8sApi):
    """The default until the cluster migration lands: every call explains what
    is missing instead of failing obscurely."""

    _MSG = (
        "the k8s launch driver is selected but not configured — set "
        "AUTOTUNE_K8S_API_MODE=kubectl (and the k8s_* cluster settings) once the "
        "GPU cluster migration is live"
    )

    def apply(self, manifest: dict | list[dict]) -> None:
        raise K8sUnavailable(self._MSG)

    def get(self, resource: str, name: str) -> dict | None:
        raise K8sUnavailable(self._MSG)

    def delete(self, resource: str, name: str) -> None:
        raise K8sUnavailable(self._MSG)

    def list(self, resource: str, label_selector: str = "") -> list[dict]:
        raise K8sUnavailable(self._MSG)

    def logs(self, label_selector: str, tail: int = 200) -> str:
        raise K8sUnavailable(self._MSG)


class KubectlApi(K8sApi):
    """Reaches the cluster by shelling out to `kubectl`.

    Mirrors the ssh driver's use of the system `ssh` binary: no client library,
    the ambient kubeconfig / in-cluster service account supplies credentials,
    and `--namespace`/`--context` come from settings so one worker can be
    pointed at one cluster slice. Every call is bounded by a timeout and
    converts a non-zero exit into `K8sError`, so a wedged cluster call is a
    classified failure rather than a hang.
    """

    def __init__(self, cluster: K8sClusterSettings | Any | None = None):
        self.cluster = as_cluster(cluster)
        self._kc_path: str | None = None

    def _materialized_kubeconfig(self) -> str:
        """kubectl needs a FILE, but a cluster credential lives encrypted in the
        DB. Write it once per transport, mode 0600, and remove it at exit."""
        if self._kc_path is None:
            fd, path = tempfile.mkstemp(prefix="autotune-kubeconfig-", suffix=".yaml")
            with os.fdopen(fd, "w") as handle:
                handle.write(self.cluster.kubeconfig_content)
            os.chmod(path, 0o600)
            atexit.register(_unlink_quietly, path)
            self._kc_path = path
        return self._kc_path

    def _kubeconfig_args(self) -> list[str]:
        if self.cluster.kubeconfig_content:
            return ["--kubeconfig", self._materialized_kubeconfig()]
        if self.cluster.k8s_kubeconfig:
            return ["--kubeconfig", self.cluster.k8s_kubeconfig]
        return []

    def _base(self) -> list[str]:
        cmd = [self.cluster.k8s_kubectl_bin, "--namespace", self.cluster.k8s_namespace]
        cmd += self._kubeconfig_args()
        if self.cluster.k8s_context:
            cmd += ["--context", self.cluster.k8s_context]
        return cmd

    def _run(self, args: list[str], *, stdin: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                self._base() + args,
                input=stdin,
                capture_output=True,
                text=True,
                timeout=self.cluster.k8s_call_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise K8sError(
                f"kubectl {' '.join(args[:2])} timed out after "
                f"{self.cluster.k8s_call_timeout}s"
            ) from exc
        except FileNotFoundError as exc:
            raise K8sUnavailable(
                f"kubectl binary '{self.cluster.k8s_kubectl_bin}' not found on the worker"
            ) from exc

    def apply(self, manifest: dict | list[dict]) -> None:
        # A list of objects is wrapped in a v1 List, which `kubectl apply -f -`
        # unpacks — one round-trip for the workload and its Service.
        doc = (
            {"apiVersion": "v1", "kind": "List", "items": manifest}
            if isinstance(manifest, list)
            else manifest
        )
        result = self._run(["apply", "-f", "-"], stdin=json.dumps(doc))
        if result.returncode != 0:
            raise K8sError(f"kubectl apply failed: {result.stderr.strip()[:2000]}")

    def get(self, resource: str, name: str) -> dict | None:
        result = self._run(["get", resource, name, "-o", "json"])
        if result.returncode != 0:
            # `kubectl get` says "NotFound" on stderr for a missing object; that
            # is None (the object is gone), not an error.
            if "NotFound" in result.stderr or "not found" in result.stderr.lower():
                return None
            raise K8sError(f"kubectl get {resource}/{name} failed: {result.stderr.strip()[:500]}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise K8sError(f"kubectl get {resource}/{name} returned non-JSON") from exc

    def delete(self, resource: str, name: str) -> None:
        result = self._run(["delete", resource, name, "--ignore-not-found", "--wait=false"])
        if result.returncode != 0 and "NotFound" not in result.stderr:
            raise K8sError(
                f"kubectl delete {resource}/{name} failed: {result.stderr.strip()[:500]}"
            )

    def list(self, resource: str, label_selector: str = "") -> list[dict]:
        args = ["get", resource, "-o", "json"]
        if label_selector:
            args += ["-l", label_selector]
        result = self._run(args)
        if result.returncode != 0:
            if resource == HAMI_DEVICES and (
                f'the server doesn\'t have a resource type "{HAMI_DEVICES}"' in result.stderr
                or 'the server doesn\'t have a resource type "gpudevices"' in result.stderr
                or "Error from server (NotFound)" in result.stderr
            ):
                raise HamiInventoryMissing(result.stderr.strip())
            error = K8sForbidden if "Error from server (Forbidden)" in result.stderr else K8sError
            raise error(f"kubectl get {resource} failed: {result.stderr.strip()[:500]}")
        return self._items(resource, result.stdout)

    def list_cluster_pods(self) -> list[dict]:
        result = self._run([
            "get", "pods", "--all-namespaces", "-o", "json",
            "--field-selector", _UNFINISHED_PODS,
        ])
        if result.returncode != 0:
            error = K8sForbidden if "Error from server (Forbidden)" in result.stderr else K8sError
            raise error(f"kubectl get pods -A failed: {result.stderr.strip()[:500]}")
        return self._items("pods", result.stdout)

    @staticmethod
    def _items(resource: str, output: str) -> list[dict]:
        # An incomplete list must never count as zero pods or zero quotas.
        try:
            items = json.loads(output)["items"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise K8sError(f"kubectl get {resource} returned an invalid list") from exc
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise K8sError(f"kubectl get {resource} returned an invalid list")
        return items

    def can_i(self, verb: str, resource: str, group: str = "") -> bool | None:
        target = f"{resource}.{group}" if group else resource
        result = self._run(["auth", "can-i", verb, target])
        answer = result.stdout.strip().lower()
        # Exit 1 with "no" is an answer, not an error; anything else on a
        # non-zero exit is the API server refusing to say.
        if answer.startswith("yes"):
            return True
        if answer.startswith("no"):
            return False
        raise K8sError(f"kubectl auth can-i failed: {result.stderr.strip()[:500]}")

    def exec(self, pod: str, container: str, command: list[str], timeout: int) -> tuple[int, str]:
        try:
            done = subprocess.run(
                self._base() + ["exec", pod, "-c", container, "--", *command],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            return 124, out + f"\n(timed out after {timeout}s)"
        return done.returncode, done.stdout + done.stderr

    def logs(self, label_selector: str, tail: int = 200) -> str:
        # --all-containers so the engine's log is captured even when the pod
        # runs a sidecar; --prefix so multi-pod output stays attributable.
        args = ["logs", "-l", label_selector, "--tail", str(tail), "--all-containers", "--prefix"]
        # A crash-looping engine has already been restarted: its current
        # container is a fresh one with nothing in it, and what explains the
        # crash (out of memory, a refused flag) is in the previous one. That
        # call fails when nothing was restarted, which is fine.
        previous = self._run([*args, "--previous"])
        result = self._run(args)
        if result.returncode != 0:
            logger.warning("kubectl logs -l %s failed: %s", label_selector, result.stderr[:300])
            return previous.stdout.strip() if previous.returncode == 0 else ""
        current = (result.stdout + "\n" + result.stderr).strip()
        if previous.returncode == 0 and previous.stdout.strip():
            return f"{previous.stdout.strip()}\n--- restarted ---\n{current}".strip()
        return current


def _bound_calls(api_client, seconds: int) -> None:
    """Limit connect time and read inactivity on this client's REST requests.

    A silent apiserver during capacity discovery can block the whole worker.
    Apply the default at the transport so it also covers streamed pod logs.
    """
    import socket

    import urllib3

    pool = getattr(getattr(api_client, "rest_client", None), "pool_manager", None)
    if pool is None or not hasattr(pool, "connection_pool_kw"):  # pragma: no cover
        logger.warning(
            "the kubernetes client's connection pool is not where this version expects "
            "it: cluster calls are UNBOUNDED, and a silent apiserver will hang the caller"
        )
        return
    kw = pool.connection_pool_kw
    kw["timeout"] = urllib3.Timeout(connect=min(10, seconds), read=seconds)
    # The generated client passes timeout=None for an omitted _request_timeout.
    # In urllib3 this overrides the pool default and disables both timeouts.
    request = pool.request

    def bounded_request(*args, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = kw["timeout"]
        return request(*args, **kwargs)

    pool.request = bounded_request
    # Let the next worker tick retry a failed probe. Keep normal redirects
    # and pass HTTP errors (including Retry-After) back to the API client.
    kw.setdefault(
        "retries",
        urllib3.Retry(
            total=3, connect=0, read=0, other=0, status=0, respect_retry_after_header=False
        ),
    )
    # The pool reuses connections, so without keep-alives one connection whose
    # peer went away quietly stays "established" and is handed out again.
    # TCP_NODELAY is urllib3's own default, repeated because naming
    # socket_options replaces that default rather than adding to it.
    options = [
        (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
        (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    ]
    for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        option = getattr(socket, name, None)  # all three on Linux, not on macOS
        if option is not None:
            options.append((socket.IPPROTO_TCP, option, value))
    kw["socket_options"] = options


class ClientApi(K8sApi):
    """Reaches the cluster with the official Kubernetes Python client.

    The better transport for a containerized backend: with no kubeconfig it uses
    the pod's own ServiceAccount (`load_incluster_config`), so credentials are a
    scoped, auto-rotated token rather than a mounted admin file. Falls back to a
    kubeconfig (`k8s_kubeconfig` / `k8s_context`) when not running as a pod.

    The `kubernetes` import and the config load are BOTH lazy, so importing this
    module (and constructing the object) never needs the dependency or a cluster
    — only the first real call does. Typed responses are run through
    `sanitize_for_serialization`, so every method returns the same camelCase JSON
    dicts `kubectl -o json` produces and the driver already reads.

    REST calls use `k8s_call_timeout` for connect and read inactivity
    (`_bound_calls`).
    """

    def __init__(self, cluster: K8sClusterSettings | Any | None = None):
        self.cluster = as_cluster(cluster)
        self._core = None  # set on first use by _ensure()
        self._loading = threading.Lock()

    @property
    def _ns(self) -> str:
        return self.cluster.k8s_namespace

    def _cr(self) -> tuple[str, str, str]:
        """(group, version, plural) for the custom resource, from the cluster."""
        s = self.cluster
        return (s.k8s_cr_group, s.k8s_cr_version, s.k8s_cr_plural)

    def _resource_for_kind(self, kind: str) -> str:
        """The get()/delete() resource string for a manifest kind — so apply()'s
        conflict path can re-read what it just tried to create."""
        if kind == "Deployment":
            return "deployment"
        if kind == "Service":
            return "service"
        if kind == "Job":
            return "job"
        if kind == "Pod":
            return "pod"
        if kind == "ConfigMap":
            return "configmap"
        if kind == "StatefulSet":
            return "statefulset"
        if kind == "Secret":
            return "secret"
        if kind == "LLMService":
            return LLMSVC_RESOURCE
        return f"{self.cluster.k8s_cr_plural}.{self.cluster.k8s_cr_group}"

    def _ensure(self) -> None:
        # Threads share this object: one loads the client while the others
        # wait, and `_core` is set last, so a thread that sees it sees the rest.
        if self._core is not None:
            return
        with self._loading:
            if self._core is None:
                self._load()

    def _load(self) -> None:
        try:
            from kubernetes import client, config
            from kubernetes.client.rest import ApiException
        except ImportError as exc:  # pragma: no cover - dep is declared
            raise K8sUnavailable(
                "k8s_api_mode=client needs the 'kubernetes' package installed"
            ) from exc
        s = self.cluster
        # A Configuration per client, never the module-global default. The old
        # pattern (`load_kube_config()` then `ApiClient()`) writes the PROCESS
        # default, so loading a second cluster's kubeconfig silently re-pointed
        # the first client at it — the reason one worker could only serve one
        # cluster. `client_configuration=` keeps every cluster's client isolated.
        cfg = client.Configuration()
        if s.k8s_in_cluster:
            # Only when the backend itself is a pod INSIDE the GPU cluster.
            config.load_incluster_config(client_configuration=cfg)
        elif s.kubeconfig_content:
            # The normal path now: the scoped kubeconfig stored (encrypted) on
            # the cluster row, loaded straight from memory — never written to
            # disk for the client transport.
            config.load_kube_config_from_dict(
                yaml.safe_load(s.kubeconfig_content),
                context=s.k8s_context or None,
                client_configuration=cfg,
            )
        elif s.k8s_kubeconfig:
            # An env-named file, the pre-clusters default.
            config.load_kube_config(
                config_file=s.k8s_kubeconfig,
                context=s.k8s_context or None,
                client_configuration=cfg,
            )
        else:
            # Ambient kubeconfig (KUBECONFIG / ~/.kube/config) — dev convenience.
            config.load_kube_config(context=s.k8s_context or None, client_configuration=cfg)
        self._ApiException = ApiException
        self._cfg = cfg
        self._api_client = client.ApiClient(configuration=cfg)
        _bound_calls(self._api_client, s.k8s_call_timeout)
        self._apps = client.AppsV1Api(self._api_client)
        self._batch = client.BatchV1Api(self._api_client)
        self._custom = client.CustomObjectsApi(self._api_client)
        self._authz = client.AuthorizationV1Api(self._api_client)
        self._client_models = client
        self._core = client.CoreV1Api(self._api_client)

    def _sanitize(self, obj) -> dict:
        """Typed model -> the camelCase JSON dict the driver reads."""
        return self._api_client.sanitize_for_serialization(obj)

    def _writers(self, kind: str):
        """(create, replace) callables for a manifest kind."""
        if kind == "Deployment":
            return (
                lambda item: self._apps.create_namespaced_deployment(self._ns, item),
                lambda name, item: self._apps.replace_namespaced_deployment(name, self._ns, item),
            )
        if kind == "Service":
            return (
                lambda item: self._core.create_namespaced_service(self._ns, item),
                lambda name, item: self._core.replace_namespaced_service(name, self._ns, item),
            )
        if kind == "Job":
            return (
                lambda item: self._batch.create_namespaced_job(self._ns, item),
                lambda name, item: self._batch.replace_namespaced_job(name, self._ns, item),
            )
        if kind == "Pod":
            return (
                lambda item: self._core.create_namespaced_pod(self._ns, item),
                lambda name, item: self._core.replace_namespaced_pod(name, self._ns, item),
            )
        if kind == "ConfigMap":
            return (
                lambda item: self._core.create_namespaced_config_map(self._ns, item),
                lambda name, item: self._core.replace_namespaced_config_map(name, self._ns, item),
            )
        # A hosted agent's pod (app/workspaces/hosting.py).
        if kind == "StatefulSet":
            return (
                lambda item: self._apps.create_namespaced_stateful_set(self._ns, item),
                lambda name, item: self._apps.replace_namespaced_stateful_set(name, self._ns, item),
            )
        if kind == "Secret":
            return (
                lambda item: self._core.create_namespaced_secret(self._ns, item),
                lambda name, item: self._core.replace_namespaced_secret(name, self._ns, item),
            )
        g, v, plural = (
            (LLMSVC_GROUP, LLMSVC_VERSION, LLMSVC_PLURAL) if kind == "LLMService" else self._cr()
        )
        return (
            lambda item: self._custom.create_namespaced_custom_object(g, v, self._ns, plural, item),
            lambda name, item: self._custom.replace_namespaced_custom_object(
                g, v, self._ns, plural, name, item
            ),
        )

    def apply(self, manifest: dict | list[dict]) -> None:
        self._ensure()
        items = manifest if isinstance(manifest, list) else [manifest]
        for item in items:
            self._apply_one(item)

    def _apply_one(self, item: dict) -> None:
        kind = item.get("kind", "")
        name = (item.get("metadata") or {}).get("name")
        create, replace = self._writers(kind)
        spec = item.get("spec") or {}
        if spec.get("clusterIP") or spec.get("clusterIPs"):
            # A Service that names its address is an update of the one holding
            # it: created, the server refuses the address as taken (422) before
            # it would say the name exists (409), so replace it at once.
            current = self.get(self._resource_for_kind(kind), name)
            if current is not None:
                rv = (current.get("metadata") or {}).get("resourceVersion")
                item.setdefault("metadata", {})["resourceVersion"] = rv
                try:
                    replace(name, item)
                except self._ApiException as exc:
                    raise K8sError(f"client apply {kind}/{name} failed: {_why(exc)}") from exc
                return
        try:
            create(item)
        except self._ApiException as exc:
            # Already there (idempotent relaunch): carry the live resourceVersion
            # and replace, so apply is create-or-update like `kubectl apply`.
            if exc.status != 409:
                raise K8sError(f"client apply {kind}/{name} failed: {_why(exc)}") from exc
            current = self.get(self._resource_for_kind(kind), name)
            if current is not None:
                rv = (current.get("metadata") or {}).get("resourceVersion")
                item.setdefault("metadata", {})["resourceVersion"] = rv
            replace(name, item)

    def get(self, resource: str, name: str) -> dict | None:
        self._ensure()
        try:
            if resource == "deployment":
                return self._sanitize(self._apps.read_namespaced_deployment(name, self._ns))
            if resource == "service":
                return self._sanitize(self._core.read_namespaced_service(name, self._ns))
            if resource == "job":
                return self._sanitize(self._batch.read_namespaced_job(name, self._ns))
            if resource == "pod":
                return self._sanitize(self._core.read_namespaced_pod(name, self._ns))
            if resource == "configmap":
                return self._sanitize(self._core.read_namespaced_config_map(name, self._ns))
            if resource == "endpoints":
                return self._sanitize(self._core.read_namespaced_endpoints(name, self._ns))
            if resource == "statefulset":
                return self._sanitize(self._apps.read_namespaced_stateful_set(name, self._ns))
            if resource == "secret":
                found = self._sanitize(self._core.read_namespaced_secret(name, self._ns))
                return {k: v for k, v in found.items() if k not in ("data", "stringData")}
            if resource == LLMSVC_RESOURCE:
                return self._custom.get_namespaced_custom_object(
                    LLMSVC_GROUP, LLMSVC_VERSION, self._ns, LLMSVC_PLURAL, name
                )
            g, v, plural = self._cr()
            return self._custom.get_namespaced_custom_object(g, v, self._ns, plural, name)
        except self._ApiException as exc:
            if exc.status == 404:
                return None
            raise K8sError(f"client get {resource}/{name} failed: {exc.reason}") from exc

    def delete(self, resource: str, name: str) -> None:
        self._ensure()
        try:
            if resource == "deployment":
                self._apps.delete_namespaced_deployment(name, self._ns)
            elif resource == "service":
                self._core.delete_namespaced_service(name, self._ns)
            elif resource == "job":
                # Background propagation is not optional: deleting a Job without
                # it orphans the pod, which keeps running — and keeps holding
                # whatever it holds — while `get job` reports it gone.
                self._batch.delete_namespaced_job(
                    name, self._ns, propagation_policy="Background"
                )
            elif resource == "pod":
                self._core.delete_namespaced_pod(name, self._ns, grace_period_seconds=0)
            elif resource == "configmap":
                self._core.delete_namespaced_config_map(name, self._ns)
            elif resource == "statefulset":
                self._apps.delete_namespaced_stateful_set(
                    name, self._ns, propagation_policy="Background"
                )
            elif resource == "secret":
                self._core.delete_namespaced_secret(name, self._ns)
            elif resource == LLMSVC_RESOURCE:
                self._custom.delete_namespaced_custom_object(
                    LLMSVC_GROUP, LLMSVC_VERSION, self._ns, LLMSVC_PLURAL, name
                )
            else:
                g, v, plural = self._cr()
                self._custom.delete_namespaced_custom_object(g, v, self._ns, plural, name)
        except self._ApiException as exc:
            if exc.status == 404:
                return
            raise K8sError(f"client delete {resource}/{name} failed: {exc.reason}") from exc

    def list(self, resource: str, label_selector: str = "") -> list[dict]:
        self._ensure()
        kwargs = {"label_selector": label_selector} if label_selector else {}
        try:
            if resource == "pods":
                resp = self._core.list_namespaced_pod(self._ns, **kwargs)
            elif resource == "events":
                resp = self._core.list_namespaced_event(self._ns, **kwargs)
            elif resource == "service":
                resp = self._core.list_namespaced_service(self._ns, **kwargs)
            elif resource == "nodes":
                resp = self._core.list_node(**kwargs)
            elif resource == "networkpolicies":
                return self._custom.list_namespaced_custom_object(
                    "networking.k8s.io", "v1", self._ns, resource, **kwargs
                )["items"]
            elif resource == "resourcequotas":
                resp = self._core.list_namespaced_resource_quota(self._ns, **kwargs)
            elif resource == LLMSVC_RESOURCE:
                return list(
                    self._custom.list_namespaced_custom_object(
                        LLMSVC_GROUP, LLMSVC_VERSION, self._ns, LLMSVC_PLURAL, **kwargs
                    ).get("items")
                    or []
                )
            elif resource == HAMI_DEVICES:
                result = self._custom.list_cluster_custom_object(
                    "resource.hami.io", "v1alpha1", "gpudevices", **kwargs
                )
                return result["items"]
            elif "." in resource:
                # A custom resource, addressed as `<plural>.<group>` — how the
                # probe asks whether the operator's CRD exists on this cluster.
                plural, _, group = resource.partition(".")
                return list(
                    self._custom.list_namespaced_custom_object(
                        group, self.cluster.k8s_cr_version, self._ns, plural
                    ).get("items")
                    or []
                )
            else:
                raise K8sError(f"client list of '{resource}' is not supported")
        except self._ApiException as exc:
            if resource == HAMI_DEVICES and exc.status == 404:
                raise HamiInventoryMissing(exc.reason) from exc
            error = K8sForbidden if exc.status == 403 else K8sError
            raise error(f"client list {resource} failed: {exc.reason}") from exc
        return [self._sanitize(item) for item in resp.items]

    def list_cluster_pods(self) -> list[dict]:
        self._ensure()
        try:
            resp = self._core.list_pod_for_all_namespaces(field_selector=_UNFINISHED_PODS)
        except self._ApiException as exc:
            error = K8sForbidden if exc.status == 403 else K8sError
            raise error(f"client list pods in all namespaces failed: {exc.reason}") from exc
        return [self._sanitize(item) for item in resp.items]

    def can_i(self, verb: str, resource: str, group: str = "") -> bool | None:
        self._ensure()
        c = self._client_models
        review = c.V1SelfSubjectAccessReview(
            spec=c.V1SelfSubjectAccessReviewSpec(
                resource_attributes=c.V1ResourceAttributes(
                    namespace=self._ns, verb=verb, resource=resource, group=group
                )
            )
        )
        try:
            resp = self._authz.create_self_subject_access_review(review)
        except self._ApiException as exc:
            raise K8sError(f"client access review failed: {exc.reason}") from exc
        return bool(resp.status and resp.status.allowed)

    def exec(self, pod: str, container: str, command: list[str], timeout: int) -> tuple[int, str]:
        self._ensure()
        from kubernetes import client
        from kubernetes.stream import stream

        # A client of its own for every exec: stream() swaps the ApiClient's
        # request method for a websocket one while it runs and puts back what
        # it found. On the shared client two execs at once leave the websocket
        # one in place for good, and from then every call this process makes
        # (node reads, pod lists, logs) fails with "'NoneType' object has no
        # attribute 'decode'"; meanwhile other threads' calls fail too.
        api_client = client.ApiClient(configuration=self._cfg)
        # The exec's own deadline bounds the websocket; this bounds the HTTP
        # call that opens it, which is a plain pool call like any other.
        _bound_calls(api_client, self.cluster.k8s_call_timeout)
        try:
            core = client.CoreV1Api(api_client)
            return self._exec(core, stream, pod, container, command, timeout)
        finally:
            api_client.close()

    def _exec(
        self, core, stream, pod: str, container: str, command: list[str], timeout: int
    ) -> tuple[int, str]:
        try:
            resp = stream(
                core.connect_get_namespaced_pod_exec, pod, self._ns,
                container=container, command=command,
                stdout=True, stderr=True, stdin=False, tty=False, _preload_content=False,
            )
        except self._ApiException as exc:
            raise K8sError(f"exec in {pod}: {exc.reason}") from exc
        except AttributeError as exc:
            # The client loses a refused websocket's reason: the handshake
            # failed (403 when the account lacks `get` on pods/exec) and its
            # error handling then calls .decode() on a missing body.
            raise K8sError(
                f"exec in {pod}: the cluster refused the websocket (often a 403: the "
                "account needs get and create on pods/exec; rerun deploy/gpu-cluster.sh)"
            ) from exc
        out, err = [], []
        deadline = time.monotonic() + timeout
        while resp.is_open() and time.monotonic() < deadline:
            resp.update(timeout=1)
            if resp.peek_stdout():
                out.append(resp.read_stdout())
            if resp.peek_stderr():
                err.append(resp.read_stderr())
        timed_out = resp.is_open()
        resp.close()
        text = "".join(out) + "".join(err)
        if timed_out:
            return 124, text + f"\n(timed out after {timeout}s)"
        return int(resp.returncode or 0), text

    def logs(self, label_selector: str, tail: int = 200) -> str:
        self._ensure()
        try:
            pods = self._core.list_namespaced_pod(self._ns, label_selector=label_selector)
        except self._ApiException as exc:
            logger.warning("client list pods -l %s failed: %s", label_selector, exc.reason)
            return ""
        chunks = []
        for pod in pods.items:
            pod_name = pod.metadata.name
            spec = getattr(pod, "spec", None)
            containers = [c.name for c in ((spec and spec.containers) or [])]
            # One container reads as the pod; several (an engine beside a
            # sidecar, both engines of a colocated pd pod) each need naming,
            # or the API refuses the read outright.
            targets = containers if len(containers) > 1 else [None]
            restarts = {
                getattr(status, "name", ""): (status.restart_count or 0)
                for status in ((pod.status and pod.status.container_statuses) or [])
            }
            for container in targets:
                label = pod_name if container is None else f"{pod_name}/{container}"
                # A crash-looping engine's current container is a fresh restart
                # with an empty log; the crash itself is in the previous one.
                restarted = (
                    any(restarts.values()) if container is None else restarts.get(container, 0)
                )
                if restarted:
                    try:
                        before = self._read_log(pod_name, tail, previous=True, container=container)
                        # Gone already (the runtime keeps one previous
                        # container, and not for long): the kubelet answers
                        # with a sentence.
                        if before.strip() and "unable to retrieve container logs" not in before:
                            chunks.append(f"[{label}, before the restart]\n{before}")
                    except self._ApiException:
                        pass
                try:
                    text = self._read_log(pod_name, tail, container=container)
                except self._ApiException:
                    continue  # best-effort: a log we cannot read must not fail a run
                # A pod that printed nothing adds nothing: its name alone, saved
                # as the log, reads as a log with something wrong in it.
                if text.strip():
                    chunks.append(f"[{label}]\n{text}")
        return "\n".join(chunks).strip()

    def _read_log(
        self, pod_name: str, tail: int, previous: bool = False, container: str | None = None
    ) -> str:
        """A pod's log as text. Read raw and decoded here: the client's own
        deserialization hands back the repr of the bytes (b'...\\n...'), which
        is what every captured engine log looked like."""
        response = self._core.read_namespaced_pod_log(
            pod_name,
            self._ns,
            tail_lines=tail,
            previous=previous,
            _preload_content=False,
            **({"container": container} if container else {}),
        )
        data = getattr(response, "data", response)
        if isinstance(data, bytes):
            return data.decode("utf-8", errors="replace")
        return str(data or "")


# One transport per DB-bound cluster, so a worker serving several clusters does
# not rebuild a k8s client (and re-run credential loading) on every call. The
# default cluster is deliberately NOT cached: it is constructed from whatever
# Settings the caller holds, and construction is lazy, so caching it would let
# two different callers' settings collide.
_transports: dict[str, K8sApi] = {}


def get_k8s_api(cluster: K8sClusterSettings | Any | None = None) -> K8sApi:
    """The transport for one cluster. `unavailable` (the default) is the safe
    choice until a cluster is configured; `cluster` may be a DB
    `K8sClusterSettings`, the global `Settings`, or None (the default cluster)."""
    cfg = as_cluster(cluster)
    mode = cfg.k8s_api_mode
    if mode == "unavailable":
        return UnavailableK8sApi()
    if mode not in ("client", "kubectl"):
        raise K8sUnavailable(
            f"unknown k8s_api_mode '{mode}' (available: client, kubectl, unavailable)"
        )
    if cfg.is_default:
        return ClientApi(cfg) if mode == "client" else KubectlApi(cfg)
    key = f"{mode}:{cfg.cache_key}:{cfg.k8s_namespace}"
    hit = _transports.get(key)
    if hit is None:
        hit = ClientApi(cfg) if mode == "client" else KubectlApi(cfg)
        _transports[key] = hit
    return hit


def forget_transport(cluster_id: int | None = None) -> None:
    """Drop cached transports after a cluster edit, so the next call reloads the
    credential. `None` clears every DB-bound cluster's transport."""
    if cluster_id is None:
        _transports.clear()
        return
    prefix = f"cluster:{cluster_id}:"
    for key in [k for k in _transports if prefix in k]:
        _transports.pop(key, None)
