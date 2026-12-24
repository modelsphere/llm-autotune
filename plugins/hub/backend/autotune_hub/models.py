"""The Baseline Hub's tables: tracks, submissions, the measurements they
produce, and each user's contest token.

All on the Hub's own metadata (`HubBase`), recorded in `alembic_version_hub`;
never on the platform's. A table here points at a platform table only by its
primary key, and the platform's tables never point here.
"""

from copy import deepcopy
from datetime import datetime
from enum import StrEnum
from typing import Any

from app.plugin_api import JsonType as JsonCol
from app.plugin_api import Node, User
from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, attributes, mapped_column, relationship


class HubBase(DeclarativeBase):
    pass


class BaselineSubmissionStatus(StrEnum):
    """One submitted config's trip through the Baseline Hub.

        QUEUED   accepted; waiting for a machine of the asked-for hardware
        RUNNING  a hidden 1-config campaign is measuring it
        MEASURED the measurement row is written; terminal
        FAILED   no measurement could be produced; terminal, reason recorded
        ABORTED  a human stopped it; terminal

    MEASURED refers to the measurement row, not the submission mutating: the
    submission stays the declared config, the measurement is the frozen record.
    """

    QUEUED = "queued"
    RUNNING = "running"
    MEASURED = "measured"
    FAILED = "failed"
    ABORTED = "aborted"


TERMINAL_SUBMISSION_STATES = {
    BaselineSubmissionStatus.MEASURED,
    BaselineSubmissionStatus.FAILED,
    BaselineSubmissionStatus.ABORTED,
}


