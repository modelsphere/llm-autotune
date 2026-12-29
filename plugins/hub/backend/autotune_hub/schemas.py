"""Wire shapes for the Baseline Hub.

A submission is the declared config (benchmark_config side); a measurement is
the frozen record (benchmark_report side). The split mirrors the tables — see
db/models.py BaselineSubmission/BaselineMeasurement for why they never join.
"""

from datetime import datetime
from typing import Any, Literal

from app.plugin_api import (
    ApiError,
    BFCLSweepPlan,
    check_launch_files,
    coerce_gpu_type,
    validate_image,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# The gate a new track starts from: what every track opened so far settled on
# (TTFT p50 within 8 s, at least 15 output tok/s per request). The admin can
# change it; a form that started elsewhere (60 s) produced boards nothing
# useful could fail.
DEFAULT_GATE = {"ttft_ms": 8000.0, "ttft_percentile": "p50", "min_request_output_tps": 15.0}
DEFAULT_RANKING_METRIC = "perf_guidellm_sweep.total_tpm_card_norm"
# One entry's whole run: both sweeps plus the full GPQA set take the better
# part of a day on a large model; see BaselineTrackCreate.max_run_minutes.
DEFAULT_RUN_MINUTES = 900


class BaselineSubmissionCreate(BaseModel):
    """Create a baseline submission.

    The engine config can be given as `engine_args` (one normalized snake_case
    dict — unknown flags are ordinary keys) or as a pasted `command`
    (`sglang serve …` / `vllm serve …` / a whole docker run line), parsed
    server-side. `engine_args` wins when both are present, so the editor can
    show a parsed preview and still let a field be hand-edited.
    """

    name: str = Field(min_length=1, max_length=128)
    served_model_name: str = Field(min_length=1, max_length=128)
    model_path: str = Field(min_length=1, max_length=255)
    engine: str
    image: str = Field(min_length=1, max_length=255)
    engine_args: dict[str, Any] = Field(default_factory=dict)
    command: str = ""
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_volumes: dict[str, str] = Field(default_factory=dict)

    @field_validator("extra_env", "extra_volumes", mode="before")
    @classmethod
    def _stringify_values(cls, v: Any) -> Any:
        # Env values arrive as whatever JSON the user wrote — `{"FLAG": 1}` is
        # a perfectly good env var, and pydantic v2 refuses int→str on its own.
        # Everything becomes a string here, exactly as the shell would see it.
        if isinstance(v, dict):
            return {str(key): "" if val is None else str(val) for key, val in v.items()}
        return v
    service_port: int = 28200
    precision: str = Field(default="", max_length=32)
    gpu_type: str = ""
    gpu_count: int = Field(default=1, ge=1)
    machine_count: int = Field(default=1, ge=1)
    share_machine: bool = False
    # Any LLMBench benchmark; "" = the platform default. The target metric is
    # data, not code: validated against the benchmark's modules at submit.
    # Redlines are NOT declared here — they live on the benchmark itself, and
    # the measurement records the benchmark's own thresholds and verdicts.
    benchmark_slug: str = ""
    target_metric: str = ""
    max_run_minutes: int = Field(default=150, ge=5, le=1440)
    notes: str = ""

    @field_validator("gpu_type")
    @classmethod
    def _canonical_gpu_type(cls, v: str) -> str:
        # Same vocabulary as a machine's gpu_type — a typo is a 422 at entry,
        # not a hardware ask no machine will ever match.
        return coerce_gpu_type(v)


class BaselineResubmit(BaseModel):
    """Overrides for a resubmission. Every field optional: whatever is not
    given carries over from the submission being evolved."""

    name: str | None = Field(default=None, max_length=128)
    expected_track_revision: str | None = Field(default=None, min_length=1, max_length=32)
    bfcl_sweep: BFCLSweepPlan | None = None
    is_baseline: bool | None = None
    model_path: str | None = None
    image: str | None = Field(default=None, max_length=255)
    engine: Literal["sglang", "vllm"] | None = None
    engine_args: dict[str, Any] | None = None
    command: str | None = None
    extra_env: dict[str, str] | None = None
    extra_volumes: dict[str, str] | None = None
    # A recipe entry changes by its recipe: a new document (variant, LLMService
    # or recipe YAML), or only `image` on the one it has.
    recipe_text: str | None = None

    @field_validator("extra_env", "extra_volumes", mode="before")
    @classmethod
    def _stringify_values(cls, v: Any) -> Any:
        if isinstance(v, dict):
            return {str(key): "" if val is None else str(val) for key, val in v.items()}
        return v
    service_port: int | None = None
    precision: str | None = None
    gpu_type: str | None = None
    gpu_count: int | None = Field(default=None, ge=1)
    machine_count: int | None = Field(default=None, ge=1)
    share_machine: bool | None = None
    benchmark_slug: str | None = None
    target_metric: str | None = None
    max_run_minutes: int | None = Field(default=None, ge=5, le=1440)
    notes: str | None = None

    @field_validator("gpu_type")
    @classmethod
    def _canonical_gpu_type(cls, v: str | None) -> str | None:
        return None if v is None else coerce_gpu_type(v)


class BaselineMeasurementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    submission_id: int
    campaign_id: int
    job_id: int | None = None
    run_id: int
    name: str
    version: int
    served_model_name: str
    engine: str
    image: str
    engine_args: dict[str, Any]
    precision: str
    gpu_type: str
    gpu_count: int
    machine_count: int
    machine_name: str
    benchmark_slug: str
    stage: str
    dataset_build_id: str
    target_metric: str
    bfcl_sweep: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any]
    score: float | None = None
    objective_value: float | None = None
    feasible: bool | None = None
    passed: bool
    # Per-module verdicts + the benchmark's own redline/display thresholds
    # evaluated against what was measured — redlines are the benchmark's, not
    # the submission's.
    module_reports: list[dict[str, Any]] = Field(default_factory=list)
    env_snapshot: dict[str, Any]
    recipe: dict[str, Any] = {}
    recipe_source: str = ""
    launch_command: str
    engine_version: str
    llmbench_submission_id: str
    measured_at: datetime | None = None
    track_id: int | None = None
    # The benchmark platform's own page for this submission, filled by the
    # router (not a column) — the raw numbers' provenance, one click away.
    llmbench_url: str = ""


class BaselineSubmissionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    served_model_name: str
    model_path: str
    engine: str
    image: str
    engine_args: dict[str, Any]
    extra_env: dict[str, str]
    extra_volumes: dict[str, str]
    recipe: dict[str, Any] = {}
    recipe_source: str = ""
    # The files it mounts, by path: {sha256, bytes} (the content is the
    # entry's; GET …/files/{path} is not needed to compare two entries).
    files: dict[str, Any] = {}
    config_hash: str = ""
    # The platform's shared config record of what it declares (/api/v1/configs).
    config_id: int | None = None
    # Where it came from: {"kind": "run", …} or {"kind": "tuning_agent", …}.
    source: dict[str, Any] = {}
    # What a reader of the board should know about it: a TuningAgent entry
    # tuned under another benchmark, or one whose image or files are not the
    # track reference's. Derived, never stored.
    warnings: list[str] = []
    service_port: int
    is_baseline: bool = False
    precision: str
    gpu_type: str
    gpu_count: int
    machine_count: int
    share_machine: bool
    benchmark_slug: str
    objective: dict[str, Any]
    bfcl_sweep: dict[str, Any] = Field(default_factory=dict)
    max_run_minutes: int
    status: str
    failure_class: str
    error: str
    campaign_id: int | None = None
    # The platform job measuring it (an entry from before jobs has a campaign).
    job_id: int | None = None
    machine_name: str
    # Why a QUEUED submission has not started, in plain words — empty while a
    # machine is ready and the next tick will place it. Derived, never stored.
    queued_reason: str = ""
    # Who the machine queue serves before a QUEUED submission, oldest first —
    # its place in line is len(queue_ahead) + 1. Derived, never stored.
    queue_ahead: list[str] = []
    track_id: int | None = None
    supersedes_id: int | None = None
    version: int
    created_by_name: str
    notes: str
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # Derived + live embeds, filled by the router (not columns).
    cards: int = 0
    track_slug: str = ""
    campaign_status: str = ""
    job_status: str = ""
    run_id: int | None = None
    run_status: str = ""
    latest_measurement: BaselineMeasurementOut | None = None


class BaselineSubmissionDetailOut(BaselineSubmissionOut):
    measurements: list[BaselineMeasurementOut] = Field(default_factory=list)


class BaselineLeaderboardRow(BaseModel):
    """One measured config in its partition. Rows only rank inside a partition
    — (gpu_type, gpu_count, benchmark_slug, target_metric) — because card-count
    normalization is not card-type normalization, and two benchmarks' numbers
    share no scale. `rank` is None for a row that cannot rank (nothing
    scoreable, or redlines crossed)."""

    measurement_id: int
    submission_id: int
    name: str
    version: int
    served_model_name: str
    engine: str
    engine_version: str = ""
    precision: str = ""
    gpu_type: str
    gpu_count: int
    benchmark_slug: str
    target_metric: str
    bfcl_sweep: dict[str, Any] = Field(default_factory=dict)
    value: float | None = None
    score: float | None = None
    feasible: bool | None = None
    passed: bool = False
    rank: int | None = None
    measured_at: datetime | None = None


# ---------------------------------------------------------------- tracks

_TRACK_ENGINES = ("sglang", "vllm")


def _stringified(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(key): "" if val is None else str(val) for key, val in v.items()}
    return v


class TrackImage(BaseModel):
    """One verified engine image. Exact reference — a mirror of the same build
    is its own entry, because a differently-hosted tag is not provably the
    same bytes."""

    engine: str
    image: str = Field(min_length=1, max_length=255)
    label: str = Field(default="", max_length=64)

    @field_validator("engine")
    @classmethod
    def _engine(cls, v: str) -> str:
        if v not in _TRACK_ENGINES:
            raise ValueError("engine must be sglang|vllm")
        return v

    _validate_image = field_validator("image")(validate_image)


