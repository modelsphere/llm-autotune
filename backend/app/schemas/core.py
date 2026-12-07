from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.hardware import coerce_gpu_type

# -- auth ---------------------------------------------------------------------


class RegisterRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=6, max_length=128)


class UserCreate(RegisterRequest):
    role: str = "user"  # admin | user


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


def _stripped_or_blank(value: object) -> object:
    """Trim, so a whitespace-only value fails `min_length` instead of being
    saved as the empty string the DELETE endpoint exists to write."""
    return value.strip() if isinstance(value, str) else value


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    role: str
    created_at: datetime | None = None
    # The name this user's submissions are published under on the benchmark
    # platform. Not a secret — returned in full.
    contributor: str = ""


class ContributorSet(BaseModel):
    """Save the name your submissions are published under.

    Shown on the benchmark platform's submission list. A display name you own
    — the platform never treats it as an identity, and it is copied onto each
    submission when it is made, so changing it later never rewrites one
    already in flight.
    """

    contributor: str = Field(min_length=1, max_length=255)

    _strip = field_validator("contributor", mode="before")(lambda v: _stripped_or_blank(v))


class PasswordChange(BaseModel):
    # The current one is required even though the caller is already
    # authenticated: a token left behind on a shared machine should not be
    # enough to lock its owner out of their own account.
    current_password: str
    new_password: str = Field(min_length=6, max_length=128)


class UserRoleUpdate(BaseModel):
    role: str  # admin | user


# -- machines -----------------------------------------------------------------