class BaselineSubmission(HubBase):
    """A declared baseline config: what to run, on what hardware, measured how.

    The engine config is ONE normalized dict (`engine_args`), the same
    snake_case vocabulary campaigns and candidates use — parsed from a pasted
    `sglang serve`/`vllm serve` command or entered field by field. Flags the
    platform has never heard of ride along as ordinary keys: the renderer
    (engines/base.py:render_args) turns any key back into `--flag-name`, so a
    brand-new engine flag needs no schema change here to launch.

    Submissions are versioned, not edited: a resubmission clones the row with
    `supersedes_id` pointing back, so a measurement's provenance never shifts
    under it.
    """

    __tablename__ = "baseline_submissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))

    # -- model ----------------------------------------------------------------
    served_model_name: Mapped[str] = mapped_column(String(128), index=True)
    model_path: Mapped[str] = mapped_column(String(255))

    # -- engine config --------------------------------------------------------
    engine: Mapped[str] = mapped_column(String(16))  # sglang | vllm
    image: Mapped[str] = mapped_column(String(255))
    engine_args: Mapped[dict] = mapped_column(JsonCol, default=dict)
    extra_env: Mapped[dict] = mapped_column(JsonCol, default=dict)
    extra_volumes: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # The entry as a recipe (a catalog variant's chart, image and values),
    # when it was entered as one: then it is what runs and what a catalog
    # export publishes, unchanged, and the flat fields above are read off it
    # for the board. Empty for an entry made of flags, env and volumes.
    recipe: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # Where the recipe came from, e.g. `kimi-k3/sglang-tp8-b300-baseline@1.0.5`.
    recipe_source: Mapped[str] = mapped_column(String(255), default="")
    # Files the engine mounts, read only, by absolute path ({path: content}):
    # part of the config, like the recipe. A recipe entry only.
    files: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # The config's identity as AutoTune computes it: the recipe and the files
    # (config_hash). Empty for an entry of flags.
    config_hash: Mapped[str] = mapped_column(String(80), default="")
    # The platform's shared config record for what the entry declares
    # (app/ledger): a loose id, like the provenance below.
    config_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # Where the entry came from, when not typed in: {"kind": "run", "run_id"}
    # for a measured run entered as it ran; {"kind": "tuning_agent",
    # "workspace", "result_id", "benchmark_hash", ...} for a TuningAgent
    # result. What the board marks and warns by.
    source: Mapped[dict] = mapped_column(JsonCol, default=dict)
    service_port: Mapped[int] = mapped_column(Integer, default=28200)
    # Declared dtype/quantization facet (fp8, awq-int4, ...). Informational —
    # the truth is in engine_args — but it is what a leaderboard reader wants
    # on one axis without parsing flags.
    precision: Mapped[str] = mapped_column(String(32), default="")

    # -- hardware ask ---------------------------------------------------------
    # gpu_count must equal what the config occupies (cards_used: tp×dp×pp) —
    # enforced at submit so "8xA100" is a promise the launch actually keeps.
    gpu_type: Mapped[str] = mapped_column(String(64), default="")
    gpu_count: Mapped[int] = mapped_column(Integer, default=1)
    machine_count: Mapped[int] = mapped_column(Integer, default=1)
    # Whole machine by default: a baseline number people trust was not measured
    # next to a co-tenant fighting for host bandwidth.
    share_machine: Mapped[bool] = mapped_column(Boolean, default=False)

    # -- benchmark ------------------------------------------------------------
    # Any LLMBench benchmark; its modules vary and the Hub never assumes any.
    # "" = the platform default. The objective carries the ranking metric
    # (resolved at submit) so the existing pipeline scores the result.
    benchmark_slug: Mapped[str] = mapped_column(String(100), default="")
    objective: Mapped[dict] = mapped_column(JsonCol, default=dict)
    benchmark_pin: Mapped[dict | None] = mapped_column(JsonCol, nullable=True)
    bfcl_sweep: Mapped[dict] = mapped_column(JsonCol, default=dict)
    max_run_minutes: Mapped[int] = mapped_column(Integer, default=150)

    # -- lifecycle ------------------------------------------------------------
    status: Mapped[str] = mapped_column(
        String(16), default=BaselineSubmissionStatus.QUEUED.value, index=True
    )
    # A running submission's abort lands here; the worker enacts it (pulls the
    # hidden campaign's window shut) rather than the API touching machines.
    abort_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    failure_class: Mapped[str] = mapped_column(String(64), default="")
    error: Mapped[str] = mapped_column(Text, default="")

    # -- provenance (loose on purpose — see module comment) -------------------
    # The hidden campaign that measured it, for an entry measured before jobs.
    campaign_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The platform job measuring it now (app jobs table, loose).
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    machine_name: Mapped[str] = mapped_column(String(64), default="")
    # Times the entry went back to the queue because its run could not be
    # placed where the weights were last seen (controller._requeue_unplaceable).
    placement_retries: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The track this entry competes in (BaselineTrack.id, loose int). None for
    # a free-form submission — the admin-only path that predates tracks.
    track_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    # -- contest attribution --------------------------------------------------
    # Who this entry is published as, wherever it is published: LLMBench shows
    # it on its own submission list, and a contest-bound track forwards it to
    # the board. Deliberately NOT created_by_name — that is provenance (and is
    # "key:<name>" for an API-key caller, which has no business on a public
    # leaderboard). This is a display name the submitter chose. Empty = fall
    # back to created_by_name, because an empty contributor makes LLMBench skip
    # forwarding altogether.
    contributor: Mapped[str] = mapped_column(String(255), default="")
    # The submitter's contest API token, encrypted, copied here at submit time
    # rather than read from the user later: it is what THIS entry was submitted
    # with, and a user who changes or clears their saved token must not
    # retroactively change how an entry already in flight is forwarded. Empty =
    # this entry is never forwarded, whatever its track says.
    contest_api_token_enc: Mapped[str] = mapped_column(Text, default="")

    # The entrant says this is the track's out-of-the-box config: what reports
    # and catalog exports compare the other entries with (see pair.py).
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)

    # -- lineage / attribution ------------------------------------------------
    supersedes_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_name: Mapped[str] = mapped_column(String(64), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BaselineMeasurement(HubBase):
    """One config→performance record, frozen at measurement time.

    Fully denormalized — the config is COPIED off the submission, not joined
    to it — for two reasons. Separability: this row must answer "what ran, on
    what, how fast" with zero joins, so the table can leave for a standalone
    service. Immutability: submissions evolve (resubmit → v2); what was
    measured must not shift meaning when its lineage moves on.

    Two fields are the *measured* truth rather than a copy of the declaration:
    `env_snapshot` (image digest, engine/torch/CUDA read off the live
    container — a tag is mutable, the digest is not) and `launch_command` (the
    exact command, kept here so reproduction survives the runs table).

    `metrics` is the full flattened `<module>.<metric>` dict exactly as the
    benchmark reported it — module-agnostic, standardized at read time, never
    trimmed to whichever metric happened to be the target.
    """

    __tablename__ = "baseline_measurements"

    id: Mapped[int] = mapped_column(primary_key=True)

    # -- provenance (loose ints) ----------------------------------------------
    submission_id: Mapped[int] = mapped_column(Integer, index=True)
    campaign_id: Mapped[int] = mapped_column(Integer, default=0)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    run_id: Mapped[int] = mapped_column(Integer, default=0)
    track_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    # -- config copy ----------------------------------------------------------
    name: Mapped[str] = mapped_column(String(128), default="")
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    served_model_name: Mapped[str] = mapped_column(String(128), index=True)
    model_path: Mapped[str] = mapped_column(String(255), default="")
    engine: Mapped[str] = mapped_column(String(16), default="")
    image: Mapped[str] = mapped_column(String(255), default="")
    engine_args: Mapped[dict] = mapped_column(JsonCol, default=dict)
    extra_env: Mapped[dict] = mapped_column(JsonCol, default=dict)
    extra_volumes: Mapped[dict] = mapped_column(JsonCol, default=dict)
    recipe: Mapped[dict] = mapped_column(JsonCol, default=dict)
    recipe_source: Mapped[str] = mapped_column(String(255), default="")
    files: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # What the run ran, as AutoTune hashes it (its recipe with the run's image,
    # and its files): measured truth, like env_snapshot, not a copy.
    config_hash: Mapped[str] = mapped_column(String(80), default="")
    # The shared config record of what the run ran (app/ledger), loose.
    config_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    source: Mapped[dict] = mapped_column(JsonCol, default=dict)
    precision: Mapped[str] = mapped_column(String(32), default="")
    gpu_type: Mapped[str] = mapped_column(String(64), default="")
    gpu_count: Mapped[int] = mapped_column(Integer, default=1)
    machine_count: Mapped[int] = mapped_column(Integer, default=1)
    machine_name: Mapped[str] = mapped_column(String(64), default="")

    # -- what was measured ----------------------------------------------------
    benchmark_slug: Mapped[str] = mapped_column(String(100), default="")
    # WHICH VERSION of that benchmark, as LLMBench stamped it on the
    # submission. A benchmark edited in place keeps its slug, so the slug
    # alone cannot tell two measurements apart; this can. Empty on rows
    # harvested before the column existed.
    benchmark_config_hash: Mapped[str] = mapped_column(String(16), default="")
    # "screen" today; a staged verify becomes a second row, not a migration.
    stage: Mapped[str] = mapped_column(String(16), default="screen")
    dataset_build_id: Mapped[str] = mapped_column(String(64), default="")
    target_metric: Mapped[str] = mapped_column(String(128), default="")
    bfcl_sweep: Mapped[dict] = mapped_column(JsonCol, default=dict)

    # -- results --------------------------------------------------------------
    metrics: Mapped[dict] = mapped_column(JsonCol, default=dict)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    objective_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    feasible: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Per-module verdicts and the benchmark's OWN redline/display thresholds,
    # evaluated against what was measured (evaluation.llmbench.module_reports).
    # The redlines live on the benchmark, not on the submission — this is the
    # record of which limits applied and whether they held.
    module_reports: Mapped[list] = mapped_column(JsonCol, default=list)

    # -- reproducibility ------------------------------------------------------
    env_snapshot: Mapped[dict] = mapped_column(JsonCol, default=dict)
    launch_command: Mapped[str] = mapped_column(Text, default="")
    engine_version: Mapped[str] = mapped_column(String(64), default="")
    llmbench_submission_id: Mapped[str] = mapped_column(String(64), default="")

    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    measured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class BaselineTrackStatus(StrEnum):
    """A track's life.

        DRAFT    saved, but its benchmark does not exist on LLMBench yet
                 (creation refused or unreachable — the error is on the row)
        OPEN     benchmark bound; accepting entries
        RETIRED  board frozen, no new entries; a changed gate is a NEW track
    """

    DRAFT = "draft"
    OPEN = "open"
    RETIRED = "retired"


class TrackRevision(HubBase):
    """Content-addressed, append-only evaluation contracts shared by readers."""
    __tablename__ = "baseline_track_revisions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    document: Mapped[dict] = mapped_column(JsonCol)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


@event.listens_for(TrackRevision, "before_update")
@event.listens_for(TrackRevision, "before_delete")
def _immutable_revision(mapper, connection, revision):
    raise ValueError("published Track revisions are immutable")


def _spec_field(name, default):
    def get(track):
        return deepcopy(track._rules().get(name, default()))

    def put(track, value):
        track.evaluation_spec = {**track.evaluation_spec, name: value}

    return property(get, put)


class BaselineTrack(HubBase):
    """One leaderboard: a model on a card type, with the rules fixed by an
    admin so an entry is nothing but a pasted cookbook command.

    Everything a submitter used to type is fixed here — weights path, served
    name, precision, card type, the verified images, the SLO gate — and the
    benchmark that enforces the gate is created on LLMBench by the platform
    from a template and locked. The track keeps the benchmark's id and config
    hash so a hand edit over there is noticed, and `benchmark_managed` says
    whether the platform created it (and may lock it) or merely points at a
    benchmark somebody made by hand (never touched).

    Card COUNT is deliberately not here: it is a launch parameter (tp×dp×pp)
    and throughput is already normalized to 8 cards, so one- and two-card
    entries share a board. The gate can be changed (POST /tracks/{slug}/gate)
    but never quietly: the benchmark is rewritten in place, its config hash
    moves, and every row measured under the old gate keeps its page and stops
    ranking. In place because the benchmark id is what an external contest
    board binds to — a track that swapped ids would stop forwarding in silence.
    Same separability rule as the rest of the hub: no ForeignKeys out.
    """

    __tablename__ = "baseline_tracks"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(
        String(16), default=BaselineTrackStatus.DRAFT.value, index=True
    )

    # -- the fixed model side -------------------------------------------------
    model_name: Mapped[str] = mapped_column(String(128))
    served_model_name: Mapped[str] = mapped_column(String(128))
    model_path: Mapped[str] = mapped_column(String(255))
    precision: Mapped[str] = mapped_column(String(32), default="")

    # -- the fixed card side --------------------------------------------------
    gpu_type: Mapped[str] = mapped_column(String(64))
    # Unified Cluster -> Pool -> Node placement pin:
    # pool_id (loose int to Core pools.id) + optional restrictive pinned_node_ids inside that pool.
    pool_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    pinned_node_ids: Mapped[list] = mapped_column(JsonCol, default=list)

    # -- what the submitter may pick from, and what every entry is held to ----
    # images: [{engine, image, label}] — exact references; mirrors of one
    # build are separate entries. slo: {ttft_ms, ttft_percentile,
    # min_request_output_tps} (app.evaluation.gate.Gate).
    images: Mapped[list] = mapped_column(JsonCol, default=list)
    allow_custom_image: Mapped[bool] = mapped_column(Boolean, default=False)

    # -- the LLMBench binding -------------------------------------------------
    template: Mapped[str] = mapped_column(String(64), default="")
    benchmark_slug: Mapped[str] = mapped_column(String(100), default="")
    benchmark_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    benchmark_config_hash: Mapped[str] = mapped_column(String(16), default="")
    # Earlier hashes of the SAME benchmark whose rows still compare with the
    # current one. A threshold-only rewrite (a quality floor confirmed from a
    # baseline, the uptime bar raised) changes the hash without changing what
    # is measured, so the hash it replaced is appended here and rows measured
    # under it keep ranking. Reset whenever the workload changes — a new gate
    # moves the sweep's own search, a replacement benchmark is a new thing.
    benchmark_config_hashes: Mapped[list] = mapped_column(JsonCol, default=list)
    benchmark_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    benchmark_managed: Mapped[bool] = mapped_column(Boolean, default=False)
    benchmark_error: Mapped[str] = mapped_column(Text, default="")

    current_revision_id: Mapped[str] = mapped_column(String(32))
    current_revision: Mapped[TrackRevision] = relationship(
        primaryjoin="foreign(BaselineTrack.current_revision_id) == TrackRevision.id",
        lazy="joined", viewonly=True,
    )

    __mapper_args__ = {"version_id_col": current_revision_id, "version_id_generator": False}

    def _rules(self) -> dict:
        if "_pending_rules" in self.__dict__:
            return self._pending_rules
        if self.current_revision is None:
            if self.current_revision_id:
                raise ValueError("Track revision does not exist")
            return {}
        return self.current_revision.document["evaluation"]

    @property
    def evaluation_spec(self) -> dict:
        return deepcopy(self._rules())

    @evaluation_spec.setter
    def evaluation_spec(self, spec: dict) -> None:
        self._pending_rules = deepcopy(spec)
        attributes.flag_dirty(self)

    # The original HTTP fields are projections. There are no legacy DB columns.
    ranking_metric = _spec_field("ranking_metric", str)
    quality_floors = _spec_field("quality_floors", dict)
    slo = _spec_field("search_gate", dict)
    board_columns = _spec_field("columns", list)
    reference = _spec_field("reference", dict)
    metric_rules = _spec_field("metrics", dict)
    benchmark_snapshot = _spec_field("benchmark", dict)
    benchmark_digest = _spec_field("benchmark_digest", str)
    metric_catalog = _spec_field("metric_catalog", dict)
    benchmark_origins = _spec_field("benchmark_origins", dict)

    def benchmark_ref(self) -> dict:
        ref = {"id": self.benchmark_slug, "benchmark_hash": self.benchmark_config_hash or ""}
        if self.benchmark_id:
            ref["benchmark_id"] = self.benchmark_id
        if self.benchmark_digest:
            ref["benchmark_digest"] = self.benchmark_digest
        return ref

    def entry_pin(self, scan: dict) -> dict:
        pin = {**self.benchmark_ref(), "track_revision": self.current_revision_id}
        if scan:
            pin["bfcl_concurrency_grid"] = list(scan["resolved_concurrencies"])
        return pin

    @property
    def metric_keys(self) -> list[str]:
        from autotune_hub.revisions import metric_keys
        return metric_keys(self.benchmark_snapshot)

    @property
    def metric_categories(self) -> dict:
        from autotune_hub.revisions import categories
        return categories(self.evaluation_spec)

    # -- the external contest binding -----------------------------------------
    # The leaderboard id on the external contest platform. Set here, pushed to
    # the track's LLMBench benchmark (LLMBench keys forwarding off the
    # BENCHMARK, not the submission), and pushed again whenever an admin edits
    # it. None = this track's entries are never forwarded anywhere.
    #
    # Only a benchmark the platform created is ever written to; a track bound
    # to a hand-made benchmark records the refusal in `contest_error` instead.
    # The push also asks LLMBench to forward only runs where every module
    # passed — a baseline that breached the gate has no business on a contest
    # board, and LLMBench's default is to forward any run that merely finished.
    contest_benchmark_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    contest_error: Mapped[str] = mapped_column(Text, default="")

    # -- board + entry defaults -----------------------------------------------
    max_run_minutes: Mapped[int] = mapped_column(Integer, default=150)
    cookbook_url: Mapped[str] = mapped_column(String(512), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    # -- lifecycle ------------------------------------------------------------
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ContestCredential(HubBase):
    """A user's contest API token, encrypted (app.core.secrets): replayed to
    the contest platform when a Hub entry on a contest-bound track finishes."""

    __tablename__ = "contest_credentials"

    user_id: Mapped[int] = mapped_column(
        ForeignKey(User.id, ondelete="CASCADE"), primary_key=True
    )
    token_enc: Mapped[str] = mapped_column(Text, default="")


class TrackWeights(HubBase):
    """Where a track's weights are: one row per machine of its card type, the
    answer of the machine's driver (`model_presence`) for the track's weights
    path. A k8s machine answers node by node; entries are placed only where
    the weights are, and on a k8s machine only on the nodes that hold them."""

    __tablename__ = "baseline_track_weights"
    __table_args__ = (UniqueConstraint("track_id", "node_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    track_id: Mapped[int] = mapped_column(
        ForeignKey("baseline_tracks.id", ondelete="CASCADE"), index=True
    )
    node_id: Mapped[int] = mapped_column(ForeignKey(Node.id, ondelete="CASCADE"))
    node_selector: Mapped[str] = mapped_column(String(512), default="", server_default="")
    # The path that was checked: a row for an older path answers nothing.
    model_path: Mapped[str] = mapped_column(String(255), default="")
    # True: on the machine (on at least one of its nodes). False: on none.
    # None: the driver could not tell (unreachable, no selector) — not a reason
    # to keep entries off it; the launch finds out.
    present: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # [{"node", "present", "detail"}], as the driver said.
    nodes: Mapped[list] = mapped_column(JsonCol, default=list)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TrackTemplate(HubBase):
    """A track benchmark template: an LLMBench export YAML, kept verbatim as
    typed in the Hub's Templates tab. This table is where templates live —
    migration hub_005 seeded it from the (deprecated) `track_templates/` files.

    A track records its template by name and reads it only when its benchmark
    is created or replaced, so editing a template never changes a benchmark
    that already exists.
    """

    __tablename__ = "baseline_track_templates"

    name: Mapped[str] = mapped_column(String(63), primary_key=True)
    yaml: Mapped[str] = mapped_column(Text, default="")
    # Offered in the new-track form. Off for one-off repair templates.
    listed: Mapped[bool] = mapped_column(Boolean, default=True)
    # The form's preselected template, and what a create that names none
    # uses. At most one row; the API keeps it that way.
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey(User.id, ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RecipeRule(HubBase):
    """A rule on what a recipe may say, kept and edited in the Hub's Recipe
    rules tab. Checked on every recipe entry (submit, preflight, resubmit, a
    TuningAgent result) and on every variant a catalog export would write.

    A rule matches when the chart value at `path` (dotted, under the recipe's
    `values`) equals `value`, or, with `match` "present", when it is set at
    all; `topologies` limits it to recipes of those shapes (single-node, lws,
    pd), empty meaning any. A `block` rule refuses the recipe with `reason`;
    a `warn` rule lets it through and says `reason`.
    """

    __tablename__ = "baseline_recipe_rules"

    name: Mapped[str] = mapped_column(String(63), primary_key=True)
    path: Mapped[str] = mapped_column(String(255))
    match: Mapped[str] = mapped_column(String(16), default="equals")
    value: Mapped[Any] = mapped_column(JsonCol, nullable=True)
    topologies: Mapped[list] = mapped_column(JsonCol, default=list)
    severity: Mapped[str] = mapped_column(String(16), default="block")
    reason: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey(User.id, ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def entry_by(session, *, campaign_id: int | None = None, job_id: int | None = None):
    """The entry measured by this job, or (before jobs) this hidden campaign."""
    from sqlalchemy import select

    if job_id is not None:
        column, value = BaselineSubmission.job_id, job_id
    elif campaign_id is not None:
        column, value = BaselineSubmission.campaign_id, campaign_id
    else:
        return None
    return session.execute(
        select(BaselineSubmission).where(column == value).order_by(BaselineSubmission.id.desc())
    ).scalars().first()


def entry_of_run(session, run):
    """The entry a run measured, if any."""
    if getattr(run, "job_id", None) is not None:
        return entry_by(session, job_id=run.job_id)
    return entry_by(session, campaign_id=getattr(run, "campaign_id", None))


@event.listens_for(BaselineTrack, "expire")
def _discard_pending_rules(track, attrs):
    if attrs is None:
        track.__dict__.pop("_pending_rules", None)


@event.listens_for(Session, "before_flush")
def _publish_revisions(session, flush_context, instances):
    """Publish inside the writer's transaction. A rollback also removes the revision."""
    from autotune_hub.revisions import track_reference_summary, track_revision_id, track_snapshot

    pending = {}
    for track in list(session.new) + list(session.dirty):
        if not isinstance(track, BaselineTrack):
            continue
        ref = track_reference_summary(session, track)
        snap = track_snapshot(
            track, reference_objective_value=(ref or {}).get("objective_value"),
            reference_config_id=(ref or {}).get("config_id"),
        )
        key = track_revision_id(snap)
        if key != track.current_revision_id:
            row = pending.get(key) or session.get(TrackRevision, key)
            if row is None:
                row = TrackRevision(id=key, document=snap)
                session.add(row)
                pending[key] = row
            elif row.document != snap:
                raise ValueError("conflicting track revision")
            old = track.current_revision_id
            track.current_revision_id = key
            attributes.set_committed_value(track, "current_revision", row)
            if old and not track.benchmark_config_hash and track.benchmark_snapshot:
                raise ValueError("cannot attach a benchmark without a hash")
        track.__dict__.pop("_pending_rules", None)