class TrackGateIn(BaseModel):
    """The SLO every entry is held to. Two rules for now."""

    ttft_ms: float = Field(ge=0)
    ttft_percentile: Literal["mean", "p50", "p90", "p99"] = "p50"
    min_request_output_tps: float = Field(ge=0)


# A Hugging Face model id, `org/name`: what a track's model is known by, here
# and in the model catalog (its `source.hf`). The weights directory on the
# machines is named however the site likes; this is not read off it.
HF_MODEL_ID = r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$"


def is_hf_model_id(value: str) -> bool:
    import re

    return bool(re.match(HF_MODEL_ID, value or ""))


def _distinct_images(images: list[TrackImage] | None):
    seen = set()
    for entry in images or []:
        if entry.image in seen:
            raise ValueError(f"image listed twice: {entry.image}")
        seen.add(entry.image)
    return images


class TrackMetricPreview(BaseModel):
    """Exactly one source. A bound benchmark already owns its search parameters."""

    model_config = ConfigDict(extra="forbid")
    template: str = Field(default="", max_length=63)
    bind_benchmark_slug: str = Field(default="", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$")
    gate: TrackGateIn | None = None

    @model_validator(mode="after")
    def check_source(self):
        if bool(self.template.strip()) == bool(self.bind_benchmark_slug):
            raise ValueError("select one template or existing benchmark")
        if bool(self.template.strip()) != (self.gate is not None):
            raise ValueError("provide a search gate only for a template")
        return self


class TrackMetricRule(BaseModel):
    """A pure post-measurement rule. Search SLOs stay on the benchmark."""

    model_config = {"extra": "forbid", "allow_inf_nan": False}
    category: Literal["performance", "quality"]
    direction: Literal["maximize", "minimize"] | None = None
    min: float | None = Field(None, strict=True)
    max: float | None = Field(None, strict=True)
    display: bool = False

    @model_validator(mode="after")
    def valid_range(self):
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not exceed max")
        return self


class BaselineTrackCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    name: str = Field(min_length=1, max_length=128)
    # The Hugging Face model id (org/name). Fixed once the track exists.
    model_name: str = Field(min_length=3, max_length=128, pattern=HF_MODEL_ID)
    served_model_name: str = Field(min_length=1, max_length=128)
    model_path: str = Field(min_length=1, max_length=255)
    precision: str = Field(default="", max_length=32)
    gpu_type: str
    images: list[TrackImage] = Field(default_factory=list)
    _unique_images = field_validator("images")(_distinct_images)
    allow_custom_image: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def require_images_when_restricted(self):
        if not self.allow_custom_image and not self.images:
            raise ValueError("restricted tracks require at least one verified image")
        return self

    gate: TrackGateIn
    # The benchmark template to create from — or an existing benchmark slug
    # to bind read-only instead (the hand-made ones that predate tracks).
    # Empty = the template marked default in the Templates tab.
    template: str = Field(default="", max_length=63)
    bind_benchmark_slug: str = Field(default="", max_length=100)
    ranking_metric: str = Field(default=DEFAULT_RANKING_METRIC, max_length=128)
    metric_rules: dict[str, TrackMetricRule] = Field(default_factory=dict)
    # The external contest platform's leaderboard id. Set it and every entry
    # that PASSES the gate is forwarded there; leave it unset and the track
    # forwards nothing. Pushed onto the track's LLMBench benchmark, which is
    # where LLMBench decides forwarding from.
    contest_benchmark_id: int | None = Field(default=None, ge=1)
    # The platform's own cap on one entry's run, and the one that actually
    # decides: it bounds the sweep AND the quality suite together, so it has
    # to sit above what the benchmark's own backstops may consume. The
    # quality suite now runs all 198 GPQA questions four times over instead
    # of sampling 100 once — roughly eight times the work, about four times
    # the wall clock at 8 workers — so the three hours that sweep + a
    # 100-question GPQA took on an H100 becomes the better part of a day.
    max_run_minutes: int = Field(default=DEFAULT_RUN_MINUTES, ge=5, le=1440)
    cookbook_url: str = Field(default="", max_length=512)
    notes: str = ""
    # Candidates within one pool. A node restriction never changes the requested count.
    pool_id: int | None = Field(default=None, ge=1)
    pinned_node_ids: list[int] = Field(default_factory=list)

    @field_validator("gpu_type")
    @classmethod
    def _one_card_type(cls, v: str) -> str:
        canonical = coerce_gpu_type(v)
        if not canonical:
            raise ValueError("a track fixes one card type; pick one")
        return canonical


class TrackBoardColumn(BaseModel):
    """One metric shown as a board column, as `<module>.<metric>`."""

    key: str = Field(min_length=1, max_length=160)
    label: str = Field(default="", max_length=40)


class BaselineTrackUpdate(BaseModel):
    """Changes to an existing track. Reject obsolete or unrecognised placement keys."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    slug: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    # Only a track made before model names were Hugging Face ids takes one, once.
    model_name: str | None = Field(default=None, min_length=3, max_length=128,
                                   pattern=HF_MODEL_ID)
    served_model_name: str | None = Field(default=None, min_length=1, max_length=128)
    # Changing a weight path requires fresh evidence.
    model_path: str | None = Field(default=None, min_length=1, max_length=255)
    images: list[TrackImage] | None = None
    _unique_images = field_validator("images")(_distinct_images)
    allow_custom_image: bool | None = Field(default=None, strict=True)
    ranking_metric: str | None = Field(default=None, max_length=128)
    metric_rules: dict[str, TrackMetricRule] | None = None
    # 0 unbinds the track from its contest board (LLMBench's own sentinel);
    # None leaves the binding alone.
    contest_benchmark_id: int | None = Field(default=None, ge=0)
    max_run_minutes: int | None = Field(default=None, ge=5, le=1440)
    cookbook_url: str | None = Field(default=None, max_length=512)
    notes: str | None = None
    # 0 clears pool_id; None leaves it.
    pool_id: int | None = Field(default=None, ge=0)
    # [] clears node pin; None leaves it.
    pinned_node_ids: list[int] | None = None
    # [] is a real value here: it means "go back to the automatic columns".
    board_columns: list[TrackBoardColumn] | None = None


class TrackBenchmarkSet(BaseModel):
    """Point a track at a benchmark: a fresh one from a template, or one that
    already exists on LLMBench.

    `confirm` is the admin saying out loud that the rows already on the board
    were measured against something else — they keep their pages and stay
    visible, but they stop ranking. Re-binding the SAME benchmark needs no
    confirmation: that is how a drifted config hash is re-recorded.
    """

    mode: Literal["create", "bind"] = "create"
    template: str = Field(default="", max_length=64)
    bind_benchmark_slug: str = Field(default="", max_length=100)
    confirm: bool = False


class TrackGateSet(BaseModel):
    """Change the SLO every entry is held to, on a track that already has one.

    The previous benchmark stays sealed. Publishing a changed SLO creates
    a sibling definition and starts a new measurement batch. Old results
    remain readable in the original batch. Legacy clients confirm explicitly.
    """

    gate: TrackGateIn
    confirm: bool = False


class TrackLeader(BaseModel):
    submission_id: int
    measurement_id: int
    name: str
    version: int
    value: float | None = None
    gpu_count: int


class BaselineTrackOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    slug: str
    name: str
    status: str
    model_name: str
    # model_name when it is a Hugging Face id; "" for a track made before they
    # were, until an admin sets one. What a catalog export names as source.hf.
    hf_model_id: str = ""
    served_model_name: str
    model_path: str
    precision: str
    gpu_type: str
    pool_id: int | None = None
    pool_name: str = ""
    pinned_node_ids: list[int] = Field(default_factory=list)
    pinned_node_names: list[str] = Field(default_factory=list)
    images: list[dict[str, Any]]
    allow_custom_image: bool = False
    slo: dict[str, Any]
    template: str
    benchmark_slug: str
    benchmark_id: int | None = None
    benchmark_config_hash: str
    # Earlier hashes whose rows still compare with the current one.
    benchmark_config_hashes: list[str] = Field(default_factory=list)
    benchmark_locked: bool
    benchmark_managed: bool
    benchmark_error: str
    contest_benchmark_id: int | None = None
    contest_error: str = ""
    # {"<module>.<metric>": min} confirmed from the reference baseline, and
    # the confirmation itself (empty until an admin confirms one).
    quality_floors: dict[str, float] = Field(default_factory=dict)
    current_revision_id: str | None = None
    publication_no: int = 0
    write_sequence: int = 1
    measurement_batch: int = 0
    target_id: int | None = None
    target_revision: int | None = None
    benchmark_captured: bool = False
    measurement_only: bool = False
    metric_choices: list[dict[str, Any]] = Field(default_factory=list)
    grid_report_levels: dict[str, str] = Field(default_factory=dict)
    metric_displays: dict[str, dict[str, Any]] = Field(default_factory=dict)
    quality_sources: dict[str,Any] = Field(default_factory=dict)
    metric_keys: list[str] = Field(default_factory=list)
    metric_categories: dict[str, str] = Field(default_factory=dict)
    metric_rules: dict[str, TrackMetricRule] = Field(default_factory=dict)
    reference: dict[str, Any] = Field(default_factory=dict)
    ranking_metric: str
    board_columns: list[TrackBoardColumn] = Field(default_factory=list)
    max_run_minutes: int
    cookbook_url: str
    notes: str
    created_by: int | None = None
    created_at: datetime | None = None
    opened_at: datetime | None = None
    retired_at: datetime | None = None
    # Filled by the router (not columns).
    gate_text: str = ""
    entry_count: int = 0
    measured_count: int = 0
    leader: TrackLeader | None = None


class TrackQualityCell(BaseModel):
    """A non-throughput cell: either a module's verdict (`kind` "module", no
    value — did the quality suite pass) or one named metric with the gate it
    was held to. `ok` is the benchmark's own verdict, frozen at harvest."""

    kind: Literal["module", "metric"] = "metric"
    detail: str = ""
    key: str
    label: str
    module: str
    value: float | None = None
    min: float | None = None
    max: float | None = None
    ok: bool | None = None