class MachineCreate(BaseModel):
    name: str
    host: str
    ssh_user: str = "root"
    ssh_port: int = 22
    # None = read it from the machine. A machine that cannot be read needs it.
    gpu_count: int | None = Field(None, ge=1, le=64)
    gpu_type: str = ""
    notes: str = ""
    # "" = platform default (ssh_docker today). Set "k8s" for a machine that is
    # really a slice of the GPU cluster, reached through the k8s API rather than
    # ssh. The fleet is mixed during the migration, so it is set per machine.
    driver: str = ""
    # k8s only: which `clusters` row this slice lands in. None = the platform
    # default cluster (the AUTOTUNE_K8S_* env), which is what every machine
    # meant before clusters existed.
    cluster_id: int | None = None
    # k8s only: which nodes this slice's pods may land on, as "label=value"
    # pairs (e.g. "kubernetes.io/hostname=gpu-a100-1"). Empty = scheduler is free.
    node_selector: str = ""
    # Where the ENGINE reaches this box for inter-node traffic (dist-init /
    # NCCL), when that is not the same as `host` — `host` is the ssh target and
    # the address LLMBench is given. Empty = `host`. Only worth setting for a
    # box in a node group whose rail address differs from its management one.
    data_host: str = ""
    # NCCL_SOCKET_IFNAME, when the routable IP and the IB rail differ. Empty =
    # the engine/driver default. Usually set on the GROUP (as `nccl_env`), not
    # per machine; here for a member whose interface alone differs.
    nccl_ifname: str = ""

    @field_validator("gpu_type")
    @classmethod
    def _canonical_gpu_type(cls, v: str) -> str:
        # A controlled vocabulary, not free text: a typo'd card type is one no
        # baseline compares against. Legacy/product strings normalize; unknowns
        # 422. For k8s machines the cluster probe overrides this anyway.
        return coerce_gpu_type(v)

    @field_validator("name", "host", "node_selector", "data_host", "nccl_ifname")
    @classmethod
    def _trimmed(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _addressable(self) -> "MachineCreate":
        # A machine with no name cannot be pinned by a campaign or told apart
        # on Resources, and an ssh machine with no host is one the worker can
        # never reach. A k8s slice is reached through its cluster instead.
        if not self.name:
            raise ValueError("give the machine a name")
        if self.driver != "k8s" and not self.host:
            raise ValueError("an ssh machine needs the host to reach it at")
        return self


class MachineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    host: str
    ssh_user: str
    ssh_port: int
    gpu_count: int
    gpu_type: str
    driver: str
    cluster_id: int | None = None
    # Resolved from the clusters table for display; empty = the default cluster.
    cluster_name: str = ""
    # How runs on this machine are launched: the cluster's workload kind
    # (llmservice, deployment, custom) for a k8s machine, else ssh_docker.
    launch_kind: str = ""
    node_selector: str
    data_host: str = ""
    nccl_ifname: str = ""
    state: str
    notes: str
    # Cards currently held by live runs — how much of the machine is actually
    # in use, which `state` alone cannot say once runs share a machine.
    gpus_busy: int = 0
    # k8s: a pool of nodes (a GPU type, not one hostname), its node count, the
    # most cards one node takes, and the cards free cluster-wide right now
    # (None = unknown), as last read from the cluster.
    pool: bool = False
    node_count: int = 0
    node_gpu_max: int = 0
    gpu_free: int | None = None
    capacity_checked_at: datetime | None = None
    # Which node group this machine belongs to, and its rank in it (0 = master).
    # Empty / None = not grouped, which is the ordinary single-node machine.
    # Membership is a topology, not a reservation: a grouped machine is still
    # schedulable for single-node work (see the group endpoints).
    group: str = ""
    group_rank: int | None = None
    # The lease, so the UI can tell "ours for the night" from "ours but
    # leaving" — a distinction `state` cannot carry, since both are AVAILABLE.
    lease_state: str = "none"
    lease_holder: str = ""
    lease_note: str = ""
    leased_at: datetime | None = None
    lease_due_at: datetime | None = None
    lease_end_mode: str = ""
    lease_deadline_at: datetime | None = None
    lease_released_at: datetime | None = None


class MachineStateUpdate(BaseModel):
    state: str  # away | available


# -- node groups --------------------------------------------------------------
#
# A node group is the multi-node resource: leased machines the operator has
# declared can be deployed as one gang, with a master. It is deliberately NOT a
# lease and NOT a reservation — the machines stay in the single-node fleet, and
# a member is taken only while a gang is live on it.


class MachineGroupCreate(BaseModel):
    name: str
    # Member machine names, in RANK ORDER: index 0 is the master (rank 0), and
    # the rest are workers 1..N-1 in the order the driver launches them. Names
    # rather than ids on purpose — every other pin in the platform (a campaign's
    # `machine_names`, the lease API) speaks names, and the caller knows those.
    members: list[str] = Field(..., min_length=1)
    # "" = each member's own driver. Set it to reject a mixed group early; a
    # single deployment cannot span substrates.
    driver: str = ""
    # The interconnect's NCCL knobs (NCCL_SOCKET_IFNAME, NCCL_IB_HCA, …),
    # applied to every rank's container. One fact about one fabric.
    nccl_env: dict[str, str] = Field(default_factory=dict)
    # 0 = the platform picks a free rendezvous port per run on the master.
    dist_port: int = Field(0, ge=0, le=65535)
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_volumes: dict[str, str] = Field(default_factory=dict)
    notes: str = ""


class MachineGroupUpdate(BaseModel):
    """The same fields, all optional: a PATCH-shaped edit sent as a PUT so the
    form can save a subset without erasing the rest."""

    members: list[str] | None = None
    driver: str | None = None
    nccl_env: dict[str, str] | None = None
    dist_port: int | None = Field(None, ge=0, le=65535)
    extra_env: dict[str, str] | None = None
    extra_volumes: dict[str, str] | None = None
    notes: str | None = None


class MachineGroupMemberOut(BaseModel):
    name: str
    rank: int
    is_master: bool
    host: str
    data_host: str = ""
    gpu_count: int
    gpu_type: str
    driver: str
    # Whether this member is ours right now and usable, so the page can show a
    # group as ready-to-deploy or blocked without a second request per member.
    leased: bool
    state: str
    needs_attention: bool
    gpus_busy: int = 0
    # When this member's lease is promised back. Shown on the group because a
    # multi-node run is cut short by whichever member goes first.
    lease_due_at: datetime | None = None


class MachineGroupOut(BaseModel):
    id: int
    name: str
    driver: str
    # Which cluster the gang lives in; None = the platform-default cluster.
    cluster_id: int | None = None
    nccl_env: dict[str, Any]
    dist_port: int
    extra_env: dict[str, Any]
    extra_volumes: dict[str, Any]
    notes: str
    members: list[MachineGroupMemberOut]
    # Nodes the group deploys. Equal to `len(members)`; carried explicitly
    # because it is the number every form and validator actually reasons about.
    node_count: int
    # True when every member is leased, usable and cleared — i.e. the group
    # could be deployed right now. Advisory: the scheduler re-checks at launch.
    deployable: bool
    # One line per reason it is not deployable ("node-26 is not leased"), so the
    # page can say what to fix instead of just disabling a button.
    blockers: list[str] = []
    # Advisory and non-blocking: a member's lease expires soon, so a gang that
    # started now could be cut short when that member is handed back.
    warnings: list[str] = []
    created_at: datetime | None = None


# -- campaigns ----------------------------------------------------------------


def served_name_for(model_path: str) -> str:
    """The name the engine serves a model under when nobody chose one: the
    last part of its path, as model directories are usually named after the
    model. Only the platform and LLMBench ever send it, so it needs to be
    stable, not pretty."""
    return model_path.rstrip("/").rsplit("/", 1)[-1] or "model"


class CampaignCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    # With a recipe, engine and image are the recipe's and may be left empty.
    engine: str = ""  # sglang | vllm
    image: str = ""
    model_path: str
    # Empty = derived from the model path (served_name_for).
    served_model_name: str = ""
    search_space: dict[str, Any]
    # The configuration every run starts from (app/control/recipe): a recipe,
    # a model-catalog variant or an LLMService, read into a recipe at save.
    # The search space's keys then address it (a flag, env.<NAME>,
    # prefill./decode.<flag>, values.<path>). Empty = built from the fields.
    recipe: dict[str, Any] = Field(default_factory=dict)
    # The same as text (YAML, or a `docker run` command line). Not stored.
    recipe_text: str | None = None
    # The exact chart version every run renders. Empty = the recipe's own when
    # it names one exactly, else what the operator installs for the first run.
    chart_version: str = Field("", max_length=64)
    # The catalog variant the recipe was read from ("<model>/<variant>@<version>").
    recipe_source: str = Field("", max_length=255)
    # Files every run mounts into its engine, read only, by absolute path:
    # {"/path": "<content>"}. Part of the configuration the campaign starts
    # from, like its recipe. Only a driver that mounts files (the LLMService)
    # launches a campaign that has any.
    files: dict[str, str] = Field(default_factory=dict)

    @field_validator("files")
    @classmethod
    def _files_fit(cls, files: dict[str, str]) -> dict[str, str]:
        from app.schemas.policy import check_launch_files

        check_launch_files(files)
        return files

    objective: dict[str, Any] = Field(default_factory=dict)
    benchmark_slug: str = ""  # "" = platform default
    # The workload instead of a slug (app/evaluation/benchmark_spec.py):
    # AutoTune creates the matching benchmark on LLMBench and fills in
    # `benchmark_slug`. Same for the second stage. Not stored.
    benchmark_spec: dict[str, Any] | None = None
    verify_benchmark_spec: dict[str, Any] | None = None
    service_port: int = 28200  # avoid 30000-32767 (k8s NodePort range)
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_volumes: dict[str, str] = Field(default_factory=dict)  # host -> container[:ro]
    run_baseline_canary: bool = True
    # Several runs of this campaign may occupy one machine at once, each pinned
    # to its own cards. Off gives a run the whole machine.
    share_machine: bool = True
    machine_names: list[str] = Field(default_factory=list)  # empty = any machine
    # A node group each run deploys ACROSS, by name. Empty = single-node and
    # `machine_names` is the whole pin. Set = the group's members are the pin
    # and their count is the deployment width; the config's world size
    # (tp×dp×pp) must divide evenly across them. sglang only for now.
    node_group: str = ""
    # k8s only: the cluster nodes (hostnames) a run may land on, within its
    # machine's node selector. Empty = any node the machine matches. Use it
    # when a machine is a pool and the weights are on some of its nodes only.
    node_names: list[str] = Field(default_factory=list)
    # A one-off window. Leave both null and give `daily_start`/`daily_end`
    # instead for a campaign that repeats; the supervisor then writes these two
    # itself, one occurrence at a time.
    window_start: datetime | None = None
    window_end: datetime | None = None
    # The recurring window, as local clock times: "23:00" to "08:00" every
    # night in `schedule_timezone`, until `schedule_until`.
    daily_start: str = ""
    daily_end: str = ""
    schedule_timezone: str = ""
    schedule_until: datetime | None = None
    # A safety bound, not a plan: the window reserves what this campaign's
    # runs have actually taken (control/orchestrator/timing.py), never more
    # than this.
    max_run_minutes: int = 720
    # How long a started engine may take to load the model and answer
    # /v1/models before its run fails as ready_timeout.
    ready_timeout_minutes: int = Field(default=120, ge=5, le=1440)
    # The external search container for this campaign: when set, it decides
    # what to try and the platform stops enumerating the space itself
    # (docs/api/policy-contract.md). `policy_settings` is validated against
    # schemas.policy.PolicySettings at save.
    policy_id: int | None = None
    policy_settings: dict[str, Any] = Field(default_factory=dict)
    # Re-run the best N candidates before the campaign finishes, so a winner
    # is backed by more than one measurement. 0 = off.
    confirm_top_k: int = 0
    confirm_repeats: int = 3
    # The expensive second stage: after screening, re-measure the best N
    # against this benchmark and let that decide. Both fields, or neither.
    verify_benchmark_slug: str = ""
    verify_top_k: int = 0
    verify_objective: dict[str, Any] = Field(default_factory=dict)
    verify_max_run_minutes: int = 180
    # The LLMBench collection profile the replay stage measures against. Empty
    # = whatever the benchmark resolves at submit time, which is fine for a
    # campaign that finishes in one night and wrong for one that does not.
    dataset_profile: str = ""
    # A frozen LLMBench dataset the replay workload replays instead (set from
    # the workload; a frozen dataset never changes, so nothing is pinned).
    dataset_frozen: str = ""
    dataset_policy: str = "rebuild_at_start"
    # What enabled plugins keep about this campaign, keyed by plugin name
    # (docs/plugins.md): each plugin is handed its own part when the campaign
    # is created. Not a column; a key no enabled plugin takes is refused.
    extensions: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _derive_served_name(self) -> "CampaignCreate":
        if not self.served_model_name.strip():
            self.served_model_name = served_name_for(self.model_path)
        return self


class MachineWarningOut(BaseModel):
    """A row-only finding about a machine a run is pinned to: unavailable (not
    leased), expiring (lease ends before the run would), or expired (past due).
    Shown as a banner before launch, alongside the deeper ssh preflight."""

    machine: str  # "" for a fleet-wide finding (no pool pinned, nothing leased)
    status: str   # unavailable | expiring | expired
    detail: str


class ManagedByOut(BaseModel):
    """The plugin that runs a campaign for something of its own, what that
    is, and the page it belongs to (app/control/managed.py)."""

    plugin: str
    label: str = ""
    link: str = ""


class QueueOut(BaseModel):
    """A campaign's place in the machine queue while it waits to place a run."""

    # 1 = next for what it waits for.
    position: int
    # "cards" or "node_port" (the cluster's one fixed NodePort); "" when unknown.
    waiting_for: str = ""
    reason: str = ""
    # When it took its ticket: how long it has waited for this turn.
    since: datetime


class CampaignOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    owner_id: int
    # The owner's username, filled at read time: lists filter by it.
    owner_name: str = ""
    # Set when a plugin runs this campaign for something of its own; the
    # campaign list hides these unless asked (`?managed=`).
    managed_by: ManagedByOut | None = None
    name: str
    engine: str
    image: str
    model_path: str
    served_model_name: str
    search_space: dict[str, Any]
    recipe: dict[str, Any] = {}
    chart_version: str = ""
    recipe_source: str = ""
    # Files every run mounts into its engine ({path: content}).
    files: dict[str, str] = Field(default_factory=dict)
    objective: dict[str, Any]
    status: str
    benchmark_slug: str
    service_port: int
    extra_env: dict[str, Any]
    extra_volumes: dict[str, Any]
    run_baseline_canary: bool
    share_machine: bool
    machine_names: list[str]
    node_group: str = ""
    node_names: list[str] = Field(default_factory=list)
    window_start: datetime | None
    window_end: datetime | None
    daily_start: str
    daily_end: str
    schedule_timezone: str
    schedule_until: datetime | None
    override_until: datetime | None
    max_run_minutes: int
    ready_timeout_minutes: int
    policy_id: int | None
    policy_settings: dict[str, Any]
    # What the campaign's runs have taken so far (timing.summary), in minutes;
    # None until there is a run to learn from.
    learned_timing: dict[str, Any] = Field(default_factory=dict)
    confirm_top_k: int
    confirm_repeats: int
    verify_benchmark_slug: str
    verify_top_k: int
    verify_objective: dict[str, Any]
    verify_max_run_minutes: int
    dataset_profile: str
    dataset_frozen: str = ""
    dataset_policy: str
    # What the campaign is actually measuring against, once it has started:
    # the build id, its hash, and whether that was a fresh build or one it
    # adopted from a campaign already using it.
    dataset_build_id: str
    dataset_sha256: str
    dataset_policy_applied: str
    dataset_pinned_at: datetime | None
    # What the search space expands to, declared rather than planned: the
    # Candidate rows only exist once the campaign is active, so a
    # campaign that has not started yet has none and would otherwise read as
    # an empty sweep.
    candidate_count: int
    created_at: datetime
    # Row-only lease findings about this campaign's pinned machines, computed at
    # read time (never an ORM column). Empty when every pinned machine is leased
    # with enough runway.
    machine_warnings: list[MachineWarningOut] = Field(default_factory=list)
    # Set while it waits in the machine queue for a run to be placed.
    queue: QueueOut | None = None
    # What enabled plugins keep about this campaign, by plugin name; read at
    # read time from each plugin (never an ORM column).
    extensions: dict[str, dict[str, Any]] = Field(default_factory=dict)


class CampaignStatusUpdate(BaseModel):
    # scheduled hands control back to the clock; paused takes it away; done
    # closes a campaign that is not running. draft is not settable — a campaign
    # that has started is no longer a draft.
    status: str  # active | paused | scheduled | done


class CampaignScheduleUpdate(BaseModel):
    """Edit the clock without touching anything else about the campaign."""

    daily_start: str = ""
    daily_end: str = ""
    schedule_timezone: str = ""
    schedule_until: datetime | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None


# -- runs / results -----------------------------------------------------------


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    # A campaign's run has these; a job's run (a Hub entry, a workspace's
    # measurement) has job_id instead.
    campaign_id: int | None = None
    candidate_id: int | None = None
    job_id: int | None = None
    machine_id: int | None
    kind: str
    # "screen" (the cheap benchmark, every candidate) or "verify" (the
    # expensive one, the shortlist). Read off the run's candidate, so every
    # query that serializes this must eager-load it.
    stage: str
    status: str
    gpu_indices: list[int]
    service_port: int
    container_name: str
    endpoint_url: str
    launch_command: str
    llmbench_submission_id: str
    failure_class: str
    error: str
    # Set when a policy session drove this run (a launch or its validation), so
    # the UI can offer that session's container log alongside the run's.
    policy_session_id: int | None = None
    # A benchmark of a policy's launch: the engine run it measured, which holds
    # the launch (its command, its pod) the benchmark itself never had.
    launch_run_id: int | None = None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    # Set while the run is queued; it starts on its own once what it waits for
    # frees up: "cards", "node_port" (the cluster's one fixed NodePort) or
    # "image", and what the cluster or the queue last said about it.
    waiting_since: datetime | None = None
    waiting_for: str = ""
    waiting_reason: str = ""
    # The k8s node the run's pod landed on, once it did.
    node: str = ""
    # The campaign's name and its owner's username. Filled by the runs list,
    # which shows runs from every campaign; empty elsewhere.
    campaign_name: str = ""
    owner_name: str = ""


class RunDetailOut(RunOut):
    config: dict[str, Any]
    results: list["ResultOut"]
    # The engine's own command for this config, as it runs inside the image
    # with the weights at /model: what a serving deployment copies. Empty when
    # it cannot be rendered.
    serve_command: str = ""
    image: str = ""
    model_path: str = ""
    # What the run actually executed on (image digest, engine/torch/CUDA
    # versions, GPU model). Detail view only — it is provenance you go looking
    # for, not something to carry on every row of a list.
    env_snapshot: dict[str, Any] = Field(default_factory=dict)


class ResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    source: str
    passed: bool
    score: float | None
    metrics: dict[str, Any]
    # The campaign objective resolved against these metrics when they landed.
    objective_value: float | None = None
    feasible: bool = False
    breaches: list[str] = Field(default_factory=list)
    created_at: datetime
    # Every name the campaign's objectives use (target and redlines, both
    # stages) as this result reads it: a measure (`success_rate`,
    # `ttft_ms@p99`) resolved the way the run was judged, a raw key verbatim.
    # None = not reported. Filled by the run detail; empty elsewhere.
    named: dict[str, float | None] = Field(default_factory=dict)


class LeaderboardEntry(BaseModel):
    run_id: int
    config: dict[str, Any]
    score: float | None
    metrics: dict[str, Any]
    holds_redlines: bool = True
    breaches: list[str] = Field(default_factory=list)
    # "screen" or "verify". The two stages measure different things with
    # different benchmarks, so their scores share no scale — a reader that
    # merges them into one ordering is comparing tok/min against value/min.
    stage: str = "screen"
    # Which metric this entry's score IS, so a table can label its own column
    # rather than assume the campaign's screening target.
    target_metric: str = ""
    # False when the run replayed a different dataset build than the campaign
    # pinned. The measurement is real; it just cannot be ranked against the
    # others, so it sorts to the bottom and says why rather than disappearing.
    comparable: bool = True
    dataset_build_id: str = ""
    # This entry's score ÷ the same-stage production baseline measured this
    # campaign. Read with the objective's direction: on a maximize target > 1
    # beats production. None when no baseline ran this stage. Because the
    # baseline rides the same dataset each night, the ratio stays comparable
    # across nights even as absolute numbers drift — which is why the board
    # ranks on it whenever it exists.
    vs_baseline: float | None = None
    # Latency campaigns measure production twice per stage; the relative
    # difference between the measurements is the stage's noise. True when this
    # entry's gain over production is no larger than that: it may be luck, and
    # it is never promoted on its own. None when there is no noise reading.
    within_noise: bool | None = None
    noise: float | None = None
    # This row IS the production baseline, not a candidate.
    is_baseline: bool = False
    # The canonical GPU type this run landed on (e.g. "H100"), from the node it
    # actually ran on. Empty when the substrate could not say. A run on a
    # different card than the stage's baseline is not normalized against it —
    # per-card throughput is card-count normalized, not card-type normalized —
    # so it carries no vs_baseline and ranks below the same-chip entries.
    card_type: str = ""


class RedlineIn(BaseModel):
    metric: str
    op: str = "<="
    value: float


class ObjectiveCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    target_metric: str
    direction: str | None = None  # None -> inferred from the metric
    redlines: list[RedlineIn] = Field(default_factory=list)


class ObjectiveOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    owner_id: int | None
    name: str
    description: str
    target_metric: str
    direction: str
    redlines: list[dict[str, Any]]
    is_builtin: bool
    created_at: datetime
    updated_at: datetime


class SearchSpaceDraft(BaseModel):
    """A space being edited. Nameless on purpose: the editor asks what a space
    expands to on every keystroke, long before anyone has named it."""

    engine: str = "sglang"
    base: dict[str, Any] = Field(default_factory=dict)
    grid: dict[str, list[Any]] = Field(default_factory=dict)
    # Parameters swept together instead of crossed: each group is
    # {param: [values]}, columns of equal length, zipped row by row.
    tied: list[dict[str, list[Any]]] = Field(default_factory=list)
    # Parameters swept over an interval: {param: {"min", "max", "step"}}.
    # Serialized under "range" to match the search-space JSON the expander
    # reads; the column it lands in is `ranges`.
    range: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # {param: {gating_param: [values]}} — the parameter is dropped from a
    # candidate whose gating values do not match.
    conditions: dict[str, dict[str, Any]] = Field(default_factory=dict)


class SearchSpaceCreate(SearchSpaceDraft):
    name: str = Field(min_length=1, max_length=128)
    description: str = ""


class SearchSpaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    owner_id: int
    name: str
    engine: str
    description: str
    base: dict[str, Any]
    grid: dict[str, list[Any]]
    tied: list[dict[str, list[Any]]]
    range: dict[str, dict[str, Any]] = Field(
        default_factory=dict, validation_alias="ranges"
    )
    conditions: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Computed from the space itself, so the list, the editor and the platform
    # cannot disagree about how big a night this is.
    candidate_count: int
    created_at: datetime
    updated_at: datetime


class SearchSpacePreview(BaseModel):
    candidate_count: int
    invalid: list[dict[str, Any]]
    gpu_count_used: int
    sample: list[dict[str, Any]]
    # Mistakes in the space itself (a ragged tied group, a duplicated
    # parameter) — these block saving, unlike `invalid`.
    errors: list[str] = Field(default_factory=list)


class CandidateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    config: dict[str, Any]
    status: str
    validation_error: str
    cards: int = 0  # GPUs this config occupies (tp × dp × pp)
    # Production's config measured in this campaign, not a point of the search.
    is_baseline: bool = False


# -- baselines ----------------------------------------------------------------


class BaselineIn(BaseModel):
    """Create or update a production reference config — a whole LaunchConfig
    keyed by (served model, engine, card type).

    The config can be given field by field, or a raw production `command`
    (a whole `docker run …` line or a bare serve command) supplied and
    compiled server-side — the "paste what production runs" path. Explicit
    fields win over the paste.
    """

    served_model_name: str = Field(min_length=1, max_length=128)
    engine: str = "sglang"
    card_type: str = ""
    engine_args: dict[str, Any] = Field(default_factory=dict)
    image: str = ""
    model_path: str = ""
    service_port: int = 0
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_volumes: dict[str, str] = Field(default_factory=dict)
    weights_fingerprint: str = ""
    command: str = ""
    notes: str = ""

    @field_validator("card_type")
    @classmethod
    def _canonical_card_type(cls, v: str) -> str:
        # Same vocabulary as a machine's gpu_type: a baseline is keyed by it, so
        # "A100" and "A100-SXM4-80GB" must not be two different references.
        return coerce_gpu_type(v)


class BaselineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    served_model_name: str
    engine: str
    card_type: str
    engine_args: dict[str, Any]
    image: str = ""
    model_path: str = ""
    service_port: int = 0
    extra_env: dict[str, Any] = Field(default_factory=dict)
    extra_volumes: dict[str, Any] = Field(default_factory=dict)
    weights_fingerprint: str = ""
    # GPUs the config occupies, derived the same way a candidate's are.
    cards: int = 0
    source: str
    notes: str
    created_at: datetime
    updated_at: datetime | None = None


