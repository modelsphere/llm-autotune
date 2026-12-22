"""Request/response shapes for the `clusters` table.

The kubeconfig goes IN as plaintext (`kubeconfig`), is encrypted at rest, and
never comes back OUT: `ClusterOut` carries `has_kubeconfig` instead, so a
credential cannot leak through a list endpoint or the UI.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.control.launch.pod_keys import normalize_pod_keys

ApiMode = Literal["client", "kubectl", "unavailable"]
# "deployment" and "custom" are deprecated: kept running, no new features.
WorkloadKind = Literal["llmservice", "deployment", "custom"]
EndpointMode = Literal["dns", "nodeport"]


class ClusterIn(BaseModel):
    """Create or edit a cluster. On edit, an empty `kubeconfig` keeps the stored
    one rather than erasing it — the form never has the plaintext to re-send."""

    name: str = Field(..., min_length=1, max_length=64)
    notes: str = ""
    api_mode: ApiMode = "client"
    # The scoped kubeconfig YAML. Stored encrypted; "" on edit = keep existing.
    kubeconfig: str = ""
    context: str = ""
    # Where engine pods run. Empty = the namespace the kubeconfig's context
    # names, which is how deploy/gpu-cluster.sh writes it.
    namespace: str = ""
    workload_kind: WorkloadKind = "llmservice"
    chart_repo: str = Field("", max_length=512)
    chart_credentials_secret: str = Field("", max_length=253)
    endpoint: EndpointMode = "dns"
    image_mirror: str = Field("", max_length=255)
    weights_probe_image: str = Field("", max_length=255)
    site_values: str = ""
    scheduler_name: str = Field("", max_length=253)
    gpu_request_resource: str = Field("", max_length=253)
    # "key=value" per line (or comma-separated): on every engine pod.
    pod_labels: str = ""
    pod_annotations: str = ""
    node_host: str = ""
    gpu_resource: str = "nvidia.com/gpu"
    gpu_product_label: str = Field(default="nvidia.com/gpu.product", min_length=1, max_length=253)
    runtime_class: str = "nvidia"
    tolerate_gpu_taint: bool = True
    tolerations: str = ""
    image_pull_secrets: str = ""
    model_pvc: str = ""
    model_pvc_root: str = ""
    shm_size_mb: int = Field(2048, ge=0, le=1_048_576)
    node_selector: str = ""
    # Where a delegated policy pod runs; empty = the install's setting.
    policy_node_selector: str = Field("", max_length=512)
    service_nodeport: int = Field(0, ge=0, le=65535)
    run_ttl_seconds: int = Field(0, ge=0)
    in_cluster: bool = False
    cr_group: str = "tuning.modelsphere.dev"
    cr_version: str = "v1alpha1"
    cr_kind: str = "TuningRun"
    cr_plural: str = "tuningruns"
    cr_pod_label: str = "tuning.modelsphere.dev/run"
    engine_cpu_request: str = ""
    engine_memory_request: str = ""
    engine_cpu_limit: str = ""
    engine_memory_limit: str = ""

    @field_validator("name")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v.strip()

    @field_validator("namespace", "weights_probe_image")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("pod_labels")
    @classmethod
    def _pod_labels(cls, v: str) -> str:
        return normalize_pod_keys(v, labels=True)

    @field_validator("pod_annotations")
    @classmethod
    def _pod_annotations(cls, v: str) -> str:
        return normalize_pod_keys(v, labels=False)

    @field_validator("chart_repo")
    @classmethod
    def _chart_repo(cls, v: str) -> str:
        # llm-operator refuses an LLMService whose chart comes from anywhere
        # else, so every run would fail at launch.
        v = v.strip()
        if v and not v.startswith(("https://", "oci://")):
            raise ValueError("must start with https:// or oci:// (llm-operator accepts no other)")
        return v


class LocalityIn(BaseModel):
    """A kubeconfig not saved yet, to tell where its cluster is."""

    kubeconfig: str = ""
    context: str = ""
    in_cluster: bool = False


class LocalityOut(BaseModel):
    # True: the cluster AutoTune runs in; False: another one; None: unknown.
    same_cluster: bool | None


class MachineScope(BaseModel):
    """A product pool or one of its nodes. Require the selector the admin saw."""

    current_selector: str
    product: str = Field(min_length=1)
    hostname: str | None = Field(None, min_length=1)


class RegisterNodes(BaseModel):
    """GPU nodes of a cluster to register as machines, by hostname label."""

    nodes: list[str] = Field(..., min_length=1)


class RegisterPools(BaseModel):
    """Accelerator products of a cluster (its configured product label) to register
    as node pools: one machine per product, spanning every node that has it."""

    products: list[str] = Field(default_factory=list)
    # With no node access: one pool for the whole namespace, sized by its GPU
    # quota, instead of one per product.
    namespace: bool = False


class ClusterOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    notes: str
    api_mode: str
    has_kubeconfig: bool = False
    context: str
    namespace: str
    workload_kind: str
    chart_repo: str = ""
    chart_credentials_secret: str = ""
    endpoint: str = "dns"
    image_mirror: str = ""
    weights_probe_image: str = ""
    site_values: str = ""
    scheduler_name: str = ""
    gpu_request_resource: str = ""
    pod_labels: str = ""
    pod_annotations: str = ""
    node_host: str
    gpu_resource: str
    gpu_product_label: str
    runtime_class: str
    tolerate_gpu_taint: bool
    tolerations: str
    image_pull_secrets: str
    model_pvc: str
    model_pvc_root: str
    shm_size_mb: int
    node_selector: str
    policy_node_selector: str = ""
    service_nodeport: int
    run_ttl_seconds: int
    in_cluster: bool
    cr_group: str
    cr_version: str
    cr_kind: str
    cr_plural: str
    cr_pod_label: str
    engine_cpu_request: str
    engine_memory_request: str
    engine_cpu_limit: str
    engine_memory_limit: str
    last_probe: dict[str, Any] = {}
    last_probe_at: datetime | None = None
    created_at: datetime | None = None
    # How many machines name this cluster — the UI's "in use" signal, and what
    # makes a delete worth refusing.
    machine_count: int = 0
    # Whether this is the cluster AutoTune itself runs in (locality.py), which
    # decides whether a run's Service name resolves. None = cannot tell.
    same_cluster: bool | None = None