class TrackScenario(BaseModel):
    schedule: Literal["closed", "timed"] | None = None
    window: Literal["full_run", "steady_state"] | None = None
    equivalent_tpm: float | None = None
    schedule_lag_p99_s: float | None = None
    fell_behind: bool | None = None
    generation_ttft_ms: float | None = None
    answer_ttft_ms: float | None = None
    key: str
    # Replay follows the configured concurrency or the trace timestamps.
    kind: Literal["sweep", "replay", "bfcl"] = "sweep"
    label: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    tpm_card_norm: float | None = None
    output_tpm_card_norm: float | None = None
    input_tpm_card_norm: float | None = None
    concurrency: float | None = None
    request_output_tps: float | None = None
    ttft_ms: float | None = None
    uptime: float | None = None
    meets_gate: bool | None = None
    passed: bool | None = None
    task_set: str | None = None
    levels: list[dict[str, Any]] = Field(default_factory=list)
    sweep_complete: bool | None = None
    sweep_canceled: bool | None = None
    sweep_points_completed: float | None = None
    sweep_points_planned: float | None = None
    sweep_stop_reason: str = ""
    case_concurrency: float | None = None
    accuracy: float | None = None
    passed_cases_per_hour: float | None = None
    total_tpm: float | None = None
    ttft_coverage: float | None = None
    input_usage_coverage: float | None = None
    output_usage_coverage: float | None = None
    cache_usage_coverage: float | None = None


class TrackBoardRow(BaseModel):
    judgement: dict[str, Any] = Field(default_factory=dict)
    comparison: dict[str, Any] = Field(default_factory=dict)
    """One measurement on its track's board. `rank` is None when the row
    cannot rank; `unranked_reason` says why in the words of the number."""

    measurement_id: int
    submission_id: int
    run_id: int = 0
    is_baseline: bool = False
    name: str
    version: int
    engine: str
    engine_version: str = ""
    image: str = ""
    precision: str = ""
    gpu_type: str
    gpu_count: int
    machine_name: str = ""
    submitted_by: str = ""
    benchmark_slug: str = ""
    benchmark_config_hash: str = ""
    # Measured under an older version of the track's benchmark — the board
    # hides these by default rather than showing a row nobody can compare.
    stale_benchmark: bool = False
    # The confirmed baseline the track's quality floors were taken from.
    is_reference: bool = False
    # Where the entry came from ({"kind": "tuning_agent", …} is TuningAgent's
    # mark), what its run ran (config_hash), and what a reader should know.
    source: dict[str, Any] = Field(default_factory=dict)
    config_hash: str = ""
    config_id: int | None = None
    warnings: list[str] = Field(default_factory=list)
    engine_args: dict[str, Any] = Field(default_factory=dict)
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_volumes: dict[str, str] = Field(default_factory=dict)
    launch_command: str = ""
    value: float | None = None
    score: float | None = None
    passed: bool = False
    feasible: bool | None = None
    rank: int | None = None
    unranked_reason: str = ""
    scenarios: list[TrackScenario] = Field(default_factory=list)
    quality: list[TrackQualityCell] = Field(default_factory=list)
    measured_at: datetime | None = None


class TrackPair(BaseModel):
    """The two entries a report and a catalog entry compare (see pair.py)."""

    baseline_run_id: int | None = None
    optimized_run_id: int | None = None
    baseline_why: str = ""
    optimized_why: str = ""


class WeightsNode(BaseModel):
    node: str
    present: bool | None = None
    detail: str = ""
    # How many of the cards a run asks for the node offers (k8s); None when
    # the machine did not say.
    cards: int | None = None


class NodeWeights(BaseModel):
    """Whether a machine holds the track's weights. `state`: present, absent,
    unknown (could not be told; entries may still go there), checking, or
    nocards (the weights are only on nodes that offer none of the cards a run
    asks for)."""

    node_id: int
    node: str
    state: str
    nodes: list[WeightsNode] = Field(default_factory=list)
    checked_at: datetime | None = None


class WeightsCheckIn(BaseModel):
    model_path: str = Field(min_length=1, max_length=255)
    gpu_type: str = Field(min_length=1)
    image: str = Field(default="", max_length=255)


class HubEntryInput(BaseModel):
    """The config-based v1 entry and preflight share one submission contract."""

    model_config = ConfigDict(extra="forbid", strict=True)
    config: str | int | dict[str, Any] | None = None
    from_entry: dict[str, Any] | None = Field(default=None, alias="from")
    expected_track_revision: str | None = Field(default=None, min_length=1, max_length=32)
    note: str | None = None
    annotations: dict[str, Any] | None = None
    bfcl_sweep: BFCLSweepPlan | None = None

    @model_validator(mode="before")
    @classmethod
    def _unsupported(cls, raw):
        if isinstance(raw, dict):
            for key in ("bfcl_concurrency_grid", "concurrency_grid", "extra_params", "machine"):
                if key in raw:
                    hint = ("the Hub chooses the machine from the track's available nodes"
                            if key == "machine" else "use bfcl_sweep with min, max and points")
                    raise ApiError(422, "not_supported", hint,
                                   [{"path": f"/{key}", "message": hint}])
        return raw

    @field_validator("config")
    @classmethod
    def _config_ref(cls, value):
        if isinstance(value, dict) and set(value) - {"id", "config_hash"}:
            raise ValueError("name a config by id or config_hash")
        return value

    @field_validator("from_entry")
    @classmethod
    def _previous(cls, value):
        if value is not None and (set(value) != {"entry"} or not str(value["entry"]).isdigit()):
            raise ValueError("from names an entry by id")
        return value


class TrackEntryPreflight(BaseModel):
    """What a preflight reads: the entry as it would be submitted (see
    TrackEntryCreate), its name optional."""

    model_config = {"extra": "allow"}


class BaselineTrackDetailOut(BaselineTrackOut):
    has_registered_machine: bool
    board: list[TrackBoardRow] = Field(default_factory=list)
    entries: list[BaselineSubmissionOut] = Field(default_factory=list)
    pair: TrackPair = Field(default_factory=TrackPair)
    weights: list[NodeWeights] = Field(default_factory=list)


class BenchmarkMetric(BaseModel):
    key: str
    role: str = ""
    min_val: float | None = None
    max_val: float | None = None


class BenchmarkModule(BaseModel):
    """One module run of the live benchmark, keyed exactly as its metrics are
    (`perf_guidellm_sweep`, `perf_guidellm_sweep#2`)."""

    key: str
    module_name: str
    order_index: int = 0
    weight: float = 0
    is_scenario: bool = False
    # How the scenario reads on the board ("50k + 1.5k", "replay"); "" when
    # the module is not a scenario.
    label: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    metrics: list[BenchmarkMetric] = Field(default_factory=list)


class TrackBenchmarkLive(BaseModel):
    """The benchmark as LLMBench holds it right now, next to what the track
    recorded — `drifted` when the config hash moved under us."""

    live: dict[str, Any] | None = None
    recorded_config_hash: str = ""
    drifted: bool = False
    url: str = ""
    # What a board column can be chosen from: the live benchmark's modules
    # and the metrics each declares.
    modules: list[BenchmarkModule] = Field(default_factory=list)


class TrackEntryCreate(BaseModel):
    """An entry: a name, the verified image, and the config — as a pasted
    command, as explicit dicts, or both (explicit wins, as everywhere in the
    hub). Everything the track fixes is not accepted here at all."""

    expected_track_revision: str | None = Field(default=None, min_length=1, max_length=32)
    bfcl_sweep: BFCLSweepPlan | None = None
    name: str = Field(min_length=1, max_length=128)
    # This is the track's out-of-the-box config: what the others are compared
    # with in reports and catalog exports.
    is_baseline: bool = False
    notes: str = ""
    image: str = Field(default="", max_length=255)
    engine: Literal["sglang", "vllm"] | None = None
    command: str = ""
    engine_args: dict[str, Any] = Field(default_factory=dict)
    extra_env: dict[str, str] = Field(default_factory=dict)
    extra_volumes: dict[str, str] = Field(default_factory=dict)
    # The config as a recipe instead: a model-catalog variant, an LLMService or
    # a recipe ({engine, chart, values}), as YAML. It runs and publishes as
    # given; the flags, env and volumes fields must then be left empty.
    recipe_text: str = ""
    # Where it came from, for the record, e.g. `kimi-k3/sglang-tp8-b300-baseline@1.0.5`.
    recipe_source: str = Field(default="", max_length=255)
    # Files the engine mounts, read only, by absolute path: {"/path": "<content>"}
    # (a tuned MoE kernel table, a chat template). With a recipe only.
    files: dict[str, str] = Field(default_factory=dict)
    service_port: int = Field(default=28200, ge=1024, le=65535)
    # How many machines the deployment spans. 1 = an ordinary single-node entry;
    # >1 = a gang placed on a node group of exactly this size (sglang only). The
    # declared `engine_args` still carry the WORLD size (tp×dp×pp), so the
    # per-machine card count is that world divided by this.
    machine_count: int = Field(default=1, ge=1)
    share_machine: bool = False
    # Only meaningful on a track bound to a contest board. Give a token and the
    # entry is forwarded there under YOUR contest account when it passes;
    # give none and it is measured and ranked here as usual, forwarded nowhere.
    # Omitted entirely = fall back to the token saved on your user page, which
    # is the whole point of saving one.
    contest_api_token: str = Field(default="", max_length=512)
    # Save the token above to your user page too, so the next entry needs none.
    remember_contest_token: bool = False
    # The name this entry is published under, on LLMBench and — where the track
    # names one — on the contest board. Blank = the one saved on your user page,
    # and failing that your username. Applies with or without a contest.
    contributor: str = Field(default="", max_length=255)
    remember_contributor: bool = False

    @field_validator("extra_env", "extra_volumes", mode="before")
    @classmethod
    def _stringify_values(cls, v: Any) -> Any:
        return _stringified(v)

    @field_validator("files")
    @classmethod
    def _files_fit(cls, files: dict[str, str]) -> dict[str, str]:
        check_launch_files(files)
        return files


class RunTrackOption(BaseModel):
    """An open track a measured run could be entered in: same weights, same
    card type. `image_verified` False means the track does not list the run's
    image yet; an admin entering it adds the image."""

    slug: str
    name: str
    image: str
    image_verified: bool


class RunTrackEntry(BaseModel):
    """Enter a run's exact config (image, engine args, env, volumes) in a track."""

    track: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    notes: str = ""


class TemplateLimit(BaseModel):
    """One limit a module holds an entry to (a redline): `min` or `max`."""

    metric: str
    min: float | None = None
    max: float | None = None


class TemplateBenchmark(BaseModel):
    name: str
    sample_cap: int | None = None  # 0 = the whole set


class TrackTemplateModule(BaseModel):
    """One test a template runs, as the new-track form shows it."""

    key: str  # the instance key its metrics are filed under
    module_name: str
    order_index: int = 0
    kind: str  # sweep | replay | quality | other
    takes_gate: bool = False
    limits: list[TemplateLimit] = Field(default_factory=list)
    # sweep
    input_tokens: int | None = None
    output_tokens: int | None = None
    search_mode: str | None = None  # auto (searches concurrency) | grid
    max_concurrency: int | None = None
    concurrencies: str = ""
    # replay
    schedule: Literal["closed", "timed"] | None = None
    dataset: str = ""
    concurrency: int | None = None
    max_samples: int | None = None
    # BFCL
    task_set: str = ""
    cases_per_category: int | None = None
    required_metrics: list[str] = Field(default_factory=list)
    # quality
    benchmarks: list[TemplateBenchmark] = Field(default_factory=list)
    # sweep: timeouts, sampling and search knobs (autotune_hub.templates.SWEEP_KNOBS);
    # a None value is left to LLMBench's default
    knobs: dict[str, Any] = Field(default_factory=dict)


class TrackTemplateOut(BaseModel):
    name: str
    title: str
    description: str = ""
    ranking_metric: str = DEFAULT_RANKING_METRIC
    takes_gate: bool = True
    modules: list[TrackTemplateModule] = Field(default_factory=list)
    default: bool = False
    # offered in the new-track form (off for one-off repair templates)
    listed: bool = True
    # why a saved template no longer parses (listed with ?all=true only)
    error: str = ""


class TrackTemplateFlags(BaseModel):
    """Whether a template is offered for new tracks, and whether it is the
    default. None = leave as is."""

    listed: bool | None = None
    default: bool | None = None


class TrackTemplateIn(TrackTemplateFlags):
    """A template as typed in the Templates tab: LLMBench export YAML."""

    yaml: str = Field(min_length=1, max_length=200_000)


class TrackTemplateCheck(BaseModel):
    """What a template would be, without saving it: its summary when it
    parses, the reason it cannot be saved when it does not, and anything
    worth a look that does not stop a save."""

    ok: bool
    error: str = ""
    warnings: list[str] = Field(default_factory=list)
    template: TrackTemplateOut | None = None


class TrackTemplateDetail(BaseModel):
    name: str
    yaml: str
    listed: bool = True
    default: bool = False
    template: TrackTemplateOut | None = None
    error: str = ""
    updated_at: datetime | None = None
    updated_by: str = ""
    # tracks created from this template (by name), retired ones included
    used_by: list[str] = Field(default_factory=list)


class TrackDefaultsOut(BaseModel):
    """What the new-track form starts from, so it never drifts from the
    defaults the API applies to a caller that leaves a field out."""

    template: str
    gate: TrackGateIn
    ranking_metric: str
    max_run_minutes: int


class TrackAdoptResult(BaseModel):
    submissions: int
    measurements: int


class TrackReferenceSet(BaseModel):
    """Confirm a measured entry and the exact evidence for its configuration.

    Select quality metrics to derive floors from the measured scores minus
    the percentage-point margin. Explicit floors override the derivation.
    Managed quality limits live on the Track. Preview reports which existing
    entries need a new judgement and records that cannot be compared.
    """

    measurement_id: int
    quality_metrics: list[str] | None = None
    preview_id: str | None = None
    margin_points: float = Field(5.0, ge=0, le=100)
    floors: dict[str, float] = Field(default_factory=dict)
    dry_run: bool = False


class TrackReferenceFloor(BaseModel):
    key: str
    score: float | None = None
    previous_min: float | None = None
    floor: float


class TrackReferenceDrop(BaseModel):
    measurement_id: int
    submission_id: int
    name: str
    version: int
    reason: str


class TrackReferencePlan(BaseModel):
    """What confirming would do — returned by a dry run, and alongside the
    track after a real one."""

    measurement_id: int
    preview_id: str | None = None
    impact: dict[str, Any] | None = None
    floors: list[TrackReferenceFloor]
    # Rows on the board today whose scores fall under the planned floors.
    drops: list[TrackReferenceDrop] = Field(default_factory=list)
    applied: list[str] = Field(default_factory=list)
    track: BaselineTrackOut | None = None


class TrackParamsSet(BaseModel):
    """Publish a sibling definition for changes to the module parameters.

    Managed measurement changes require a fresh batch. Only legacy definitions
    permit a documented comparable lineage. Edit SLO settings through the gate.
    """

    params: dict[str, Any]
    comparable: bool = False
    confirm: bool = False
    note: str = ""


class BenchmarkYamlOut(BaseModel):
    """A track's benchmark exactly as LLMBench exports it — the only view that
    carries module params, and so the only one the editor can load."""

    slug: str
    benchmark_id: int
    config_hash: str
    yaml: str


class ParamsRolloutTrackOut(BaseModel):
    impact: dict[str, Any] | None = None
    slug: str
    ok: bool
    # What changed (or would change) on THIS track, against its own current
    # values — the same param can be a no-op here and a move there.
    applied: list[str] = Field(default_factory=list)
    benchmark_config_hash: str = ""
    benchmark_config_hashes: list[str] = Field(default_factory=list)
    error: str = ""


class ParamRisk(BaseModel):
    """What one param change does to the claim that old and new rows compare:
    inert (not read here), cap (a time limit) or measures (changes what is
    measured). See autotune_hub.templates.classify_param."""

    key: str
    kind: Literal["inert", "cap", "measures"]
    why: str


class ParamsRolloutOut(BaseModel):
    # The diff itself, `{"<module key>.<param>": value}` — one change, however
    # many tracks it goes to.
    params: dict[str, Any]
    dry_run: bool
    risk: list[ParamRisk] = Field(default_factory=list)
    # Measured rows across the picked tracks: what stops ranking if the change
    # is applied as not comparable.
    measured_rows: int = 0
    tracks: list[ParamsRolloutTrackOut] = Field(default_factory=list)
    # The slug a real roll stopped at, if one failed. The tracks after it in
    # the order were not touched.
    stopped_at: str = ""


class ParamsRollout(BaseModel):
    """Apply one benchmark-params edit to one or more tracks.

    `base_yaml` is the document the editor loaded, `yaml` the edited one; the
    server diffs them and applies THAT to each track in `tracks`, in order.
    Diffing against the loaded document rather than against each target is
    what makes several tracks possible at all: every track's benchmark holds
    its own identity, its own gate and its own quality floors, so writing one
    track's document onto the others would stamp one track's rules over the
    rest. Only module params may differ — a redline, a weight or the slug is
    refused, naming the control that owns it.

    `comparable` is the same bargain as the single-track endpoint: true says
    this change sharpens the same measurement, so every target's old hash
    joins its lineage and no row stops ranking. False un-ranks the rows on
    every target, and needs `confirm` once any of them has measured rows.

    `dry_run` returns the diff and, per track, what it would move — without
    writing anything.
    """

    base_yaml: str
    yaml: str
    preview_ids: dict[str, str] | None = None
    # Slugs, applied in this order; a failure stops the roll where it stands.
    tracks: list[str] = Field(min_length=1)
    comparable: bool = False
    confirm: bool = False
    note: str = ""
    dry_run: bool = False


class TrackRedlinesSet(BaseModel):
    """Set quality floors on a managed Track and rejudge applicable evidence.

    Legacy native redlines are published on a separate benchmark definition.
    """

    floors: dict[str, float]


class TemplateSyncIn(BaseModel):
    # Empty = the template the track was created from.
    template: str = Field(default="", max_length=63)


class TemplateSyncOut(BaseModel):
    """The track's benchmark as loaded (`base_yaml`) and with the template's
    params written in (`yaml`) — exactly what the params editor applies, so a
    sync goes through the same preview, comparable/confirm choice and rollout
    as a hand edit."""

    template: str
    base_yaml: str
    yaml: str
    params: dict[str, Any]
    risk: list[ParamRisk] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class RecipeRuleIn(BaseModel):
    """A recipe rule as typed in the Recipe rules tab (see
    autotune_hub/recipe_rules.py)."""

    path: str = Field(min_length=1, max_length=255)
    match: Literal["equals", "present"] = "equals"
    value: str | int | float | bool | None = None
    topologies: list[Literal["single-node", "lws", "pd"]] = Field(default_factory=list)
    severity: Literal["block", "warn"] = "block"
    reason: str = Field(min_length=1, max_length=2000)
    enabled: bool = True


class RecipeRuleOut(RecipeRuleIn):
    model_config = ConfigDict(from_attributes=True)

    name: str
    reason: str = ""
    updated_at: datetime | None = None
    updated_by: str = ""
