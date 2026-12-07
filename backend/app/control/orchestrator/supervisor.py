"""The supervisor: a tick loop that advances campaigns and the run state
machine. The only component with authority to spend resources.

Each tick (non-blocking per run):
  1. reconcile     re-attach to non-terminal runs after a restart
  2. plan          expand candidates for active campaigns (space + validator)
  3. schedule      start runs while machines are free and the window allows
  4. advance       move each live run one step through its state machine
  5. enforce       hard-kill anything past the campaign window end
"""

import logging
import os
import time
import traceback
from collections import deque
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import plugins, quality
from app.control.baseline import resolve_baseline
from app.control.engines.env_keys import split_env
from app.control.launch import (
    DeploymentDriver,
    DeploymentState,
    LaunchDeferred,
    LaunchSpec,
    MachineInfo,
    NodeAssignment,
    WaitingFor,
    get_driver,
    merge_volumes,
)
from app.control.launch.clusters import resolve_cluster
from app.control.launch.failures import (
    RELEASED,
    classify_exit,
    classify_failure,
    first_exception,
    is_infrastructure,
    is_transient_placement,
    restart_kind,
)
from app.control.managed import stop_reason
from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator import jobs as job_book
from app.control.orchestrator import schedule as sched
from app.control.orchestrator import timing
from app.control.orchestrator.container_logs import (
    Snapshots,
    clip,
    collapse_progress,
    read_text,
    tail_by_section,
    with_head,
)
from app.control.orchestrator.groups import members_by_rank
from app.control.orchestrator.jobs import config_of, plan_of
from app.control.orchestrator.lifecycle import (
    USER_STOP_ERROR,
    accepts_new_work,
    campaigns_using,
    campaigns_waiting_on,
    drain_kills_running,
    frozen_by_pause,
    has_valid_candidates,
    lease_expired,
    live_runs_on,
    machine_has_live_session,
    teardown_pending_on,
    window_allows_new_run,
    window_allows_run_of,
)
from app.control.orchestrator.lifecycle import (
    as_utc as _as_utc,
)
from app.control.orchestrator.lifecycle import (
    now as _now,
)
from app.control.orchestrator.machine_queue import (
    allocation_key,
    campaign_key,
    job_key,
    session_key,
    waiter_key,
)
from app.control.orchestrator.node_ports import port_busy_reason, port_siblings
from app.control.orchestrator.occupancy import busy_reason, holds, reservations_on
from app.control.orchestrator.packing import Placement, choose_next, free_indices
from app.control.orchestrator.queue_tickets import Entry, TicketBook, place_in_line
from app.control.orchestrator.states import can_transition
from app.control.recipe.campaign import base_recipe, config_cards, run_recipe, split_flat
from app.control.recipe.check import CONTEXT_FLAGS
from app.control.run_nodes import machine_hosts_live_gang, nodes_of, run_ids_on_machine
from app.control.search import CandidateConfig
from app.control.search.space import expand
from app.control.search.validation import (
    ValidationContext,
    validate_config,
)
from app.control.search.validation import (
    cards_used as _cards_used,
)
from app.core.config import get_settings
from app.datasets import pinning, refresh
from app.datasets.profiles import (
    BuildInFlight,
    DatasetBuild,
    DatasetProfileClient,
    DatasetProfileError,
)
from app.db.models import (
    HELD_KINDS,
    JOB_TERMINAL,
    TERMINAL_RUN_STATES,
    TERMINAL_SESSION_STATES,
    Allocation,
    AllocationStatus,
    Baseline,
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Event,
    Job,
    JobMode,
    JobStatus,
    LeaseEndMode,
    LeaseState,
    Machine,
    MachineGroup,
    MachineState,
    PolicySession,
    PolicyTrial,
    ReplayDataset,
    Result,
    Run,
    RunKind,
    RunNode,
    RunStatus,
    User,
    is_baseline_candidate,
    is_in_place_baseline,
)
from app.evaluation import (
    EvalOutcome,
    EvalStatus,
    Evaluator,
    EvaluatorBusy,
    EvaluatorRejected,
    HealthEvaluator,
    LLMBenchEvaluator,
)
from app.evaluation.aggregate import summary_of
from app.hardware import is_node_pool, record_capacity
from app.ledger import configs as ledger_configs
from app.measures import reader_for
from app.objective import baseline_repeats, sort_key
from app.staging import (
    PROBE,
    SCREEN,
    VERIFY,
    is_probe,
    is_staged,
    stage_of,
    stage_of_run,
)
from app.staging import (
    benchmark_slug as _benchmark_slug,
)
from app.staging import (
    max_run_minutes as _stage_max_run_minutes,
)
from app.staging import (
    objective as _stage_objective,
)

logger = logging.getLogger(__name__)

# How often the supervisor looks for replay datasets due a new sample. Samples
# are hours apart; looking every tick would only load LLMBench.
DATASET_REFRESH_CHECK_SECONDS = 300
# How often a leased k8s machine's nodes are read again: card count, the
# widest node, the cards free right now.
CAPACITY_REFRESH_SECONDS = 300
# How long after launch a pod that is not running yet is first asked why: the
# scheduler needs a moment to place even a pod that fits.
PLACEMENT_CHECK_AFTER_SECONDS = 30


# Which failures are the config's fault and which are the infrastructure's now
# lives in app.control.launch.failures — the search needs the same distinction
# to know which failed points are real observations, and it cannot import an
# orchestrator private.
#
# Deliberately NOT retried: `supervisor_error` means our own code raised
# something unanticipated, which is nearly always deterministic. Retrying it
# costs a container launch, a model load and a full benchmark per attempt —
# roughly 50 minutes of a night spent re-hitting the same bug. It stays failed
# and visible; a human can re-queue it once the bug is fixed.
MAX_ATTEMPTS_PER_CANDIDATE = 3
# How much of a captured log is kept in the database: the end, where a crash
# explains itself. Enough for a Python traceback and the lines before it.
LOG_TAIL_CHARS = 64_000
CRASHED = "container crashed; see log"

# Where a multi-node run's rendezvous port is searched from, on the master. Above
# the usual service ports and outside the k8s NodePort range; the allocator walks
# up from here until it finds one free on the master.
DIST_PORT_BASE = 29500


def _crash_detail(exc: BaseException, frames: int = 4) -> str:
    """A self-contained explanation of a supervisor crash.

    "unexpected supervisor exception" told an operator nothing and sent them
    hunting through the worker log over ssh. The exception and the last few
    frames of OUR code are what actually locate the bug.
    """
    summary = "".join(traceback.format_exception_only(type(exc), exc)).strip()
    tb = traceback.extract_tb(exc.__traceback__)
    tail = [
        f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno} in {frame.name}"
        for frame in tb[-frames:]
    ]
    where = " <- ".join(reversed(tail))
    return f"supervisor crashed: {summary}" + (f" [{where}]" if where else "")


def _note_progress(run: Run, outcome) -> None:
    """Keep what a running benchmark has measured so far on its run. Written
    only when it changed: most polls of a long module report nothing new. A
    poll that could not reach the platform reports nothing, and keeps what was
    there."""
    if outcome.progress and outcome.progress != (run.progress or {}):
        run.progress = outcome.progress


def _bench_failure_class(outcome) -> str:
    """Separate "the benchmark could not run" from "the service ran and failed
    it". The second is a verdict on the config — a redline breach or a metric
    threshold — and the search should treat it as such, not as flaky infra."""
    if (outcome.raw or {}).get("passed") is False:
        return "benchmark_not_passed"
    return "benchmark"


# Health errors that mean "nothing is listening" rather than "it answered
# wrongly". The distinction decides whether to wait or to condemn the service:
# a restored production container is unreachable for minutes while it loads.
_UNREACHABLE_MARKERS = (
    "connecterror",
    "connecttimeout",
    "connection refused",
    "connect call failed",
    "readtimeout",
    "all connection attempts failed",
)


def _looks_unreachable(error: str | None) -> bool:
    lowered = (error or "").lower()
    return any(marker in lowered for marker in _UNREACHABLE_MARKERS)


def _parse_rfc3339(value) -> datetime | None:
    """A k8s timestamp ("2026-08-17T06:15:00Z") as an aware UTC datetime, or
    None. Tolerant: a field the substrate did not set must not raise on the
    readiness path."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None



class Supervisor:
    def __init__(
        self,
        session_factory,
        driver_name: str = "ssh_docker",
        health_evaluator: Evaluator | None = None,
        bench_evaluator: Evaluator | None = None,
        dataset_profiles: DatasetProfileClient | None = None,
    ):
        self.session_factory = session_factory
        # The platform default driver. A machine may name a different substrate
        # (ssh_docker vs k8s) — `_driver_for` resolves per machine and caches
        # each one — but a machine that names nothing, and every test that
        # injects a driver by setting `self.driver`, uses this one. The cache key
        # is (substrate, cluster): two k8s clusters are two drivers.
        self.driver = get_driver(driver_name)
        self._drivers: dict[tuple[str, int | None], DeploymentDriver] = {}
        gate = get_settings()
        self.health = health_evaluator or HealthEvaluator(
            timeout_seconds=gate.health_probe_timeout_seconds,
            sanity_questions=gate.health_sanity_questions,
            sanity_pass_rate=gate.health_sanity_pass_rate,
            sanity_max_tokens=gate.health_sanity_max_tokens,
            sanity_timeout_seconds=gate.health_sanity_timeout_seconds,
        )
        self.bench = bench_evaluator or LLMBenchEvaluator()
        # Built lazily: a platform with no pinned campaigns never calls it, and
        # constructing one reaches for LLMBench credentials.
        self._dataset_profiles = dataset_profiles
        self._datasets_checked_at = float("-inf")
        self._capacity_checked_at = float("-inf")
        self.settings = get_settings()
        self._policy_engine = None
        # Live containers' logs, saved again every few minutes (container_logs.py).
        self._log_snapshots = Snapshots()
        # Runs whose final log was read on the way to _finish (a crash, a failed
        # benchmark), so _finish does not read it a second time.
        self._final_logs: set[int] = set()
        # Health checks in flight, by run: the check runs in the background
        # and is polled on later ticks (_health_outcome).
        self._health_refs: dict[int, str] = {}

    @property
    def datasets(self) -> DatasetProfileClient:
        if self._dataset_profiles is None:
            self._dataset_profiles = DatasetProfileClient()
        return self._dataset_profiles

    # ------------------------------------------------------------------ tick

    def tick(self) -> None:
        with self.session_factory() as session:
            # Plugins' steps before everything else: a campaign a step starts
            # is planned, scheduled and advanced by the rest of this same tick.
            self._run_plugin_steps(session)
            legacy = self.settings.legacy_campaigns
            # Then the clocks. Both of these decide whether work may start at all
            # this tick — a campaign whose window just opened, a machine whose
            # lease just ended — and running them after planning would spend a
            # tick placing runs the very next step tears down.
            if legacy:
                self._advance_campaign_schedules(session)
            self._advance_leases(session)

            self._process_stop_requests(session)
            # Before planning: a paused campaign stops queueing for cluster
            # cards, and the candidates it gives back are pending again in time
            # for this same tick to consider them if it is resumed.
            if legacy:
                self._release_queued_while_paused(session)
                self._advance_dataset_pins(session)
            self._refresh_k8s_capacity(session)
            # After the pins: a campaign that pinned this tick holds its build.
            self._refresh_datasets(session)
            # Cards held past their deadline come back before the queue runs.
            alloc_book.expire(session)
            if legacy:
                self._plan(session)
            # After the baseline lifecycle (a session needs a CLEARED machine),
            # before scheduling (its machine must be reserved before _schedule
            # could offer it to a classic campaign).
            if legacy:
                self._advance_policy_sessions(session)
            self._schedule(session)
            self._advance_runs(session)
            self._enforce_windows(session)
            self._snapshot_logs(session)
            # Last: confirm the containers finished this tick are actually gone
            # (freeing their machines) and escalate any that will not die. Runs
            # after teardown so a run killed this tick is reaped the same tick
            # when its container goes quietly — matching the old immediate
            # release — and lingers only when it genuinely refuses to.
            self._reap_teardowns(session)
            # Each job's status from its run, once everything above has moved,
            # then each workspace from its allocation and its jobs.
            job_book.sync(session)
            from app.workspaces import core as workspaces
            from app.workspaces import datasets as workspace_datasets
            from app.workspaces import setup as workspace_setup

            # Setup: freeze finished samples, then move every draft's steps.
            workspace_datasets.advance(session)
            workspace_setup.advance(session)
            for ws in workspaces.advance(session):
                self._read_for_workspace(session, ws)
            from app.workspaces import hosting

            hosting.reconcile(session)
            # Last: a machine an allocation reserved, once nothing holds it.
            self._release_allocated_machines(session)
            session.commit()

    def _read_for_workspace(self, session: Session, ws) -> None:
        """Read, in the background, what a workspace's agent will ask about
        and the platform does not know yet: its images' flags and env vars,
        and the model's own config. On the first machine of its allocation,
        as a policy session's are read on its machine."""
        from app.control.engines import model_facts, vocabulary_store
        from app.control.launch.base import DeploymentDriver
        from app.db.models import EngineVocabulary, ModelConfig
        from app.workspaces import core as workspaces

        try:
            allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
            names = list((allocation.held_cards or {}) if allocation else [])
            machine = session.scalars(
                select(Machine).where(Machine.name == names[0])).first() if names else None
            if machine is None:
                return
            info = self._machine_info(machine)
            driver = self._driver_for(info)
            if getattr(type(driver), "run_in_image", None) in (
                None, DeploymentDriver.run_in_image
            ):
                return
            engine, images, model_path = workspaces.images_and_model(session, ws)
            for image in images:
                if vocabulary_store.needs_reading(session, engine, image):
                    vocabulary_store.in_background(
                        self.session_factory, ("image", image),
                        lambda image=image: EngineVocabulary(**vocabulary_store.read_image(
                            driver, info, engine, image)),
                    )
            if images and model_path and vocabulary_store.needs_model_reading(
                session, model_path
            ):
                vocabulary_store.in_background(
                    self.session_factory, ("model", model_path),
                    lambda: ModelConfig(**model_facts.read_model(
                        driver, info, images[0], model_path,
                        self.settings.engine_vocab_timeout_seconds)),
                )
        except Exception:  # noqa: BLE001 - an extra, never a reason to fail a workspace
            logger.exception("could not start reading for workspace %s", ws.id)

    def _run_plugin_steps(self, session: Session) -> None:
        """Each enabled plugin's tick steps, each in a savepoint: a step that
        raises is logged and its writes rolled back, and the tick goes on —
        a broken plugin must not stop the platform's own work."""
        for plugin in plugins.enabled():
            for step in plugin.tick_steps:
                try:
                    with session.begin_nested():
                        step(self, session)
                except Exception:
                    logger.exception(
                        "plugin %s: tick step %s failed",
                        plugin.name,
                        getattr(step, "__name__", repr(step)),
                    )

    # ------------------------------------------------------- campaign clocks

    def _advance_campaign_schedules(self, session: Session) -> None:
        """Wake and stand down campaigns that carry a nightly window.

        The campaign's own status is the only thing that changes here; the
        window it is currently serving is written onto `window_start/end` so
        every other part of the loop keeps reading two plain datetimes and
        never learns that a schedule exists.

        PAUSED is untouched on purpose. A human holding a campaign outranks the
        clock — otherwise pausing at 23:30 would be undone on the next tick,
        and there would be no way to stop a nightly job short of deleting it.
        """
        campaigns = session.scalars(
            select(Campaign).where(
                Campaign.status.in_(
                    [CampaignStatus.SCHEDULED.value, CampaignStatus.ACTIVE.value]
                )
            )
        ).all()
        for campaign in campaigns:
            # A live override outranks the clock in both directions: it keeps a
            # force-started campaign awake outside its window, and it is what
            # makes Force start stick at all — without it the very next tick
            # would see no open window and put the campaign straight back to
            # sleep.
            override = _as_utc(campaign.override_until)
            if override is not None:
                if _now() < override:
                    continue
                campaign.override_until = None
                self._event(session, "campaign_override_expired", campaign_id=campaign.id)

            schedule = sched.from_campaign(campaign)
            if schedule is None:
                continue  # a one-off window, or none; nothing to advance
            window = sched.current_window(_now(), schedule)

            if window is not None:
                start, end = window
                # Rewritten every tick, not just at the transition: editing the
                # schedule of a running campaign has to take effect tonight,
                # and the occurrence is cheap to recompute.
                campaign.window_start, campaign.window_end = start, end
                if campaign.status != CampaignStatus.ACTIVE.value:
                    campaign.status = CampaignStatus.ACTIVE.value
                    self._event(
                        session, "campaign_window_opened", campaign_id=campaign.id,
                        payload={"window_start": start.isoformat(),
                                 "window_end": end.isoformat()},
                    )
                    logger.info("campaign %d woke for its window", campaign.id)
                continue

            if campaign.status != CampaignStatus.ACTIVE.value:
                continue  # already standing by

            # The window closed. Live runs are cut by _enforce_windows against
            # the same window_end, so nothing is left holding a machine.
            if sched.is_finished(_now(), schedule):
                campaign.status = CampaignStatus.DONE.value
                self._event(session, "campaign_schedule_finished", campaign_id=campaign.id)
                logger.info("campaign %d has no windows left; done", campaign.id)
            else:
                campaign.status = CampaignStatus.SCHEDULED.value
                self._event(session, "campaign_window_closed", campaign_id=campaign.id)
                logger.info("campaign %d stood down until its next window", campaign.id)

    # ------------------------------------------------------- dataset pinning

    def _advance_dataset_pins(self, session: Session) -> None:
        """Settle which dataset build each active campaign will be measured on.

        Deliberately early, and deliberately not where it is needed. Screening
        48 candidates takes hours and never touches the dataset, so a build
        asked for when the window opens is published long before the first
        verification run wants it. Nothing here blocks a tick: a build in
        flight is a row id to poll next time round.

        Only campaigns that have not pinned yet and have not already concluded
        the profile cannot produce one — otherwise a refused build would be
        re-requested every tick for the rest of the night.
        """
        campaigns = session.scalars(
            select(Campaign).where(
                Campaign.status == CampaignStatus.ACTIVE.value,
                Campaign.dataset_profile != "",
                Campaign.dataset_build_id == "",
                Campaign.dataset_policy_applied == "",
            )
        ).all()
        for campaign in campaigns:
            try:
                if campaign.dataset_build_row:
                    self._poll_dataset_build(session, campaign)
                else:
                    self._choose_dataset_build(session, campaign)
            except DatasetProfileError as exc:
                # The platform is unreachable or unhappy. Not fatal and not
                # concluded: screening carries on and the next tick asks again.
                logger.warning(
                    "campaign %d: dataset profile %s: %s",
                    campaign.id, campaign.dataset_profile, exc,
                )

    def _refresh_k8s_capacity(self, session: Session) -> None:
        """Read each leased k8s machine's nodes again (hardware.record_capacity),
        so the cards it shows and the widest launch it accepts follow nodes
        being added, cordoned and filled by other workloads. For people and for
        refusing what no node could hold; placement is the cluster's."""
        if time.monotonic() - self._capacity_checked_at < CAPACITY_REFRESH_SECONDS:
            return
        self._capacity_checked_at = time.monotonic()
        machines = session.scalars(
            select(Machine).where(
                Machine.driver == "k8s", Machine.state != MachineState.AWAY.value
            )
        ).all()
        for machine in machines:
            try:
                info = self._machine_info(machine)
                record_capacity(machine, self._driver_for(info).probe_capacity(info))
            except Exception:
                logger.exception("reading the nodes of %s failed", machine.name)

    def _refresh_datasets(self, session: Session) -> None:
        """Ask LLMBench for a new sample of each dataset set up here that is due
        one (app/datasets/refresh.py), unless an unfinished campaign is pinned
        to the current build: a rebuild would land under it."""
        if time.monotonic() - self._datasets_checked_at < DATASET_REFRESH_CHECK_SECONDS:
            return
        self._datasets_checked_at = time.monotonic()
        rows = session.scalars(
            select(ReplayDataset).where(ReplayDataset.refresh_hours > 0)
        ).all()
        if not rows:
            return
        try:
            profiles = {p.get("name"): p for p in self.datasets.list_profiles()}
        except Exception as exc:  # LLMBench away: try again next time round
            logger.warning("dataset refresh: could not list profiles: %s", exc)
            return
        now = _now()
        for row in rows:
            profile = profiles.get(row.name)
            if profile is None or not refresh.is_due(row.refresh_hours, profile, now):
                continue
            current = self.datasets.current(profile)
            if current is not None and pinning.holders(session, row.name, current.build_id):
                continue
            try:
                build_row = self.datasets.trigger_build(int(profile["id"]))
            except BuildInFlight:
                continue
            except DatasetProfileError as exc:
                logger.warning("dataset refresh: %s: %s", row.name, exc)
                continue
            self._event(
                session, "dataset_refresh_requested",
                payload={"profile": row.name, "build_row": build_row},
            )
            logger.info("asked %s for its %d-hourly sample (build %d)",
                        row.name, row.refresh_hours, build_row)

    def _choose_dataset_build(self, session: Session, campaign: Campaign) -> None:
        profile = self.datasets.find(campaign.dataset_profile)
        if profile is None:
            self._conclude_no_dataset(
                session, campaign, f"no profile named '{campaign.dataset_profile}'"
            )
            return

        current = self.datasets.current(profile)
        held = (
            pinning.holders(session, campaign.dataset_profile, current.build_id)
            if current
            else []
        )
        # This campaign is in the query because it has no pin, so it cannot be
        # holding anything; no need to exclude itself from `held`.
        decision = pinning.decide(pinning.policy_of(campaign), current, held)

        if decision == pinning.DECIDE_ADOPT:
            self._pin_dataset(
                session, campaign, current, pinning.APPLIED_ADOPTED,
                held_by=[c.id for c in held],
            )
            return
        if decision == pinning.DECIDE_TAKE_CURRENT:
            self._pin_dataset(session, campaign, current, pinning.APPLIED_CURRENT)
            return

        try:
            row = self.datasets.trigger_build(int(profile["id"]))
        except BuildInFlight:
            # Someone asked first. Poll THEIR row rather than asking again
            # every tick and then triggering a second build the moment the
            # first one publishes.
            row = self.datasets.latest_build_row(int(profile["id"]))
            if not row:
                return  # next tick; nothing recorded, nothing concluded
        campaign.dataset_build_row = row
        self._event(
            session, "dataset_build_requested", campaign_id=campaign.id,
            payload={"profile": campaign.dataset_profile, "build_row": row},
        )
        logger.info(
            "campaign %d asked %s for a fresh build (row %d)",
            campaign.id, campaign.dataset_profile, row,
        )

    def _poll_dataset_build(self, session: Session, campaign: Campaign) -> None:
        build = self.datasets.build(campaign.dataset_build_row)
        status = build.get("status") or ""
        if status in ("pending", "running"):
            return

        row = campaign.dataset_build_row
        campaign.dataset_build_row = 0
        if status == "ready":
            published = DatasetBuild.from_api(build)
            if published is not None:
                self._pin_dataset(session, campaign, published, pinning.APPLIED_REBUILT)
                return

        # A failed build leaves the previous one serving, so there may still be
        # something to measure against — older than asked for, but consistent,
        # which is the property that actually matters.
        self._event(
            session, "dataset_build_failed", campaign_id=campaign.id,
            payload={"build_row": row, "status": status, "error": build.get("error") or ""},
        )
        logger.warning(
            "campaign %d: build %d ended %s (%s)",
            campaign.id, row, status, build.get("error") or "no reason given",
        )
        profile = self.datasets.find(campaign.dataset_profile)
        current = self.datasets.current(profile) if profile else None
        if current is not None:
            self._pin_dataset(session, campaign, current, pinning.APPLIED_CURRENT)
            return
        self._conclude_no_dataset(
            session, campaign, build.get("error") or f"build {row} {status}"
        )

    def _pin_dataset(
        self,
        session: Session,
        campaign: Campaign,
        build: DatasetBuild,
        applied: str,
        held_by: list[int] | None = None,
    ) -> None:
        campaign.dataset_build_id = build.build_id
        campaign.dataset_sha256 = build.sha256
        campaign.dataset_pinned_at = _now()
        campaign.dataset_policy_applied = applied
        campaign.dataset_build_row = 0
        self._event(
            session, "dataset_pinned", campaign_id=campaign.id,
            payload={
                "profile": campaign.dataset_profile,
                "build_id": build.build_id,
                "sha256": build.sha256,
                "records": build.records,
                "window": [build.window_start, build.window_end],
                "requested": pinning.policy_of(campaign),
                "applied": applied,
                "held_by": held_by or [],
            },
        )
        logger.info(
            "campaign %d pinned %s/%s (%d records, %s)",
            campaign.id, campaign.dataset_profile, build.build_id, build.records, applied,
        )

    def _conclude_no_dataset(self, session: Session, campaign: Campaign, reason: str) -> None:
        """Stop asking. The campaign finishes on its screening evidence.

        Recorded rather than retried: the failures that reach here are refusals
        with a reason — a profile that does not exist, a collector that will
        not build from too few records — and none of them resolve by asking
        again in thirty seconds.
        """
        campaign.dataset_policy_applied = pinning.APPLIED_UNAVAILABLE
        campaign.dataset_build_row = 0
        self._event(
            session, "dataset_unavailable", campaign_id=campaign.id,
            payload={"profile": campaign.dataset_profile, "reason": reason},
        )
        logger.error(
            "campaign %d: no dataset from %s (%s); verification will be skipped",
            campaign.id, campaign.dataset_profile, reason,
        )

    # -------------------------------------------------------- machine leases

    def _advance_leases(self, session: Session) -> None:
        """Carry a hand-back request through to production being back up.

        Ending a lease is not an instant: runs have to stop, and production has
        to be restored before the machine is any use to whoever asked for it.
        The steps are the same for both modes; only whether live runs are
        waited for or killed differs.
        """
        for machine in session.scalars(select(Machine)).all():
            try:
                if lease_expired(machine) and not frozen_by_pause(session, machine):
                    # Nobody asked, but we said we would hand it back by now.
                    # Unless a human paused the campaign holding it: pause means
                    # frozen, so the lease clock stops and the machine is left
                    # untouched until they resume or end the lease themselves.
                    self._begin_drain(session, machine, LeaseEndMode.POLITE.value,
                                      actor="worker", reason="lease_due")
                if machine.lease_state != LeaseState.DRAINING.value:
                    continue
                self._advance_drain(session, machine)
            except Exception:
                logger.exception("lease handling for %s failed", machine.name)

    def _begin_drain(
        self, session: Session, machine: Machine, mode: str, actor: str, reason: str = ""
    ) -> None:
        machine.lease_state = LeaseState.DRAINING.value
        machine.lease_end_mode = mode
        self._event(
            session, "lease_end_requested",
            payload={"machine": machine.name, "mode": mode, "reason": reason, "by": actor},
        )
        logger.info("lease on %s is ending (%s, %s)", machine.name, mode, reason or actor)

    def _advance_drain(self, session: Session, machine: Machine) -> None:
        # A live policy session drains like a run does: polite = tell it to
        # finalize (its contenders still get validated inside what remains of
        # the clock), eager/deadline = abort it now. Either way the machine is
        # not released while the container stands.
        live_session = session.scalars(
            select(PolicySession).where(
                PolicySession.machine_id == machine.id,
                PolicySession.status.not_in([s.value for s in TERMINAL_SESSION_STATES]),
            )
        ).first()
        if live_session is not None:
            if drain_kills_running(machine):
                if live_session.abort_requested_at is None:
                    live_session.abort_requested_at = _now()
                    self._event(
                        session, "policy_session_abort_requested",
                        campaign_id=live_session.campaign_id,
                        payload={"session_id": live_session.id, "reason": "lease ended"},
                    )
            elif live_session.finalize_requested_at is None:
                live_session.finalize_requested_at = _now()
                self._event(
                    session, "policy_session_finalize_requested",
                    campaign_id=live_session.campaign_id,
                    payload={"session_id": live_session.id, "reason": "lease draining"},
                )
            return

        live = session.scalars(
            select(Run).where(
                # Any node of a run, not just the master: draining a machine
                # that is a gang's worker must still stop the gang.
                Run.id.in_(run_ids_on_machine(machine.id)),
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            )
        ).all()

        if live:
            if not drain_kills_running(machine):
                return  # polite: let them finish, start nothing new
            for run in live:
                if run.llmbench_submission_id:
                    self.bench.cancel(run.llmbench_submission_id)
                self._finish(session, run, RunStatus.KILLED, error="lease ended")
            return  # release on the next tick, once teardown has settled

        # Nothing of ours is running: the machine goes back as it is.
        machine.lease_state = LeaseState.RELEASED.value
        machine.lease_released_at = _now()
        machine.state = MachineState.AWAY.value
        self._event(
            session, "lease_released",
            payload={"machine": machine.name, "mode": machine.lease_end_mode},
        )
        logger.info("lease on %s released; machine handed back", machine.name)

    def _campaigns_waiting_on(self, session: Session, machine: Machine) -> list[Campaign]:
        """Campaigns that would start work on this machine right now."""
        return campaigns_waiting_on(session, machine, self.settings.default_max_run_minutes)

    def _has_valid_candidates(self, session: Session, campaign: Campaign) -> bool:
        return has_valid_candidates(session, campaign)

    def _campaigns_using(self, session: Session, machine: Machine) -> list[Campaign]:
        return campaigns_using(session, machine)

    # ------------------------------------------------------- policy sessions

    def _advance_policy_sessions(self, session: Session) -> None:
        """One step of every live policy session (see orchestrator/policy_session.py).

        Imported lazily and held on the instance: the engine shares this
        supervisor's drivers and evaluators, and constructing it per tick
        would re-resolve both every 10 seconds.
        """
        self._sessions().advance_all(session)

    def _release_machine_if_idle(self, session: Session, machine: Machine) -> None:
        """RESERVED → AVAILABLE, but only when nothing is left holding the box:
        no live run, no container still tearing down, and no live policy
        session. Runs, the teardown janitor and sessions each call this on their
        own terminal path; whichever ends last actually frees it."""
        if machine.state != MachineState.RESERVED.value:
            return
        if self._live_runs_on(session, machine):
            return
        if self._teardown_pending_on(session, machine):
            return
        if machine_has_live_session(session, machine):
            return
        if alloc_book.held_on(session, machine):
            return
        machine.state = MachineState.AVAILABLE.value

    def _release_allocated_machines(self, session: Session) -> None:
        """RESERVED → AVAILABLE for a machine an allocation reserved, once no
        allocation holds it. A workspace's last run tears down before its
        allocation is released (it is released when every job has ended), so
        the run's own release found the machine still held."""
        reserved = session.scalars(
            select(Machine).where(Machine.state == MachineState.RESERVED.value)
        ).all()
        if not reserved:
            return
        named = {
            name
            for names in session.scalars(select(Allocation.machine_names)).all()
            for name in names or []
        }
        for machine in reserved:
            if machine.name in named:
                self._release_machine_if_idle(session, machine)

    def _reap_teardowns(self, session: Session) -> None:
        """Finish tearing down containers that did not go quietly.

        A run marked teardown_pending is terminal for every other purpose, but
        still holds its cards until its container is confirmed gone. Each tick,
        per such run: confirm it vanished (and free the machine), or — once the
        graceful grace has elapsed — force it, or — once even that has run out
        of patience — quarantine the machine so the next run is never placed on
        top of a container that would not leave."""
        pending = session.scalars(
            select(Run).where(Run.teardown_pending.is_(True))
        ).all()
        if not pending:
            return
        grace = self.settings.teardown_grace_seconds
        giveup = self.settings.teardown_giveup_seconds
        for run in pending:
            try:
                spec = self._spec_for(session, run)
                driver = self._driver_for(spec.machine)
                handle = driver.attach(spec)
            except Exception:
                logger.exception("teardown reap for run %d failed to attach", run.id)
                continue
            elapsed = (_now() - (_as_utc(run.finished_at) or _now())).total_seconds()
            if handle is None:
                # The container is gone; what can outlive it (a fixed NodePort's
                # Service) must be too before the run stops holding the port.
                try:
                    released = driver.release_leftovers(spec)
                except Exception:
                    logger.exception("releasing what run %d left behind failed", run.id)
                    released = False
                if released or elapsed >= giveup:
                    if not released:
                        logger.warning("run %d: confirmed gone with leftovers after %ds",
                                       run.id, int(elapsed))
                    self._confirm_teardown(session, run)
                continue
            if elapsed >= giveup:
                # It has ignored SIGTERM and repeated forced removals for the
                # whole budget. Stop hammering and hold the box out of rotation
                # for a human; its cards are still reserved by this run's row.
                # Quarantine the machine ACTUALLY stuck: for a gang that is not
                # necessarily the master, and taking an innocent sibling out of
                # rotation would punish the wrong box.
                try:
                    stuck = driver.unfinished(handle) or [handle]
                    names = [node.machine.name for node in stuck]
                except Exception:
                    logger.exception("could not tell which node of run %d is stuck", run.id)
                    names = [run.machine.name] if run.machine is not None else []
                machines = (
                    session.scalars(select(Machine).where(Machine.name.in_(names))).all()
                    if names
                    else []
                )
                for machine in machines or ([run.machine] if run.machine else []):
                    self._quarantine_machine(
                        session, machine,
                        f"run {run.id} on {machine.name} would not tear down after "
                        f"{int(elapsed)}s",
                    )
                run.teardown_pending = False
                continue
            if elapsed >= grace:
                try:
                    driver.teardown(handle)  # SIGTERM ignored; force the removal
                    run.teardown_attempts += 1
                except Exception:
                    logger.exception("forced teardown for run %d failed", run.id)
            # else: still inside the graceful window — let the SIGTERM land.

    def _release_run_machines(self, session: Session, run: Run) -> None:
        """Offer every machine this run occupied back to the fleet.

        For a single-node run that is the one machine `runs.machine_id` names.
        For a gang it is EVERY member: releasing only the master leaves the
        workers reserved for the rest of the deployment's life, which shows up
        as a group that can never be placed again and nothing to explain it.
        """
        released = False
        for node in nodes_of(session, run.id):
            if node.machine_id is None:
                continue
            machine = session.get(Machine, node.machine_id)
            if machine is not None:
                self._release_machine_if_idle(session, machine)
                released = True
        if not released and run.machine is not None:
            # No node rows to read (an old run, or a test double): the master's
            # own column is still the truth for it.
            self._release_machine_if_idle(session, run.machine)

    def _confirm_teardown(self, session: Session, run: Run) -> None:
        run.teardown_pending = False
        self._event(
            session, "run_teardown_confirmed",
            campaign_id=run.campaign_id, run_id=run.id,
            payload={"attempts": run.teardown_attempts},
        )
        self._release_run_machines(session, run)

    def _quarantine_machine(
        self, session: Session, machine: Machine | None, reason: str
    ) -> None:
        if machine is None or machine.needs_attention:
            return
        machine.needs_attention = True
        machine.attention_reason = reason
        machine.attention_at = _now()
        self._event(
            session, "machine_quarantined",
            payload={"machine": machine.name, "reason": reason},
        )
        logger.warning("machine %s quarantined: %s", machine.name, reason)

    @staticmethod
    def _machine_info(machine: Machine) -> MachineInfo:
        return MachineInfo.of(machine)

    def _driver_for(self, machine: MachineInfo) -> DeploymentDriver:
        """The driver that reaches this machine.

        A machine that names no substrate — and every test that injects a fake
        by assigning `self.driver` — gets the platform default. One that names a
        different one (k8s during the migration) gets that, built once and
        cached. Resolving off the MachineInfo means the same spec/handle that
        crosses a driver boundary carries the answer with it, so launch, poll
        and teardown of one run always reach the same substrate.
        """
        wanted = machine.driver or self.driver.name
        cluster_id = getattr(machine, "cluster_id", None)
        # The injected/default driver is only the answer when the machine names
        # no cluster: two k8s clusters are two different drivers even though
        # both are substrate "k8s".
        if wanted == self.driver.name and not cluster_id:
            return self.driver
        key = (wanted, cluster_id)
        cached = self._drivers.get(key)
        if wanted == "k8s" and cluster_id and cached is not None:
            # The resolver refreshes DB settings on its TTL. A long-lived
            # worker must adopt edits to the public endpoint without restart.
            if cached.settings != resolve_cluster(cluster_id):
                cached = None
        if cached is None:
            cached = get_driver(wanted, cluster_id=cluster_id)
            self._drivers[key] = cached
        return cached

    def _process_stop_requests(self, session: Session) -> None:
        """Users request stops via the API (a stop_requested event); only the
        supervisor actually touches resources."""
        live_runs = {
            run.id: run
            for run in session.scalars(
                select(Run).where(Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]))
            ).all()
        }
        if not live_runs:
            return
        stop_events = session.scalars(
            select(Event).where(
                Event.kind == "stop_requested", Event.run_id.in_(live_runs.keys())
            )
        ).all()
        for event in stop_events:
            run = live_runs.pop(event.run_id, None)
            # Already ended earlier in this loop: stopping a policy's launch
            # stops the benchmarks on it, which have stop requests of their own.
            if run is None or run.status in {s.value for s in TERMINAL_RUN_STATES}:
                continue
            if run.llmbench_submission_id:
                self.bench.cancel(run.llmbench_submission_id)
            self._finish(session, run, RunStatus.KILLED, error=USER_STOP_ERROR)
            # Stop on the campaign ends what is running, not the search: the
            # configs it cut off were never measured, so they are queued again
            # for the next start, charged nothing, as a pause would give them
            # back. A Stop on one run is a choice about that config and stays
            # final. A policy's own runs are the policy's to retry.
            if (
                (event.payload or {}).get("reason") == "force stop"
                and run.kind not in (RunKind.POLICY_LAUNCH.value, RunKind.EXTERNAL.value)
                and run.candidate is not None
            ):
                run.failure_class = RELEASED
                run.error = "stopped with the campaign; measured again when it starts"
                run.candidate.status = CandidateStatus.VALID.value

    def reconcile(self) -> None:
        """On worker startup: re-attach to whatever was in flight."""
        with self.session_factory() as session:
            live_runs = session.scalars(
                select(Run).where(
                    Run.status.not_in([s.value for s in TERMINAL_RUN_STATES])
                )
            ).all()
            for run in live_runs:
                if run.status == RunStatus.PENDING.value:
                    continue  # nothing external yet
                if run.kind in (RunKind.BASELINE.value, RunKind.EXTERNAL.value):
                    # These runs never owned a container named after them —
                    # attach() by autotune-run-<id> would always come back None
                    # and "orphan" a perfectly healthy measurement on every
                    # worker restart. Their endpoint is probed on the next
                    # tick's advance, which is the real liveness check.
                    logger.info("re-attached run %d in state %s (no container)", run.id, run.status)
                    continue
                spec = self._spec_for(session, run)
                handle = self._driver_for(spec.machine).attach(spec)
                if handle is None and run.status != RunStatus.BENCHING.value:
                    # container vanished while we were away and no external
                    # benchmark to resume → fail it; benching runs can still be
                    # polled via the stored submission id even if the container
                    # died (poll will surface that).
                    self._fail(session, run, "orphaned", "container gone after worker restart")
                else:
                    logger.info("re-attached run %d in state %s", run.id, run.status)
            session.commit()

    # ------------------------------------------------------------------ plan

    def _plan(self, session: Session) -> None:
        """Turn a campaign's declared search space into candidate rows.

        By default this is enumeration, not search: every point the space
        declares, once, in the order the space declares it. Enumerating is
        worth doing in-process: it is the same expansion `coverage` and the
        UI's candidate count already use, so what the platform runs and what
        it told you it would run cannot drift.

        A campaign that wants to be clever about WHICH points to spend the
        night on names a policy container instead, and then its candidates
        arrive over the policy session API and this step does nothing
        (`api/policy_sessions.py`).
        """
        campaigns = session.scalars(
            select(Campaign).where(
                Campaign.status == CampaignStatus.ACTIVE.value,
                Campaign.policy_id.is_(None),
            )
        ).all()
        for campaign in campaigns:
            if not (campaign.search_space or {}):
                # Nothing declared at all. Not the same as a space whose only
                # content is a `base`, which is one deliberate configuration —
                # this is a campaign whose configs arrive some other way.
                continue
            points = [CandidateConfig(engine_args=c) for c in expand(campaign.search_space)]
            existing_hashes = set(
                session.scalars(
                    select(Candidate.config_hash).where(Candidate.campaign_id == campaign.id)
                ).all()
            )
            gpu_count = self._validation_gpu_count(session, campaign)
            for point in points or ():
                config = point.engine_args
                if point.hash in existing_hashes:
                    continue
                existing_hashes.add(point.hash)
                error = validate_config(
                    config,
                    ValidationContext(
                        gpu_count=gpu_count,
                        engine=campaign.engine,
                        nodes=self._campaign_nodes(session, campaign),
                    ),
                )
                session.add(
                    Candidate(
                        campaign_id=campaign.id,
                        config=config,
                        config_hash=point.hash,
                        status=(
                            CandidateStatus.INVALID.value if error else CandidateStatus.VALID.value
                        ),
                        validation_error=error or "",
                    )
                )
                self._event(
                    session,
                    "candidate_created" if not error else "candidate_rejected_static",
                    campaign_id=campaign.id,
                    payload={"config": config, "error": error or ""},
                )

    # -------------------------------------------------------------- schedule

    def _schedule(self, session: Session) -> None:
        """The machine queue: everything waiting to run, in ticket order, one
        run per turn (orchestrator/queue_tickets.py).

        Waiters are every ACTIVE campaign with a run ready to place, every
        pending policy session without a machine, and whatever enabled plugins
        add (`Plugin.queue_waiters`). Each keeps a ticket while it waits. A
        campaign that places a run gives its ticket up and goes to the back,
        so two campaigns on one machine alternate run by run in arrival order
        rather than whichever the database lists first draining the queue.

        No queue-jumping: a waiter that cannot be served on a machine it could
        use (busy, or not enough free cards) holds that machine for the rest of
        the pass, and nobody behind it may take the cards it is waiting for.
        That is what lets an 8-card ask ever start next to a stream of 2-card
        ones. One whose runs take a cluster's fixed NodePort holds every
        machine sharing that port too, so the port goes in ticket order as
        well, whichever registration of the cluster a later waiter would use.
        """
        # A workspace's jobs run on its allocation's cards, which are its own:
        # they do not queue again.
        self._place_allocation_jobs(session)
        book = TicketBook(session)
        entries: list[Entry] = []
        legacy = self.settings.legacy_campaigns
        campaigns = session.scalars(
            select(Campaign).where(Campaign.status == CampaignStatus.ACTIVE.value)
        ).all() if legacy else []
        for campaign in campaigns:
            if not self._window_allows_new_run(campaign):
                continue

            # A single-benchmark campaign whose one benchmark is a replay must
            # not start ANY run — canary, baseline or candidate — until its
            # dataset build settles, or the first run measures a different slice
            # of traffic than the last. A staged campaign screens on the cheap
            # benchmark while the replay dataset builds, so it is NOT held here;
            # its verify stage waits in _maybe_finish_campaign instead.
            if not is_staged(campaign) and self._waiting_on_dataset(campaign):
                continue

            # A policy campaign's runs come from its session; a relaunch
            # baseline here would eat the session's cards for a whole benchmark.
            if campaign.policy_id:
                continue

            # Measure the production reference by launching it, as one more
            # config the pipeline screens (and later verifies).
            self._ensure_relaunch_baseline(session, campaign)
            ticket = book.take(
                f"campaign:{campaign.id}", campaign_key(session, campaign),
                label=f"campaign “{campaign.name}”", campaign_id=campaign.id,
            )
            entries.append(Entry(ticket, "campaign", campaign))

        for plugin in plugins.enabled():
            if plugin.queue_waiters is None:
                continue
            prefix = f"plugin:{plugin.name}:"
            try:
                for waiter in plugin.queue_waiters(self, session):
                    ticket = book.take(
                        f"{prefix}{waiter.ident}", waiter_key(waiter), label=waiter.label,
                    )
                    entries.append(Entry(ticket, "plugin", waiter))
            except Exception:
                logger.exception("plugin %s: listing queue waiters failed", plugin.name)
                book.keep(prefix)
        for job in session.scalars(
            select(Job)
            .where(
                Job.status == JobStatus.QUEUED.value,
                Job.cancel_requested_at.is_(None),
                Job.allocation_id.is_(None),
            )
            .order_by(Job.id)
        ).all():
            ticket = book.take(f"job:{job.id}", job_key(session, job), label=f"job #{job.id}")
            entries.append(Entry(ticket, "job", job))
        for row in alloc_book.waiting(session):
            ticket = book.take(
                f"allocation:{row.id}", allocation_key(row), label=f"allocation #{row.id}",
            )
            # An allocation holds cards; what it launches takes the port later.
            entries.append(Entry(ticket, "allocation", row, needs_port=False))
        engine = self._sessions()
        for row in (engine.waiting(session) if legacy else []):
            ticket = book.take(
                f"session:{row.id}", session_key(row),
                label=f"policy session #{row.id}", campaign_id=row.campaign_id,
            )
            entries.append(Entry(ticket, "session", row, needs_port=False))

        ordered = book.order(entries)
        queue = deque(ordered)
        blocked: set[int] = set()
        held_by: dict[int, Entry] = {}  # machine id -> the first waiter holding it
        while queue:
            entry = queue.popleft()
            busy: set[int] = set()
            if entry.kind == "plugin":
                # A plugin's waiter takes its turn like any other: admitted, it
                # holds what it took (a reservation, say); not, it holds the
                # machines it reported busy against everyone behind it.
                try:
                    with session.begin_nested():
                        admitted = entry.item.try_admit(session, blocked, busy)
                except Exception:
                    logger.exception("queue waiter %s failed", entry.item.label)
                    admitted = False
            elif entry.kind == "session":
                # Reserved = the session holds its machine and cards; the
                # pending step launches its container next tick.
                admitted = engine.try_reserve(session, entry.item, blocked, busy)
            elif entry.kind == "job":
                admitted = self.place_job(session, entry.item, blocked=blocked, busy=busy)
            elif entry.kind == "allocation":
                admitted = self._grant_allocation(
                    session, entry.item, blocked=blocked, busy=busy,
                )
            else:
                admitted = self._start_one(session, entry.item, blocked=blocked, busy=busy)
            if admitted:
                book.served(entry)
                if entry.kind == "campaign":
                    # Keep placing until the machines are full — but its next
                    # run waits behind everyone already waiting.
                    queue.append(entry)
                continue
            held = set(busy)
            if entry.needs_port:
                held |= port_siblings(session, busy)
            if not entry.served:
                entry.busy |= busy
                entry.held |= held
            for machine_id in held:
                held_by.setdefault(machine_id, entry)
            blocked |= held

        places = place_in_line(ordered)
        for entry in ordered:
            if entry.served:
                continue
            waiting_for, reason = self._why_queued(session, entry, held_by)
            book.record(
                entry, position=places.get(entry.ticket.id, 0),
                waiting_for=waiting_for, reason=reason,
            )
        book.sweep()

    def _why_queued(
        self, session: Session, entry: Entry, held_by: dict[int, Entry]
    ) -> tuple[str, str]:
        """What an unserved waiter waits for, and why, as a person reads it:
        the first machine it could use, and what holds it there — the
        cluster's port, an earlier ticket, or the cards themselves."""
        if not entry.busy:
            return ("", "")  # no machine it may use; the campaign page says why
        machines = sorted(
            (m for m in (session.get(Machine, mid) for mid in entry.busy) if m is not None),
            key=lambda m: m.id,
        )
        if not machines:
            return ("", "")
        campaign_id = (
            entry.item.id if entry.kind == "campaign"
            else getattr(entry.item, "campaign_id", None)
        )
        for machine in machines:
            if entry.needs_port:
                port = port_busy_reason(session, machine, campaign_id=campaign_id)
                if port is not None:
                    return (WaitingFor.NODE_PORT, port)
        machine = machines[0]
        ahead = held_by.get(machine.id)
        if ahead is not None and ahead is not entry:
            if machine.id not in ahead.busy:
                # Held for its port: the earlier waiter needs the same cluster's
                # port, on another of its machines.
                return (WaitingFor.NODE_PORT, (
                    f"behind {ahead.ticket.label}: the node port {machine.name} shares "
                    "goes to it first"
                ))
            return (
                WaitingFor.CARDS, f"behind {ahead.ticket.label}, which waits for {machine.name}",
            )
        why = self._occupancy_reason(session, entry, machine, campaign_id)
        return (WaitingFor.CARDS, f"{machine.name}: {why}" if why else
                f"no room on {machine.name} yet")

    def _occupancy_reason(
        self, session: Session, entry: Entry, machine: Machine, campaign_id: int | None
    ) -> str | None:
        if entry.kind == "job":
            job = entry.item
            return busy_reason(
                session, machine, cards=job_book.cards_of(job), share=bool(job.share_machine),
            )
        if entry.kind == "allocation":
            row = entry.item
            return busy_reason(
                session, machine, cards=row.cards, share=bool(row.share_machine),
            )
        if entry.kind != "campaign":
            return None
        campaign = entry.item
        pending = session.scalars(
            select(Candidate).where(
                Candidate.campaign_id == campaign.id,
                Candidate.status == CandidateStatus.VALID.value,
            )
        ).all()
        if not pending:
            return None
        cards = min(config_cards(campaign, c.config) for c in pending)
        return busy_reason(
            session, machine, cards=cards, share=bool(campaign.share_machine),
            campaign_id=campaign_id,
        )

    def _sessions(self):
        if self._policy_engine is None:
            from app.control.orchestrator.policy_session import PolicySessionEngine

            self._policy_engine = PolicySessionEngine(self)
        return self._policy_engine


    def _start_one(
        self,
        session: Session,
        campaign: Campaign,
        *,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        """Place one candidate on one machine, if anything fits. True if it did.

        `blocked` are machines an older waiter is holding; `busy` collects the
        machines this campaign could use but found occupied, so the queue can
        hold them for it against everyone behind."""
        busy = set() if busy is None else busy
        pending = session.scalars(
            select(Candidate)
            .where(
                Candidate.campaign_id == campaign.id,
                Candidate.status == CandidateStatus.VALID.value,
            )
            .order_by(Candidate.id)
        ).all()
        # An IN-PLACE baseline rides a Candidate row to reuse the run machinery,
        # but its run measures the deployed service and never launches. If one
        # reaches this queue — "Retry failed" re-validating a failed canary, or a
        # legacy `--__baseline__ <container>` sentinel config — launching it would
        # render an un-launchable config after a full model load. Retired, not
        # skipped, so it also cannot keep the campaign out of DONE.
        #
        # A RELAUNCH baseline is the deliberate inverse: it carries production's
        # real engine args and is MEANT to launch — that is how the reference is
        # measured when production does not already serve it — so it passes
        # through untouched.
        for candidate in [c for c in pending if is_in_place_baseline(c)]:
            candidate.status = CandidateStatus.EXHAUSTED.value
            pending.remove(candidate)
            self._event(
                session, "baseline_candidate_retired", campaign_id=campaign.id,
                payload={"candidate": candidate.id, "config": candidate.config},
            )
            logger.info(
                "retired in-place baseline candidate %d; it is measured in place, "
                "not launched", candidate.id,
            )

        # A verification run takes several times as long as a screening one.
        # The window check at the top of `_schedule` reserved the screening
        # figure, which is why this is asked again per candidate: starting an
        # hour-long replay ninety minutes before the hand-back means killing it
        # at the cutoff with nothing to show and the slot spent.
        pending = [c for c in pending if self._window_allows_stage(campaign, stage_of(c))]

        if not pending:
            self._maybe_finish_campaign(session, campaign)
            return False
        by_id = {c.id: c for c in pending}
        placements = [Placement(c.id, config_cards(campaign, c.config)) for c in pending]

        # A group campaign places a GANG, not a run on one machine: the group is
        # the unit, and the single-machine packer below would put a 2-node config
        # on one box (or refuse it) — the exact deployment the operator did not
        # ask for. Handled entirely separately so the two paths cannot half-apply.
        if campaign.node_group:
            return self._start_gang(session, campaign, pending, by_id, blocked=blocked, busy=busy)

        for machine in self._usable_machines(session, campaign):
            found = self._free_cards_for(
                session, machine, share=bool(campaign.share_machine),
                campaign_id=campaign.id, blocked=blocked, busy=busy,
            )
            if found is None:
                continue
            free, blockers = found
            if machine.gpu_count <= 0:
                chosen, cards = by_id[placements[0].candidate_id], []
            else:
                placement = choose_next(len(free), placements)
                if placement is None:
                    # Wait for it only if something pending fits the machine
                    # at all; a config wider than the box is not a waiter here.
                    if choose_next(machine.gpu_count, placements) is not None:
                        busy.add(machine.id)
                    continue  # nothing pending fits in what is left
                chosen = by_id[placement.candidate_id]
                cards = free[: placement.cards]

            self._create_run(session, campaign, machine, chosen, cards, blockers)
            return True
        return False

    def _free_cards_for(
        self,
        session: Session,
        machine: Machine,
        *,
        share: bool,
        campaign_id: int | None,
        blocked: set[int] | frozenset[int],
        busy: set[int],
    ) -> tuple[list[int], list[Run]] | None:
        """The cards free on this machine for one more run, lowest first, and
        the runs it would sit next to; None, with the machine added to `busy`,
        when it is not to be had now. `campaign_id` is whose admission asks:
        its own reservation does not count against it."""
        if machine.id in blocked and not (
            campaign_id is not None and holds(session, machine, campaign_id)
        ):
            busy.add(machine.id)
            return None
        # Admitted to another campaign whose run is not placed yet: held,
        # exactly as if that run were already here.
        held = reservations_on(session, machine, exclude_campaign=campaign_id)
        if held and (not share or any(not r.share for r in held)):
            busy.add(machine.id)
            return None
        reserved_cards = sum(r.cards for r in held)
        # Cards an allocation holds are taken, and one that does not share
        # holds the whole machine.
        allocated = alloc_book.held_on(session, machine)
        if allocated and not is_node_pool(machine) and (
            not share or any(not row.share_machine for row in allocated)
        ):
            busy.add(machine.id)
            return None
        # Free cards are no use while the cluster's one fixed NodePort is
        # held elsewhere: the run would only wait for it on these cards.
        if port_busy_reason(session, machine, campaign_id=campaign_id):
            busy.add(machine.id)
            return None

        # A machine deployed as part of a live multi-node run is closed to
        # single-node work even on cards the gang is not using: its ranks
        # share the host and the interconnect, and a co-tenant engine would
        # contend for both, which is the skew the gang's measurement cannot
        # afford. The other direction — not placing a gang on a member that
        # is busy — is the group gate. Both are time-scoped: once
        # the gang finishes, the member is an ordinary machine again, so
        # grouping a pair of boxes does not reserve them against the
        # single-node work they do the rest of the night.
        if machine_hosts_live_gang(session, machine.id):
            busy.add(machine.id)
            return None

        live = self._live_runs_on(session, machine)
        if live and not self._may_share(session, share, live, machine):
            busy.add(machine.id)
            return None
        # A container still tearing down holds its cards and port until the
        # janitor confirms it gone — count it alongside live runs so the
        # next placement never lands on hardware that is not yet free.
        blockers = live + self._teardown_pending_on(session, machine)
        # Card occupancy is read per NODE: on a gang's worker the run row
        # carries rank 0's cards, and the worker's own node carries its own.
        # A single-node node mirrors its run, so this is exactly today's
        # answer for every run that exists.
        nodes = self._live_nodes_on(session, machine) + self._teardown_pending_nodes_on(
            session, machine
        )
        # A node that recorded no cards holds an unknown set of them — runs
        # from before per-GPU pinning, and the baseline canary, which
        # measures production while production owns every card. Unknown
        # must read as "all", not "none": read as none, the scheduler
        # placed two experiments on top of a run using the whole machine.
        if machine.gpu_count > 0 and any(not (n.gpu_indices or []) for n in nodes):
            busy.add(machine.id)
            return None

        if machine.gpu_count <= 0:
            # A CPU-only box (the mock/test host) has no cards to divide, so
            # it hosts exactly one run and pins nothing.
            if blockers or held or allocated:
                busy.add(machine.id)
                return None
            return [], blockers
        taken = {index for node in nodes for index in (node.gpu_indices or [])}
        taken |= alloc_book.taken_on(session, machine)
        free = free_indices(machine.gpu_count, taken)
        # Cards a sharing reservation will take are not ours to use.
        return free[: max(0, len(free) - reserved_cards)], blockers

    # ------------------------------------------------------------ jobs

    def _job_machines(self, session: Session, job: Job) -> list[Machine]:
        """The machines a job names that may take work now: ours, handed
        over, not quarantined, not draining, and not a live policy session's
        (that one is its session's for the night, except on a node pool)."""
        machines = session.scalars(
            select(Machine)
            .where(
                Machine.name.in_(list(job.machine_names or []) or [""]),
                Machine.state != MachineState.AWAY.value,
                Machine.needs_attention.is_(False),
            )
            .order_by(Machine.id)
        ).all()
        return [
            m for m in machines
            if accepts_new_work(m)
            and (is_node_pool(m) or not machine_has_live_session(session, m))
        ]

    def place_job(
        self,
        session: Session,
        job: Job,
        *,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        """Place a queued job's run on the first machine it names with the
        cards free (or across its whole node group), as the queue places any
        run. True if it did; otherwise `busy` has the machines it waits for.

        A plugin that chooses the machine itself (the Hub) makes the job on
        that machine and calls this in its own turn in the queue."""
        busy = set() if busy is None else busy
        if job.status != JobStatus.QUEUED.value or job.cancel_requested_at is not None:
            return False
        plan = job_book.plan_for(job)
        world = job_book.cards_of(job)
        if job.node_group:
            return self._place_job_gang(session, job, plan, world, blocked, busy)
        for machine in self._job_machines(session, job):
            found = self._free_cards_for(
                session, machine, share=bool(job.share_machine), campaign_id=None,
                blocked=blocked, busy=busy,
            )
            if found is None:
                continue
            free, blockers = found
            if machine.gpu_count <= 0:
                cards: list[int] = []
            elif len(free) < world:
                if machine.gpu_count >= world:
                    busy.add(machine.id)
                continue
            else:
                cards = free[:world]
            self._create_run(session, plan, machine, None, cards, blockers, job=job)
            return True
        return False

    def _place_allocation_jobs(self, session: Session) -> None:
        """Queued jobs of a held allocation, oldest first, each on the first of
        its machines with enough of the allocation's cards free of its other
        runs. The allocation's cards are its holder's; only the cluster's
        fixed NodePort is waited for, as by any run."""
        for job in session.scalars(
            select(Job).where(
                Job.status == JobStatus.QUEUED.value,
                Job.cancel_requested_at.is_(None),
                Job.allocation_id.is_not(None),
            ).order_by(Job.id)
        ).all():
            if job.mode == JobMode.BENCH.value:
                self._place_on_deployment(session, job)
                continue
            row = session.get(Allocation, job.allocation_id)
            if row is None or row.status != AllocationStatus.HELD.value:
                continue
            plan = job_book.plan_for(job)
            world = job_book.cards_of(job)
            for name, held in (row.held_cards or {}).items():
                machine = session.scalars(select(Machine).where(Machine.name == name)).first()
                if machine is None or port_busy_reason(session, machine):
                    continue
                if not accepts_new_work(machine) or machine.needs_attention:
                    # Draining, away or quarantined: what runs there finishes,
                    # nothing new starts, as on any other path.
                    continue
                live = self._live_runs_on(session, machine)
                blockers = live + self._teardown_pending_on(session, machine)
                mine = [r for r in blockers
                        if r.job_id and (r.job.allocation_id if r.job else None) == row.id]
                if machine.gpu_count <= 0:
                    if mine:
                        continue
                    cards: list[int] = []
                else:
                    used = {i for r in mine for node in nodes_of(session, r.id)
                            for i in (node.gpu_indices or [])}
                    free = [i for i in held if i not in used]
                    if len(free) < world:
                        continue
                    cards = free[:world]
                self._create_run(session, plan, machine, None, cards, blockers, job=job)
                break

    def _place_on_deployment(self, session: Session, job: Job) -> None:
        """A bench job on its deployment: an EXTERNAL run against the engine,
        once it serves and nothing else is benchmarking it (two benchmarks at
        once would measure each other). A deployment that is gone ends it."""
        deployment = session.get(Job, job.deployment_id) if job.deployment_id else None
        engine = job_book.live_run(session, deployment) if deployment is not None else None
        if deployment is None or deployment.status in JOB_TERMINAL or (
            deployment.cancel_requested_at is not None
        ):
            job_book.refuse(session, job, "deployment_gone",
                            f"deployment {job.deployment_id} is no longer up")
            return
        if engine is None or engine.status != RunStatus.SERVING.value:
            return  # still coming up
        busy = session.scalars(
            select(Run.id).where(
                Run.launch_run_id == engine.id,
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            ).limit(1)
        ).first()
        if busy is not None:
            return
        run = Run(
            job_id=job.id,
            benchmark_slug=job.benchmark_slug,
            machine_id=engine.machine_id,
            kind=RunKind.EXTERNAL.value,
            status=RunStatus.HEALTH_CHECK.value,
            endpoint_url=engine.endpoint_url,
            gpu_indices=[],  # the cards are the deployment's
            service_port=0,
            launch_run_id=engine.id,
            started_at=_now(),
        )
        session.add(run)
        session.flush()
        job_book.placed(job, _now())
        self._event(session, "run_scheduled", run_id=run.id, job_id=job.id,
                    payload={"deployment": deployment.id, "engine_run": engine.id,
                             "endpoint": engine.endpoint_url})

    def _place_job_gang(
        self,
        session: Session,
        job: Job,
        plan: job_book.JobPlan,
        world: int,
        blocked: set[int] | frozenset[int],
        busy: set[int],
    ) -> bool:
        """A job across its whole node group, or not at all (_start_gang)."""
        group = session.scalars(
            select(MachineGroup).where(MachineGroup.name == job.node_group)
        ).first()
        if group is None:
            return False
        members = self._gang_members(session, group, None, blocked, busy)
        if members is None:
            return False
        nodes = len(members)
        per_node_capacity = min(machine.gpu_count for machine in members)
        if world < nodes or world % nodes or world // nodes > per_node_capacity:
            return False
        per_node = world // nodes
        node_plan = [(machine, list(range(per_node))) for machine in members]
        port = self._free_port_across(session, plan, members)
        master = members[0]
        dist_port = self._free_dist_port(session, master, exclude={port})
        self._create_run(
            session, plan, master, None, node_plan[0][1], [],
            node_plan=node_plan, service_port=port, dist_port=dist_port,
            node_group=group.name, job=job,
        )
        return True

    def _grant_allocation(
        self,
        session: Session,
        row: Allocation,
        *,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        """Hold the allocation's cards on every machine it names, all at
        once, or nothing: a holder given half its machines cannot use them.
        Its machines it could use but found busy go into `busy`."""
        busy = set() if busy is None else busy
        names = list(row.machine_names or [])
        machines = {m.name: m for m in session.scalars(
            select(Machine).where(Machine.name.in_(names or [""]))
        ).all()}
        cards: dict[str, list[int]] = {}
        waiting: set[int] = set()
        for name in names:
            machine = machines.get(name)
            if machine is not None and 0 < machine.gpu_count < row.cards:
                # Never: waiting would hold every machine it names, for good,
                # against everything queued behind it.
                alloc_book.release_allocation(
                    session, row,
                    reason=f"unplaceable: {name} has {machine.gpu_count} cards, not {row.cards}")
                return False
            if machine is None or not accepts_new_work(machine) or machine.needs_attention:
                return False
            if not is_node_pool(machine) and machine_has_live_session(session, machine):
                # A policy session holds it, between launches too: the
                # allocation waits for it, as a job does.
                waiting.add(machine.id)
                continue
            found = self._free_cards_for(
                session, machine, share=bool(row.share_machine), campaign_id=None,
                blocked=blocked, busy=waiting,
            )
            if found is None:
                continue
            free, _ = found
            if machine.gpu_count > 0 and len(free) < row.cards:
                if machine.gpu_count >= row.cards:
                    waiting.add(machine.id)
                continue
            cards[name] = free[: row.cards] if machine.gpu_count > 0 else []
        if waiting or len(cards) != len(names):
            # Hold every machine it names against later waiters: taking them
            # one by one as they free up would never add up to all of them.
            busy.update(waiting | {m.id for m in machines.values()})
            return False
        alloc_book.grant(session, row, cards)
        for name in names:
            machines[name].state = MachineState.RESERVED.value
        return True

    def _gang_members(
        self,
        session: Session,
        group: MachineGroup,
        campaign_id: int | None,
        blocked: set[int] | frozenset[int],
        busy: set[int] | None,
    ) -> list[Machine] | None:
        """The group's members by rank, when the whole group may take a gang
        now; None otherwise, with the members it waits for in `busy`."""
        ranked = members_by_rank(session, group)
        if len(ranked) < 2:
            # A one-member group is one machine; there is no gang to place.
            return None
        members = [machine for _, machine in ranked]
        if (
            not self._group_is_idle(session, group)
            or any(
                m.id in blocked
                and not (campaign_id is not None and holds(session, m, campaign_id))
                for m in members
            )
            or any(reservations_on(session, m, exclude_campaign=campaign_id) for m in members)
        ):
            # Hold every member it could use: a single-node run slipping onto
            # one as it frees would push the gang back indefinitely.
            if busy is not None and all(
                accepts_new_work(m) and not m.needs_attention
                for m in members
            ):
                busy.update(m.id for m in members)
            return None
        # Defensive: campaign save refuses a non-ssh group, but a machine's
        # substrate can be edited afterwards. Launching N separate k8s
        # Deployments would be N single-node engines, not a gang, so wait rather
        # than mislaunch.
        if any((machine.driver or "ssh_docker") != "ssh_docker" for machine in members):
            logger.info(
                "node group %s spans a non-ssh substrate; multi-node launch is not "
                "implemented for it yet", group.name,
            )
            return None
        return members

    def _start_gang(
        self,
        session: Session,
        campaign: Campaign,
        pending: list[Candidate],
        by_id: dict[int, Candidate],
        *,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        """Place one candidate across the WHOLE node group, or nothing at all.

        A gang is not packed into whatever is free: it takes every member at once
        and exclusively. Its ranks share an interconnect and a host, so a
        co-tenant engine would contend for both — which is exactly the skew the
        measurement cannot afford — and a gang on half its members is not a
        smaller version of the deployment, it is a broken one.

        Waits, rather than falls back: if any member is busy, unleased or not
        handed over, the campaign simply does not start this tick. The members
        stay in the single-node fleet the rest of the time, so waiting for them
        to be free costs the night nothing.
        """
        group = self._group_for_campaign(session, campaign)
        if group is None:
            return False
        members = self._gang_members(session, group, campaign.id, blocked, busy)
        if members is None:
            return False
        nodes = len(members)
        per_node_capacity = min(machine.gpu_count for machine in members)

        fitting: list[tuple[Candidate, int]] = []
        for candidate in pending:
            world = _cards_used(candidate.config)
            # The world must split evenly and fit on every member; a candidate
            # that cannot is invalid, not merely unplaceable, and the validator
            # has already rejected it. Skipping here is the belt to that braces.
            if world < nodes or world % nodes:
                continue
            if world // nodes > per_node_capacity:
                continue
            fitting.append((candidate, world // nodes))
        if not fitting:
            return False
        # Widest per-node first, ties by id: the same rule the single-node packer
        # uses, so a campaign's order is reproducible from the database.
        candidate, per_node = min(fitting, key=lambda pair: (-pair[1], pair[0].id))

        plan = [(machine, list(range(per_node))) for machine in members]
        port = self._free_port_across(session, campaign, members)
        master = members[0]
        dist_port = self._free_dist_port(session, master, exclude={port})
        self._create_run(
            session, campaign, master, candidate, plan[0][1], [],
            node_plan=plan, service_port=port, dist_port=dist_port,
            node_group=group.name,
        )
        return True

    def _free_port_across(
        self, session: Session, campaign: Campaign, machines: list[Machine]
    ) -> int:
        """A service port free on EVERY member.

        sglang binds the same `--port` on each rank, so a port taken on any one
        machine is taken for the whole gang. The single-node allocator cannot see
        that — it knows one host — which is why this exists rather than being a
        parameter of `_free_port`.
        """
        used: set[int] = set()
        for machine in machines:
            for run in self._live_runs_on(session, machine) + self._teardown_pending_on(
                session, machine
            ):
                used.add(run.service_port or (run.campaign.service_port if run.campaign else 0))
        used.discard(0)
        port = campaign.service_port
        for _ in range(256):
            if port not in used and not 30000 <= port <= 32767:
                return port
            port += 1
        return campaign.service_port  # give up; the driver's pre-check will refuse

    def _free_dist_port(
        self, session: Session, master: Machine, exclude: set[int] | None = None
    ) -> int:
        """A rendezvous port free on the master.

        Only the master needs it — that is where every rank dials — but it must
        not collide with the gang's own service port or with anything a live
        co-tenant holds there. 0 is not a valid answer: an absent rendezvous
        would launch the ranks into a rendezvous that never happens.
        """
        used = set(exclude or ())
        for run in self._live_runs_on(session, master) + self._teardown_pending_on(
            session, master
        ):
            if run.dist_port:
                used.add(run.dist_port)
            if run.service_port:
                used.add(run.service_port)
        port = DIST_PORT_BASE
        for _ in range(256):
            if port not in used and not 30000 <= port <= 32767:
                return port
            port += 1
        return DIST_PORT_BASE

    def _create_run(
        self,
        session: Session,
        campaign: Campaign | job_book.JobPlan,
        machine: Machine,
        candidate: Candidate | None,
        cards: list[int],
        blockers: list[Run],
        *,
        node_plan: list[tuple[Machine, list[int]]] | None = None,
        service_port: int | None = None,
        dist_port: int = 0,
        node_group: str = "",
        job: Job | None = None,
    ) -> None:
        """A run of a campaign's candidate, or of a job (`campaign` is then the
        job's plan and there is no candidate)."""
        for member, _ in (node_plan or [(machine, cards)]):
            member.state = MachineState.RESERVED.value
        run = Run(
            campaign_id=campaign.id if job is None else None,
            candidate_id=candidate.id if candidate is not None else None,
            job_id=job.id if job is not None else None,
            kind=(RunKind.DEPLOYMENT.value
                  if job is not None and job.mode == JobMode.DEPLOY.value
                  else RunKind.EXPERIMENT.value),
            # The benchmark a job runs is its own, recorded like its files.
            benchmark_slug=job.benchmark_slug if job is not None else "",
            machine_id=machine.id,
            status=RunStatus.PENDING.value,
            gpu_indices=cards,
            service_port=(
                service_port if service_port is not None
                else self._free_port(campaign, blockers)
            ),
            dist_port=dist_port,
            node_group=node_group,
            # The campaign's files, recorded on the run like its image: what it
            # mounted is part of what it measured.
            files=dict(campaign.files or {}),
            started_at=_now(),
        )
        if candidate is not None:
            candidate.status = CandidateStatus.EXHAUSTED.value
        session.add(run)
        session.flush()
        run.container_name = f"autotune-run-{run.id}"
        if job is not None:
            job_book.placed(job, _now())
        # The mapper event wrote rank 0 from the run's master columns above. A
        # gang's WORKERS are the machines `runs.machine_id` does not name, so they
        # are explicit rows — and they are what every "which machines does this
        # run occupy" query reads, including the exclusivity rule.
        for rank, (member, member_cards) in enumerate(node_plan or []):
            if rank == 0:
                continue
            session.add(
                RunNode(
                    run_id=run.id,
                    machine_id=member.id,
                    rank=rank,
                    is_master=False,
                    gpu_indices=list(member_cards),
                    service_port=run.service_port,
                    container_name=f"autotune-run-{run.id}-r{rank}",
                    status=RunStatus.PENDING.value,
                )
            )
        self._event(
            session,
            "run_scheduled",
            campaign_id=run.campaign_id,
            run_id=run.id,
            job_id=run.job_id,
            payload={
                "machine": machine.name,
                "config": candidate.config if candidate is not None else {},
                "config_id": job.config_id if job is not None else None,
                "gpus": cards,
                "port": run.service_port,
                "sharing_with": [r.id for r in blockers],
                # A gang's plan, so the audit trail says which boxes were taken
                # together rather than only which one is the master.
                "nodes": [member.name for member, _ in (node_plan or [])],
                "dist_port": dist_port,
                "node_group": node_group,
            },
        )

    def _release_queued_while_paused(self, session: Session) -> None:
        """A paused campaign gives back its place in the cluster's queue.

        On a shared GPU cluster an unplaced run is pure demand: a pod sitting in
        the scheduler's queue, competing with production for the next card that
        frees. Pausing is how a human says "prod needs the cluster back", so
        holding that queue slot is the one thing a paused campaign should not do.
        The run is withdrawn, its candidate goes back to the pool, and resuming
        re-submits it — nothing is lost, because an unplaced pod has done no
        work and holds no hardware.

        Two deliberate limits:

        - Only the UNPLACED. A pod the scheduler has already bound to a node is
          not competing for cards any more, it won them — killing it would throw
          away a model load that may be minutes from ready. `placement()`
          answers this per substrate, and answers "placed" for anything it
          cannot tell, so an unreadable cluster costs us nothing.
        - Only what a scheduler can queue. ssh_docker has no queue to leave, and
          "pause means frozen" is a hard-earned rule there (node-85, 2026-08-19):
          a pause must leave the box exactly as it is. The default `placement()`
          says "placed", so those machines are untouched without naming them.
        """
        paused = session.scalars(
            select(Campaign).where(Campaign.status == CampaignStatus.PAUSED.value)
        ).all()
        for campaign in paused:
            runs = session.scalars(
                select(Run).where(
                    Run.campaign_id == campaign.id,
                    Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
                )
            ).all()
            for run in runs:
                if run.kind in (RunKind.BASELINE.value, RunKind.EXTERNAL.value):
                    continue  # not ours to withdraw
                if (
                    run.status == RunStatus.PENDING.value
                    and run.waiting_for == WaitingFor.NODE_PORT
                    and run.kind != RunKind.POLICY_LAUNCH.value
                ):
                    # Placed, never launched, waiting for the cluster's port:
                    # it holds the port and its cards for a campaign a human
                    # has stopped. Nothing was started, so nothing is lost.
                    self._release_to_queue(session, run)
                    continue
                try:
                    spec = self._spec_for(session, run)
                    driver = self._driver_for(spec.machine)
                    # Ask whether this substrate HAS a queue before touching it:
                    # attach() is an ssh round-trip on a bare-metal box, and a
                    # paused campaign would otherwise pay one per run per tick
                    # to be told the same thing forever. A driver that never
                    # overrode placement() cannot queue, by construction.
                    if type(driver).placement is DeploymentDriver.placement:
                        continue
                    handle = driver.attach(spec)
                    if handle is None or driver.placement(handle) != "queued":
                        continue
                except Exception:
                    logger.exception("placement check for run %d failed", run.id)
                    continue
                self._release_to_queue(session, run)

    def _release_to_queue(self, session: Session, run: Run) -> None:
        """Withdraw a run and put its candidate back, charging it nothing.

        Distinct from a failure in the one way that matters: `_requeue_if_
        infrastructure` counts a candidate's past runs to bound its retries, and
        a run WE took back says nothing about whether the config can work. Left
        uncounted, pausing three times would otherwise exhaust a candidate that
        has never once been tried.
        """
        run.failure_class = RELEASED
        self._finish(
            session, run, RunStatus.KILLED,
            error="withdrawn while the campaign was paused; the cluster queue slot "
                  "was given back and this candidate will be submitted again on resume",
        )
        run.candidate.status = CandidateStatus.VALID.value
        self._event(
            session, "run_released_to_queue",
            campaign_id=run.campaign_id, run_id=run.id,
            payload={"candidate_id": run.candidate_id, "reason": "campaign_paused"},
        )
        logger.info(
            "withdrew queued run %d (candidate %d) — campaign paused",
            run.id, run.candidate_id,
        )

    def _live_runs_on(self, session: Session, machine: Machine) -> list[Run]:
        """Runs occupying this machine, whether as master or as a worker.

        Membership now comes from `run_nodes`, not `runs.machine_id`: a gang's
        worker machines are occupied by a run whose `machine_id` points at the
        master, and a query on the run row alone would see those machines as
        free. For a single-node run — every run until multi-node launches — the
        rank-0 node aliases `machine_id`, so the answer is identical.
        """
        return live_runs_on(session, machine)

    def _teardown_pending_on(self, session: Session, machine: Machine) -> list[Run]:
        """Terminal runs on this machine whose container is not yet confirmed
        gone. Finished for every other purpose, but still holding their cards
        and port until the janitor sees them vanish — so a placement never
        lands on hardware a dying container has not released."""
        return teardown_pending_on(session, machine)

    def _live_nodes_on(self, session: Session, machine: Machine) -> list[RunNode]:
        """The live NODES on this machine — what its cards and port are held by.

        The card math needs the node's own `gpu_indices`, not the run's: on a
        gang's worker those are different (rank 0's cards live in the run row),
        and reading the run's would under-count the worker's occupancy.
        """
        return list(
            session.scalars(
                select(RunNode)
                .join(Run, Run.id == RunNode.run_id)
                .where(
                    RunNode.machine_id == machine.id,
                    Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
                )
            ).all()
        )

    def _teardown_pending_nodes_on(self, session: Session, machine: Machine) -> list[RunNode]:
        """`_teardown_pending_on` at node granularity, for the same card math."""
        return list(
            session.scalars(
                select(RunNode)
                .join(Run, Run.id == RunNode.run_id)
                .where(
                    RunNode.machine_id == machine.id,
                    Run.teardown_pending.is_(True),
                )
            ).all()
        )

    def _may_share(
        self, session: Session, share: bool, live: list[Run], machine: Machine
    ) -> bool:
        """Both sides must opt in: a campaign that wants the machine to itself
        gets it, and never has someone else's run land on top of it. A node
        pool is always shared: nobody has it to themselves, and the scheduler
        keeps pods off each other's cards."""
        if is_node_pool(machine):
            return True
        if not share:
            return False
        return all(job_book.shares(session, run) for run in live)

    def _free_port(
        self, campaign: Campaign, live: list[Run], reserved: set[int] | None = None
    ) -> int:
        """A port no live run on this machine already holds.

        Co-tenants share the host network namespace, so the campaign's single
        configured port cannot serve two engines at once. A run that predates
        per-run ports recorded 0 but is listening on its campaign's configured
        port — take that as its port rather than as "no port". `reserved` adds
        ports promised to someone who has not launched on them yet (a policy
        session's block on a shared box).
        """
        used = {
            run.service_port or (run.campaign.service_port if run.campaign else 0)
            for run in live
        }
        used |= set(reserved or ())
        used.discard(0)
        port = campaign.service_port
        for _ in range(256):
            # 30000-32767 is the k8s NodePort range: kube-proxy hijacks it on
            # the node IP, leaving the engine reachable only from localhost.
            if port not in used and not 30000 <= port <= 32767:
                return port
            port += 1
        return campaign.service_port  # give up; the driver's pre-check will refuse

    def _campaign_baseline(
        self, session: Session, campaign: Campaign, machine: Machine | None = None
    ) -> Baseline | None:
        """The production reference for what this campaign tunes, resolved by
        card type."""
        return resolve_baseline(
            session, campaign.served_model_name, campaign.engine,
            self._campaign_card_type(session, campaign, machine),
        )

    def _campaign_card_type(
        self, session: Session, campaign: Campaign, machine: Machine | None = None
    ) -> str:
        """A machine pins the card type; without one, the first usable
        machine's does — a campaign's machines are one card type in practice."""
        if machine is not None and machine.gpu_type:
            return machine.gpu_type
        return next(
            (m.gpu_type for m in self._usable_machines(session, campaign) if m.gpu_type), ""
        )

    def _has_baseline_candidate(
        self, session: Session, campaign: Campaign, stage: str
    ) -> bool:
        """Has this campaign already got every baseline for `stage` — measured
        in place or relaunched, run or still pending? Created once per stage
        (twice for a latency campaign: `baseline_repeats`)."""
        return self._baseline_count(session, campaign, stage) >= baseline_repeats(
            _stage_objective(campaign, stage))

    def _baseline_count(self, session: Session, campaign: Campaign, stage: str) -> int:
        candidates = session.scalars(
            select(Candidate).where(Candidate.campaign_id == campaign.id)
        ).all()
        return sum(1 for c in candidates if is_baseline_candidate(c) and stage_of(c) == stage)

    def _add_baselines(
        self, session: Session, campaign: Campaign, baseline: Baseline, kind: str, stage: str
    ) -> int:
        """Add the baselines `stage` still lacks; returns how many."""
        have = self._baseline_count(session, campaign, stage)
        want = baseline_repeats(_stage_objective(campaign, stage))
        for repeat in range(have + 1, want + 1):
            self._add_baseline_candidate(session, campaign, baseline, kind, repeat=repeat)
        return max(0, want - have)

    def _add_baseline_candidate(
        self, session: Session, campaign: Campaign, baseline: Baseline, kind: str,
        repeat: int = 1,
    ) -> Candidate:
        """A baseline the pipeline launches and measures itself, at one stage.

        `is_baseline` is what keeps it out of the search's own ranking (it is the
        reference, not a competitor) while the leaderboard reads it as that
        stage's anchor. `kind` places the stage: SEARCH screens, VERIFICATION
        verifies."""
        candidate = Candidate(
            campaign_id=campaign.id,
            config=dict(baseline.engine_args or {}),
            config_hash=f"baseline-{kind}-{baseline.id}" + (f"-{repeat}" if repeat > 1 else ""),
            kind=kind,
            is_baseline=True,
            status=CandidateStatus.VALID.value,
        )
        session.add(candidate)
        session.flush()
        self._event(
            session, "baseline_relaunch_scheduled", campaign_id=campaign.id,
            payload={"baseline_id": baseline.id, "stage": stage_of(candidate),
                     "config": candidate.config, "repeat": repeat},
        )
        return candidate

    def _ensure_relaunch_baseline(self, session: Session, campaign: Campaign) -> None:
        """Measure the baseline by relaunching it. One screen baseline now; the
        verify baseline is added with the shortlist in `_schedule_verification`,
        once there is a dataset to pin."""
        if not campaign.run_baseline_canary:
            return
        if self._has_baseline_candidate(session, campaign, SCREEN):
            return
        baseline = self._campaign_baseline(session, campaign)
        if baseline is None:
            return
        self._add_baselines(session, campaign, baseline, CandidateKind.SEARCH.value, SCREEN)

    # --------------------------------------------------------------- advance

    def _advance_runs(self, session: Session) -> None:
        live_runs = session.scalars(
            select(Run).where(Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]))
        ).all()
        for run in live_runs:
            try:
                self._advance_one(session, run)
            except Exception as exc:  # one bad run must not stall the fleet
                logger.exception("advancing run %d failed", run.id)
                # Put the traceback ON THE RUN, not only in the worker log:
                # otherwise the UI shows a dead run with no explanation and
                # diagnosing it needs shell access to the platform host.
                self._fail(session, run, "supervisor_error", _crash_detail(exc))

    def _advance_one(self, session: Session, run: Run) -> None:
        # EXTERNAL rides the baseline path on purpose: both measure an endpoint
        # the platform did not launch — health-check, bench, never tear down.
        if run.kind in (RunKind.BASELINE.value, RunKind.EXTERNAL.value):
            self._advance_baseline(session, run)
            return

        spec = self._spec_for(session, run)
        driver = self._driver_for(spec.machine)

        if run.status == RunStatus.PENDING.value:
            # The cluster's one fixed NodePort, held by a run on any machine of
            # it: wait as for cards, rather than have k8s refuse the Service.
            machine = session.get(Machine, run.machine_id) if run.machine_id else None
            held = port_busy_reason(session, machine, exclude_run=run.id) if machine else None
            if held:
                self._note_placement(session, run, held, WaitingFor.NODE_PORT)
                return
            try:
                if spec.files and not getattr(driver, "mounts_files", False):
                    # Refused at the request already; a driver changed since.
                    raise RuntimeError(
                        f"the {driver.name} launch driver cannot mount files into an engine"
                    )
                handle, launch_commands = driver.launch_nodes(spec)
            except LaunchDeferred as exc:
                # On its way (an image still pulling onto the machine, the
                # cluster's port still held): the run keeps its cards and says
                # what it waits for; the next tick tries again.
                self._note_placement(session, run, str(exc), exc.waiting_for)
                if exc.waiting_for == WaitingFor.NODE_PORT and exc.holder_run:
                    self._reclaim_orphan_port(session, run, driver, exc)
                return
            except RuntimeError as exc:
                # e.g. port already in use, docker run rejected — classify from
                # the error text so the search sees a meaningful failure class.
                self._fail(session, run, classify_failure(str(exc)), str(exc)[:2000])
                return
            # The run keeps the MASTER's command; every rank's own command is
            # recorded on its node row, which is what makes a gang reproducible
            # node by node (the run row's single text column cannot hold them).
            run.launch_command = launch_commands[0] if launch_commands else ""
            self._record_node_launches(session, run, spec, launch_commands)
            run.endpoint_url = handle.endpoint_url
            # Waited for the port or its image, it has them now: placed. One the
            # cluster then holds for cards waits again, as that.
            self._note_placement(session, run, "")
            self._transition(session, run, RunStatus.LAUNCHING)
            return

        handle = driver.attach(spec)
        if run.status in (RunStatus.LAUNCHING.value, RunStatus.WAITING_READY.value):
            if handle is None:
                self._fail(session, run, "gone", "container disappeared")
                return
            state = driver.state(handle)
            if state == DeploymentState.READY:
                # Adopt the endpoint from the now-ready handle. Some substrates
                # publish the reachable URL only once the workload is up (the
                # k8s operator sets status.endpoint when it goes Ready), so the
                # value captured at launch was a placeholder; attach() re-resolved
                # it above. Harmless where the endpoint was already final (ssh,
                # k8s deployment mode) — attach returns the same URL.
                if handle.endpoint_url:
                    run.endpoint_url = handle.endpoint_url
                # A run that was waiting for cards and came up between two
                # ticks: it was placed, so say so before it moves on.
                self._note_placement(session, run, "")
                # Exactly once, while the container is definitely alive: after
                # teardown there is nothing left to ask, and asking every tick
                # would put an ssh round-trip on the readiness poll.
                self._snapshot_environment(run, handle)
                self._transition(session, run, RunStatus.HEALTH_CHECK)
            elif state == DeploymentState.CRASHED:
                self._capture_failure(session, run, handle)
            else:
                # Two clocks: a cold image pull gets a generous budget, the
                # model load a tighter one from when its container started — so a
                # slow first pull no longer trips a false ready_timeout.
                timed_out, why, waiting = self._startup_timed_out(run, driver, handle)
                if timed_out:
                    self._capture_failure(
                        session, run, handle, failure_class="ready_timeout", error=why,
                    )
                else:
                    # Queued for cards, or no longer queued — either way say so
                    # before the status transition, so a run that has been
                    # waiting since 19:40 reads as waiting and not as a launch
                    # that has been LAUNCHING for three hours.
                    self._note_placement(
                        session, run, waiting, WaitingFor.CARDS if waiting else "",
                    )
                    if run.status == RunStatus.LAUNCHING.value:
                        self._transition(session, run, RunStatus.WAITING_READY)
                # STARTING within budget → keep waiting

        elif run.status == RunStatus.HEALTH_CHECK.value:
            campaign = plan_of(run)
            outcome = self._health_outcome(run, campaign.served_model_name)
            if outcome is None:
                return
            self._record_result(session, run, "health", outcome)
            if outcome.status != EvalStatus.PASSED:
                # A config that broke the model's output is told apart from an
                # engine that is merely down: the policy learns from it.
                why = (outcome.raw or {}).get("failure_class") or "health_check"
                self._fail(session, run, why, outcome.error)
                return
            if run.kind in HELD_KINDS:
                # A delegated launch (or a workspace's deployment) is FOR the
                # policy (the agent), not for a benchmark:
                # healthy means hold it here until released. Benchmarks of it
                # are separate EXTERNAL runs pointed at this endpoint.
                if handle is not None:
                    run.engine_incarnation = driver.incarnation(handle) or ""
                self._transition(session, run, RunStatus.SERVING)
                return
            try:
                bench_ref = self.bench.start(
                    run.endpoint_url,
                    campaign.served_model_name,
                    self._bench_context(run),
                )
            except EvaluatorBusy as exc:
                # Quota/cordon — the config is fine, the platform is busy.
                # Stay in HEALTH_CHECK and try again next tick.
                logger.info("run %d waiting for the benchmark platform: %s", run.id, exc)
                return
            except EvaluatorRejected as exc:
                # The benchmark platform refused this endpoint (preflight) —
                # that is a verdict on the run, not a transient condition.
                self._fail(session, run, "bench_preflight", str(exc)[:2000])
                return
            run.llmbench_submission_id = bench_ref
            self._transition(session, run, RunStatus.BENCHING)

        elif run.status == RunStatus.BENCHING.value:
            outcome = self.bench.poll(run.llmbench_submission_id)
            if outcome.status == EvalStatus.RUNNING:
                _note_progress(run, outcome)
                return
            self._record_result(session, run, "llmbench", outcome)
            if outcome.status == EvalStatus.PASSED:
                self._finish(session, run, RunStatus.SUCCEEDED)
            else:
                # The engine may have died under load — save its log before
                # _fail's teardown removes the only copy.
                self._capture_engine_log(session, run)
                self._fail(session, run, _bench_failure_class(outcome), outcome.error)

        elif run.status == RunStatus.SERVING.value:
            # Held for a policy. Release turns into a clean SUCCEEDED (the run
            # did its job even though nothing benched under this id); a crash
            # is classified like any other so the policy can learn from it.
            if run.release_requested_at is not None:
                self._finish(session, run, RunStatus.SUCCEEDED)
                return
            if handle is None:
                self._fail(session, run, "gone", "engine container disappeared while serving")
                return
            if driver.state(handle) == DeploymentState.CRASHED:
                self._capture_failure(session, run, handle)
                return
            # A substrate that restarts a dead engine (a Deployment) serves
            # again under the same name, so the engine never reads CRASHED: it
            # is a new process, cold, and not the one launched and measured.
            if run.engine_incarnation:
                now = driver.incarnation(handle)
                if now is not None and now != run.engine_incarnation:
                    self._fail_restarted(session, run, driver, handle, now)

    def _health_outcome(self, run: Run, served_model: str) -> EvalOutcome | None:
        """The run's health check: started on the first tick that asks, its
        outcome on the tick it is done, None in between. Up to
        health_probe_timeout_seconds pass in between; the ticks go on."""
        ref = self._health_refs.get(run.id)
        if ref is None:
            ref = self.health.start(run.endpoint_url, served_model, {"run_id": run.id})
            self._health_refs[run.id] = ref
        outcome = self.health.poll(ref)
        if outcome.status == EvalStatus.RUNNING:
            return None
        del self._health_refs[run.id]
        return outcome

    def _fail_restarted(self, session: Session, run: Run, driver, handle, now: str) -> None:
        """A serving engine came back as a new process. Which way decides
        whose fault it was: a process that exited and was restarted in its pod
        died (of its config, as far as anyone can tell); a pod replaced by the
        cluster was moved, and the config is blameless."""
        if restart_kind(run.engine_incarnation, now) == "replaced":
            self._capture_failure(
                session, run, handle, failure_class="engine_replaced",
                error="the engine's pod was replaced while serving (deleted, evicted or "
                "preempted by the cluster), so it is no longer the engine that was launched; "
                "the config is not to blame",
            )
            return
        code, oom = driver.exit_info(handle)
        log_text = ""
        try:
            log_text = driver.logs(handle, tail=self.settings.log_lines)
        except Exception:
            logger.exception("log read for restarted run %d failed", run.id)
        cause = "oom" if oom else classify_failure(log_text)
        if cause == "unknown":
            cause = classify_exit(code, oom) or "engine_crashed"
        how = f"exit code {code}" if code is not None else "exit code not reported"
        self._capture_failure(
            session, run, handle, failure_class=cause,
            error=f"the engine process exited while serving ({how}"
            f"{', OOM-killed' if oom else ''}) and the cluster restarted it",
        )

    def _advance_baseline(self, session: Session, run: Run) -> None:
        """A run against an endpoint the platform did not launch: health-check
        then benchmark it. No launch, no teardown."""
        campaign = plan_of(run)
        served_model = campaign.served_model_name

        if run.status == RunStatus.HEALTH_CHECK.value:
            outcome = self._health_outcome(run, served_model)
            if outcome is None:
                return
            if outcome.status != EvalStatus.PASSED and _looks_unreachable(outcome.error):
                # Nothing is listening yet — an engine that has just come up
                # loads its weights for minutes. Wait, as an experiment waiting
                # for readiness would, rather than fail inside one tick.
                if not self._ready_timed_out(run):
                    logger.info(
                        "baseline run %d: %s not answering yet, waiting",
                        run.id, run.endpoint_url,
                    )
                    return
                self._record_result(session, run, "health", outcome)
                self._fail(
                    session, run, "endpoint_unreachable",
                    f"nothing answering at {run.endpoint_url} after "
                    f"{self._ready_minutes(run)} min: {outcome.error}",
                )
                return
            self._record_result(session, run, "health", outcome)
            if outcome.status != EvalStatus.PASSED:
                # It answered, and answered badly — the handed-over service is
                # unhealthy, which is a fact worth knowing before the night.
                self._fail(session, run, "endpoint_unhealthy", outcome.error)
                return
            try:
                bench_ref = self.bench.start(
                    run.endpoint_url, served_model, self._bench_context(run)
                )
            except EvaluatorBusy as exc:
                logger.info("baseline run %d waiting for the platform: %s", run.id, exc)
                return
            except EvaluatorRejected as exc:
                self._fail(session, run, "bench_preflight", str(exc)[:2000])
                return
            run.llmbench_submission_id = bench_ref
            self._transition(session, run, RunStatus.BENCHING)

        elif run.status == RunStatus.BENCHING.value:
            outcome = self.bench.poll(run.llmbench_submission_id)
            if outcome.status == EvalStatus.RUNNING:
                _note_progress(run, outcome)
                return
            self._record_result(session, run, "llmbench", outcome)
            if outcome.status == EvalStatus.PASSED:
                self._finish(session, run, RunStatus.SUCCEEDED)
            else:
                self._fail(session, run, _bench_failure_class(outcome), outcome.error)

    # --------------------------------------------------------------- enforce

    def _enforce_windows(self, session: Session) -> None:
        live_runs = session.scalars(
            select(Run).where(Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]))
        ).all()
        why: dict[int, str] = {}
        for run in live_runs:
            if run.job_id is not None:
                self._enforce_job(session, run)
                continue
            if run.campaign is None:
                continue
            window_end = _as_utc(run.campaign.window_end)
            if window_end is not None and _now() >= window_end:
                if run.llmbench_submission_id:
                    self.bench.cancel(run.llmbench_submission_id)
                timing.record_cut(session, run, stage_of_run(run), _now())
                # A window a plugin shut to stop the campaign (a Hub abort) is
                # a stop, not the clock: say which.
                if run.campaign_id not in why:
                    why[run.campaign_id] = (
                        stop_reason(session, run.campaign) or "window cutoff"
                    )
                self._finish(session, run, RunStatus.KILLED, error=why[run.campaign_id])

    def _enforce_job(self, session: Session, run: Run) -> None:
        """Stop a job's run at its job's deadline, or when the job is
        cancelled; jobs.sync then ends the job."""
        job = run.job
        if job is None:
            return
        deadline = _as_utc(job.deadline)
        if job.cancel_requested_at is not None:
            error = "cancelled"
        elif deadline is not None and _now() >= deadline:
            error = f"the job's {job.max_minutes}-minute limit ran out"
        else:
            return
        if run.llmbench_submission_id:
            self.bench.cancel(run.llmbench_submission_id)
        self._finish(session, run, RunStatus.KILLED, error=error)

    # --------------------------------------------------------------- helpers

    def _bench_context(self, run: Run) -> dict:
        """Metadata for the benchmark platform: what config is under test and
        on what hardware (the latter drives card-normalized metrics there)."""
        campaign = plan_of(run)
        config = config_of(run)
        stage = stage_of_run(run)
        config_summary = " ".join(f"{k}={v}" for k, v in sorted(config.items()))
        if run.job is not None:
            config_summary = f"config {run.job.config.config_hash[:20]}"
        label = "BASELINE" if run.kind == RunKind.BASELINE.value else "autotune"
        if stage == VERIFY:
            label = "VERIFY"
        context: dict = {
            # Per stage, not per campaign: the whole point of the second stage
            # is that it is a different, more expensive benchmark.
            # A probe names its own; None -> the platform default.
            "benchmark_slug": run.benchmark_slug or _benchmark_slug(campaign, stage) or None,
            "description_summary": f"{label} run {run.id}: {config_summary}"[:100],
            "description_detail": (
                "Automated tuning run from the LLM AutoTune platform.\n\n"
                + (f"- job: #{run.job_id}\n" if run.job_id is not None
                   else f"- campaign: {campaign.name} (#{campaign.id})\n")
                + f"- engine: {campaign.engine}\n"
                f"- image: {campaign.image}\n"
                f"- model: {campaign.model_path}\n"
                f"- config: `{config}`\n"
                f"- launch command: `{run.launch_command}`\n"
            ),
        }
        if run.machine is not None:
            # Cards the CONFIG actually uses, not the whole box: the platform's
            # card-normalized metrics are only comparable across tp/dp/pp
            # variants if each is credited with the GPUs it occupies. A baseline
            # now carries production's real engine args, so it is counted the
            # same way as any candidate — no special case.
            cards = config_cards(campaign, config)
            # `cards` is the config's WORLD size (tp×dp×pp), which is the whole
            # deployment for a single node and the total across the gang for a
            # multi-node one. LLMBench card-normalizes per machine, so the two
            # numbers it gets are the per-node width and the node count — for a
            # single-node run that is (cards, 1), exactly as before.
            session = Session.object_session(run)
            # A benchmark of a held engine runs on that engine's nodes.
            engine_run = run.launch_run_id or run.id
            machine_count = len(nodes_of(session, engine_run)) if session is not None else 1
            machine_count = max(1, machine_count)
            context["hardware"] = {
                "cards_per_machine": max(1, cards // machine_count)
                if cards else (run.machine.gpu_count or None),
                "machine_count": machine_count,
                "card_type": run.machine.gpu_type or None,
            }
        # Who the submission is listed under on LLMBench, and the way back: a
        # row on its leaderboard should lead to the campaign that produced it.
        session = Session.object_session(run)
        owner = None
        if session is not None and campaign.owner_id:
            owner = session.get(User, campaign.owner_id)
        if run.job is not None and run.job.created_by:
            context["contributor"] = f"autotune:{run.job.created_by}"
        else:
            context["contributor"] = f"autotune:{owner.username}" if owner else "autotune"
        ui = self.settings.public_ui_url.rstrip("/")
        if ui and run.job_id is None:
            context["source_url"] = f"{ui}/campaigns/{campaign.id}"
        # What plugins add to the submission (`Plugin.submission_extras`): a
        # different listing name or way back, or fields of their own.
        if session is not None:
            for plugin in plugins.enabled():
                if plugin.submission_extras is None:
                    continue
                try:
                    extra = dict(plugin.submission_extras(session, run, dict(context)) or {})
                except Exception:
                    logger.exception("plugin %s: submission extras failed", plugin.name)
                    continue
                for key in ("contributor", "source_url"):
                    if key in extra:
                        context[key] = extra.pop(key)
                context.setdefault("extra_body", {}).update(extra)
        return context

    def _node_assignments(self, session: Session, run: Run) -> list[NodeAssignment]:
        """The run's node plan, master first, rebuilt from `run_nodes`.

        Rebuilt rather than remembered: this is what a worker restart re-attaches
        with, so it has to come from the database alone. Falls back to the run's
        own master columns when the node table has nothing (a run created before
        the binding existed, or a test that inserts a Run directly with the
        mapper event disabled).
        """
        assignments: list[NodeAssignment] = []
        for node in nodes_of(session, run.id):
            machine = session.get(Machine, node.machine_id) if node.machine_id else None
            if machine is None:
                continue
            info = self._machine_info(machine)
            assignments.append(
                NodeAssignment(
                    machine=info,
                    gpu_indices=list(node.gpu_indices or []),
                    rank=node.rank,
                    container_name=node.container_name
                    or f"autotune-run-{run.id}"
                    + ("" if node.rank == 0 else f"-r{node.rank}"),
                    data_host=info.interior_host,
                )
            )
        if assignments:
            return assignments
        if run.machine is None:
            return []
        info = self._machine_info(run.machine)
        return [
            NodeAssignment(
                machine=info,
                gpu_indices=list(run.gpu_indices or []),
                rank=0,
                container_name=run.container_name or f"autotune-run-{run.id}",
                data_host=info.interior_host,
            )
        ]

    def _group_for_run(self, session: Session, run: Run) -> MachineGroup | None:
        if not run.node_group:
            return None
        return session.scalars(
            select(MachineGroup).where(MachineGroup.name == run.node_group)
        ).first()

    def _spec_for(self, session: Session, run: Run) -> LaunchSpec:
        # A campaign's run launches its campaign with the candidate's config
        # applied; a job's run launches its job's config record (jobs.py).
        campaign = plan_of(run)
        config = config_of(run)
        machine = run.machine
        assert machine is not None
        nodes = self._node_assignments(session, run)
        master_info = nodes[0].machine if nodes else self._machine_info(machine)
        # The group is the fabric authority: its env and mounts apply to every
        # rank, and its NCCL settings win over a campaign's because they describe
        # the interconnect the boxes are actually wired with.
        # The config's own `env.<NAME>` keys go over the campaign's env; the
        # group's fabric settings still win over both.
        stored = base_recipe(campaign)
        # Every run carries its recipe: the LLMService driver launches it as
        # is. The flat fields below are for the drivers that take them
        # (ssh_docker, the Deployment kind), which apply flags and env only.
        recipe = run_recipe(campaign, config, run.image or "")
        if stored is not None:
            engine_args, config_env = dict(recipe.flags()), dict(recipe.env())
            # The chart renders the context length from `model.contextLength`;
            # a driver that takes flags passes it as the engine's own flag.
            context = str((recipe.values.get("model") or {}).get("contextLength") or "")
            if context and not CONTEXT_FLAGS & set(engine_args):
                engine_args["max_model_len" if recipe.engine == "vllm" else "context_length"] = (
                    context
                )
        else:
            flat, _ = split_flat(config)
            engine_args, config_env = split_env(flat)
        env = {**(campaign.extra_env or {}), **config_env}
        volumes = dict(campaign.extra_volumes or {})
        group = self._group_for_run(session, run)
        if group is not None:
            env.update(group.extra_env or {})
            env.update(group.nccl_env or {})
            volumes = merge_volumes(volumes, group.extra_volumes or {})
        if len(nodes) > 1:
            # A gang needs TWO process groups on the same fabric, and the second
            # one is easy to forget: torch's Gloo backend rendezvouses on the
            # socket interface, and with nothing set it resolves the container
            # hostname — which every box here maps to loopback in /etc/hosts
            # (`127.0.1.1 <hostname>`), so rank 0's Gloo store is unreachable and
            # the workers die with `connectFullMesh failed`. NCCL_SOCKET_IFNAME
            # already names the right NIC for the NCCL store; Gloo wants the
            # same answer, so copy it unless the operator set Gloo explicitly.
            ifname = str(env.get("NCCL_SOCKET_IFNAME") or "").strip()
            if ifname and not str(env.get("GLOO_SOCKET_IFNAME") or "").strip():
                env["GLOO_SOCKET_IFNAME"] = ifname
        dist_port = run.dist_port or 0
        return LaunchSpec(
            run_id=run.id,
            machine=master_info,
            engine=recipe.engine if stored is not None else campaign.engine,
            # (1.9) a policy's launch may name another of the campaign's images
            image=run.image or (recipe.image if stored is not None else campaign.image),
            model_path=campaign.model_path,
            served_model_name=(
                recipe.served_name if stored is not None else campaign.served_model_name
            ),
            recipe=recipe.model_dump(),
            chart_version=(campaign.chart_version or "") if stored is not None else "",
            engine_args=engine_args,
            gpu_indices=list(nodes[0].gpu_indices) if nodes else list(run.gpu_indices or []),
            port=run.service_port or campaign.service_port,
            env=env,
            volumes=volumes,
            files=dict(run.files or {}),
            nodes=nodes,
            nnodes=max(1, len(nodes)),
            allowed_nodes=list(campaign.node_names or []),
            dist_port=dist_port,
            # Only a gang has a rendezvous. A single-node run with a leftover
            # dist_port must not be handed an address nothing is listening on.
            dist_init_addr=(
                f"{master_info.interior_host}:{dist_port}"
                if dist_port and len(nodes) > 1
                else ""
            ),
        )

    def _record_node_launches(
        self, session: Session, run: Run, spec: LaunchSpec, commands: list[str]
    ) -> None:
        """Write each rank's container name, endpoint and exact command onto its
        node row.

        `commands` aligns with `spec.nodes` sorted by rank by construction —
        that is the order `launch_nodes` started them in. The run's own
        `launch_command` stays the master's for every reader that predates
        multi-node; a gang's reproduction is node by node and lives here.
        """
        by_rank = {node.rank: node for node in nodes_of(session, run.id)}
        ordered = sorted(spec.nodes, key=lambda node: node.rank) if spec.nodes else []
        for command, node in zip(commands, ordered, strict=False):
            row = by_rank.get(node.rank)
            if row is None:
                continue
            row.container_name = node.container_name or row.container_name
            row.launch_command = command
            row.endpoint_url = f"http://{node.machine.host}:{spec.port}"

    def _transition(self, session: Session, run: Run, target: RunStatus) -> None:
        if not can_transition(run.status, target):
            raise RuntimeError(f"illegal transition {run.status} -> {target.value} (run {run.id})")
        self._event(
            session, "run_transition", campaign_id=run.campaign_id, run_id=run.id,
            payload={"from": run.status, "to": target.value},
        )
        run.status = target.value
        # The platform watches every run come up and come back anyway; keeping
        # the numbers is what lets the window math stop asking for guesses.
        if target in (RunStatus.BENCHING, RunStatus.SERVING):
            timing.record_ready(session, run, _now())
        elif target == RunStatus.SUCCEEDED and not is_probe(run):
            # A probe's length says nothing about how long a stage's takes.
            timing.record_finished(session, run, stage_of_run(run), _now())

    def _reclaim_orphan_port(
        self, session: Session, run: Run, driver: DeploymentDriver, exc: LaunchDeferred
    ) -> None:
        """The cluster refused the port, and what holds it is a Service this
        platform made for a run that is over and torn down: left behind (a
        crash between the two deletes, a teardown that gave up). Nothing else
        will ever release it, so it is released here, by name and only while
        it carries that run's labels; the next tick claims the port. Anything
        else — another namespace, a run still live or tearing down, a run this
        database does not know — is waited for, not touched."""
        holder = session.get(Run, exc.holder_run)
        if holder is None or holder.id == run.id:
            return
        if holder.status not in {s.value for s in TERMINAL_RUN_STATES} or holder.teardown_pending:
            return
        try:
            released = driver.release_orphan_port(exc.holder_service, holder.id)
        except Exception:
            logger.exception("releasing the port run %d left behind failed", holder.id)
            return
        if released:
            logger.warning(
                "released %s, left by finished run %d and holding the port run %d needs",
                exc.holder_service, holder.id, run.id,
            )
            self._event(
                session, "orphan_port_released", campaign_id=run.campaign_id, run_id=run.id,
                payload={"service": exc.holder_service, "left_by_run": holder.id},
            )

    def _note_placement(
        self, session: Session, run: Run, waiting: str, waiting_for: str = ""
    ) -> None:
        """Keep `runs.waiting_since`, what the run waits for and why true, and
        announce each edge once.

        Only the transitions are events: a run queued overnight would otherwise
        write one row per tick for eight hours, and the interesting facts are
        few — the cluster started saying no, what it is waiting for changed (a
        port, then cards), and it stopped.
        """
        if waiting:
            if run.waiting_since is None or run.waiting_for != waiting_for:
                if run.waiting_since is None:
                    run.waiting_since = _now()
                self._event(
                    session, "run_waiting_for_cluster",
                    campaign_id=run.campaign_id, run_id=run.id,
                    payload={"reason": waiting[:2000], "waiting_for": waiting_for},
                )
                logger.info("run %d is queued for %s: %s", run.id, waiting_for or "the cluster",
                            waiting)
            run.waiting_for = waiting_for
            run.waiting_reason = waiting[:2000]
            return
        if run.waiting_since is not None:
            waited = _now() - _as_utc(run.waiting_since)
            run.waiting_since = None
            run.waiting_for = ""
            run.waiting_reason = ""
            # The run starts now that it has cards: its startup clocks (image
            # pull, model load) and its measured startup time count from here,
            # not from the hours it may have spent queued.
            run.started_at = _now()
            self._event(
                session, "run_placed",
                campaign_id=run.campaign_id, run_id=run.id,
                payload={"waited_seconds": int(waited.total_seconds())},
            )
            logger.info("run %d got its cards after %s queued", run.id, waited)

    def _finish(
        self, session: Session, run: Run, status: RunStatus, error: str = ""
    ) -> None:
        # Teardown on every terminal path — except runs whose "deployment" is
        # not ours to destroy: a baseline measures the handed-over production
        # service, an EXTERNAL run measures an endpoint a policy serves (or a
        # delegated engine that its own run owns).
        cleaned = True
        if run.kind not in (RunKind.BASELINE.value, RunKind.EXTERNAL.value):
            # Save the engine log while the container is still up — on success
            # too, not only failures — so every run's log is viewable after the
            # fact. Idempotent (skips if a crash already captured it) and
            # best-effort (never fails the run).
            self._capture_engine_log(session, run)
            cleaned = self._begin_teardown(session, run)
        self._final_logs.discard(run.id)
        ref = self._health_refs.pop(run.id, None)
        if ref is not None:
            self.health.cancel(ref)
        if error:
            run.error = error
        run.finished_at = _now()
        self._transition(session, run, status)
        # Free the machine only once nothing is left holding it — including a
        # container still tearing down (its cards stay reserved until the
        # janitor confirms it gone, so the next run never lands on top of it).
        # With sharing, this releases only when the LAST tenant leaves; a live
        # policy session counts as a tenant the run table cannot see. A gang
        # offers back every member, not just the master.
        if cleaned:
            self._release_run_machines(session, run)
        if run.kind in HELD_KINDS:
            self._stop_benchmarks_of(session, run)

    def _stop_benchmarks_of(self, session: Session, launch: Run) -> None:
        """Stop what is still benchmarking an engine that just stopped.

        LLMBench cannot tell a dead engine from a slow one — a replay against a
        crashed endpoint runs out its own timeouts, an hour or more, and the
        policy waits on it as if it were measuring. The platform launched the
        engine, so it is the one that knows: the benchmark ends with the launch,
        failed with the launch's own reason when the engine crashed.
        """
        live = session.scalars(
            select(Run).where(
                Run.launch_run_id == launch.id,
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            )
        ).all()
        for bench in live:
            if bench.llmbench_submission_id:
                try:
                    self.bench.cancel(bench.llmbench_submission_id)
                except Exception:
                    logger.exception(
                        "cancelling benchmark %d of launch %d failed", bench.id, launch.id
                    )
            if launch.status == RunStatus.FAILED.value:
                bench.failure_class = launch.failure_class or "engine_crashed"
                self._finish(
                    session, bench, RunStatus.FAILED,
                    error=f"the engine under test stopped mid-benchmark (launch {launch.id}): "
                    f"{(launch.error or launch.failure_class or 'crashed')[:300]}",
                )
            else:
                self._finish(
                    session, bench, RunStatus.KILLED,
                    error=f"the engine under test was released mid-benchmark (launch {launch.id})",
                )
            self._event(
                session, "benchmark_stopped_with_launch",
                campaign_id=bench.campaign_id, run_id=bench.id,
                payload={"launch": launch.id, "launch_status": launch.status},
            )

    def _begin_teardown(self, session: Session, run: Run) -> bool:
        """Start tearing a run's container down; return whether it is already
        gone. Graceful first — a SIGTERM so the engine releases its cards and
        NCCL cleanly — and if the container does not vanish at once the run is
        marked teardown_pending so the janitor finishes the job, rather than the
        cards being freed on the optimistic assumption it died."""
        try:
            spec = self._spec_for(session, run)
            driver = self._driver_for(spec.machine)
            handle = driver.attach(spec)
        except Exception:
            logger.exception("teardown setup for run %d failed", run.id)
            run.teardown_pending = True  # cannot reach it; let the janitor retry
            return False
        try:
            if handle is None:
                # Nothing running under this run's name; what can outlive it?
                if driver.release_leftovers(spec):
                    return True
            else:
                driver.request_stop(handle)
                if driver.is_gone(handle) and driver.release_leftovers(spec):
                    return True
        except Exception:
            logger.exception("graceful stop for run %d failed", run.id)
        run.teardown_pending = True
        return False

    def _fail(self, session: Session, run: Run, failure_class: str, error: str) -> None:
        run.failure_class = failure_class
        self._finish(session, run, RunStatus.FAILED, error=error)
        self._requeue_if_infrastructure(session, run)

    def _requeue_if_infrastructure(self, session: Session, run: Run) -> None:
        """Give a candidate its slot back when the failure was not its fault.

        Losing a config to a transient ssh timeout means the night silently
        tests less than it was asked to — and nobody is awake to press retry.
        Bounded, so a genuinely unlaunchable config cannot loop forever.
        """
        if run.kind == RunKind.BASELINE.value:
            return  # a measurement of something we did not launch; not ours to retry
        if run.kind in HELD_KINDS or run.kind == RunKind.EXTERNAL.value:
            return  # the policy (or the job) decides whether to retry its own requests
        if run.candidate is None:
            return  # a job queues itself again (jobs.sync)
        if not is_infrastructure(run.failure_class):
            return
        attempts = (
            session.scalars(
                select(func.count(Run.id)).where(
                    Run.candidate_id == run.candidate_id,
                    # A run we withdrew ourselves (a pause giving back a cluster
                    # queue slot) is not an attempt: nothing was tried and
                    # nothing was learned, so it must not spend the budget that
                    # exists to stop genuinely-unlaunchable configs looping.
                    Run.failure_class != RELEASED,
                )
            ).first()
            or 0
        )
        if attempts >= MAX_ATTEMPTS_PER_CANDIDATE:
            self._event(
                session, "candidate_given_up",
                campaign_id=run.campaign_id, run_id=run.id,
                payload={"attempts": attempts, "failure_class": run.failure_class},
            )
            return
        run.candidate.status = CandidateStatus.VALID.value
        self._event(
            session, "candidate_requeued",
            campaign_id=run.campaign_id, run_id=run.id,
            payload={"attempt": attempts, "failure_class": run.failure_class},
        )
        logger.info(
            "re-queued candidate %d after %s (attempt %d/%d)",
            run.candidate_id, run.failure_class, attempts, MAX_ATTEMPTS_PER_CANDIDATE,
        )

    def _capture_failure(
        self,
        session: Session,
        run: Run,
        handle,
        failure_class: str | None = None,
        error: str = CRASHED,
    ) -> None:
        driver = self._driver_for(handle.machine) if handle is not None else self.driver
        log_text = ""
        try:
            log_text = driver.logs(handle, tail=self.settings.log_lines)
        except Exception:
            logger.exception("log capture for run %d failed", run.id)
        self._save_run_log(run, log_text)
        self._final_logs.add(run.id)
        resolved_class = failure_class or classify_failure(log_text)
        if error == CRASHED:
            # Say what the engine raised, so the run reads as its reason rather
            # than as a pointer to a log of several pods.
            raised = first_exception(log_text)
            if raised:
                error = f"container crashed: {raised}"
        # A container that never started leaves no log to classify (a bad model
        # mount, an unpullable image, an unschedulable pod). The substrate still
        # knows why, so ask it and surface that real reason instead of the
        # generic "see log" / "not ready after N min".
        if handle is not None and (not log_text.strip() or resolved_class == "unknown"):
            reason = driver.failure_reason(handle)
            if reason is not None:
                reason_class, reason_message = reason
                # A ready_timeout is the absence of information, not
                # information — when the substrate can name what actually
                # wedged the run, that name wins. Campaign 38 is why: a node
                # was cordoned mid-campaign, four pods sat Pending to the
                # 30-min timeout, and the explicit "ready_timeout" here kept
                # the substrate's "unschedulable" as message-only. The class
                # difference matters twice over: ready_timeout is config-
                # induced (taught the optimizer that healthy configs crash),
                # unschedulable is infrastructure (blameless, bounded retry).
                if failure_class is None or failure_class == "ready_timeout":
                    resolved_class = reason_class
                error = reason_message
        if resolved_class == "unknown" and handle is not None:
            # Logs said nothing — ask the substrate how the container died.
            exit_code, oom_killed = driver.exit_info(handle)
            exit_class = classify_exit(exit_code, oom_killed)
            if exit_class:
                resolved_class = exit_class
            if exit_code is not None:
                error = f"{error} (exit code {exit_code})"
        self._fail(session, run, resolved_class, error)

    def _capture_engine_log(self, session: Session, run: Run) -> None:
        """Save the engine container's log before a benchmark failure tears it
        down — the one moment its stderr is still reachable.

        A replay can fail because the *served engine* died under load: run 216
        crashed 49 requests into a replay and reported 6.5% uptime, and the OOM
        traceback that explains it lives only in the container's log. `_fail`
        removes the container, so grabbing the tail here — not after — is the
        difference between a diagnosable failure and an inferred one.

        Best-effort throughout: the container is the run's own (never a
        baseline's production service), it is not read again when a crash
        already read it on the way here, and a log we cannot read must never
        turn a real verdict into a supervisor crash.
        """
        if run.kind in (RunKind.BASELINE.value, RunKind.EXTERNAL.value):
            return  # no container of this run's own to read
        if run.id in self._final_logs:
            return
        self._final_logs.add(run.id)
        try:
            self._save_run_log(run, self._read_engine_log(session, run))
        except Exception:
            logger.exception("engine log capture for run %d failed", run.id)

    def _read_engine_log(self, session: Session, run: Run) -> str:
        spec = self._spec_for(session, run)
        driver = self._driver_for(spec.machine)
        handle = driver.attach(spec)
        if handle is None:
            return ""
        return driver.logs(handle, tail=self.settings.log_lines) or ""

    def _snapshot_logs(self, session: Session) -> None:
        """Save the end of each live engine's and policy's log, every
        `log_snapshot_seconds` and a few per tick, so a container that vanishes
        before its final read still leaves its last lines."""
        interval = self.settings.log_snapshot_seconds
        if interval <= 0:
            return
        runs = session.scalars(
            select(Run).where(
                Run.status.in_([
                    RunStatus.WAITING_READY.value, RunStatus.HEALTH_CHECK.value,
                    RunStatus.BENCHING.value, RunStatus.SERVING.value,
                ]),
                Run.kind.not_in([RunKind.BASELINE.value, RunKind.EXTERNAL.value]),
            )
        ).all()
        live: dict[tuple[str, int], object] = {("run", r.id): r for r in runs}
        for policy_session in self._sessions().with_container(session):
            live[("policy", policy_session.id)] = policy_session
        for key in self._log_snapshots.due(list(live), interval):
            self._log_snapshots.mark(key)
            try:
                if key[0] == "run":
                    self._save_run_log(live[key], self._read_engine_log(session, live[key]))
                else:
                    self._sessions().snapshot_log(session, live[key])
            except Exception:
                logger.exception("saving the log of %s %d failed", *key)

    def _save_run_log(self, run: Run, log_text: str) -> None:
        """Persist a captured container log and point the run at it, replacing
        any earlier save. No-op on an empty log: a run whose log we could not
        read keeps what was saved before, or log_path unset rather than
        pointing at an empty file."""
        if not log_text.strip():
            return
        log_path = os.path.join(self.settings.run_log_dir, f"run-{run.id}.log")
        log_text = clip(
            with_head(
                read_text(run.log_path or log_path) or (run.log_tail or ""),
                collapse_progress(log_text),
            ),
            self.settings.log_file_max_bytes,
        )
        # In the row first: the file below is on this worker's disk, which the
        # API can read only when the two share a volume.
        run.log_tail = tail_by_section(log_text, LOG_TAIL_CHARS)
        try:
            os.makedirs(self.settings.run_log_dir, exist_ok=True)
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(log_text)
        except OSError:
            logger.exception("could not write the log file of run %d", run.id)
            return
        run.log_path = log_path

    def _snapshot_environment(self, run: Run, handle) -> None:
        """Record what this run is actually about to be measured on.

        Best-effort by design: provenance that costs a run is a bad trade, and
        a partial snapshot (digest but no version) is still enough to tell two
        nights apart. The GPU model comes from the machine row rather than the
        container, so a box re-labelled later cannot rewrite what it was.
        """
        snapshot: dict = {}
        try:
            snapshot = dict(self._driver_for(handle.machine).environment(handle))
        except Exception:
            logger.exception("environment snapshot for run %d failed", run.id)
        if run.machine is not None and run.machine.gpu_type:
            snapshot.setdefault("machine_gpu_type", run.machine.gpu_type)
        # A definitive card type for this run: the card it ACTUALLY landed on
        # (from the driver's node read) wins over the machine's declared type,
        # which can be stale or, for a node-pool machine, one of several. The
        # leaderboard reads this to refuse ranking an H100 run against an A100
        # baseline. Falls back to the machine's type when the substrate cannot
        # say (a bare-metal box, or an unreadable node).
        card_type = snapshot.get("card_type") or (
            run.machine.gpu_type if run.machine is not None else ""
        )
        if card_type:
            snapshot["card_type"] = card_type
        snapshot["gpu_indices"] = list(run.gpu_indices or [])
        run.env_snapshot = snapshot
        # The first run of a recipe campaign whose recipe names a range pins
        # the version the operator installed: every later trial renders it.
        campaign = run.campaign
        resolved = str(snapshot.get("chart_version") or "")
        if resolved and campaign is not None and campaign.recipe and not campaign.chart_version:
            campaign.chart_version = resolved
            logger.info("campaign %d pinned chart version %s", campaign.id, resolved)

    def _ready_minutes(self, run: Run) -> int:
        """How long this run's engine may take to answer once it is up: its
        campaign's ready timeout."""
        return timing.ready_timeout_minutes(run.campaign)

    def _ready_timed_out(self, run: Run) -> bool:
        if run.started_at is None:
            return False
        started = _as_utc(run.started_at)
        return _now() - started > timedelta(minutes=self._ready_minutes(run))

    def _startup_timed_out(self, run: Run, driver, handle) -> tuple[bool, str, str]:
        """Has a coming-up run overrun its budget — and if so, which one.

        Two clocks (see Settings.image_pull_timeout_minutes): while the pod is
        still scheduling or pulling its image, the generous pull budget from
        launch; once a container is running, the tight ready budget from when it
        started. A substrate that cannot tell the phases apart ('unknown') keeps
        the old single ready-timeout.

        Returns (timed_out, why, waiting): `waiting` is a human reason the run
        is QUEUED rather than late — set only for placement the substrate calls
        transient, which never times out at all."""
        if run.started_at is None:
            return (False, "", "")
        started = _as_utc(run.started_at)
        now = _now()
        try:
            status = driver.startup_status(handle)
        except Exception:
            status = {"phase": "unknown", "running_since": None}
        ready_minutes = self._ready_minutes(run)
        ready_limit = timedelta(minutes=ready_minutes)
        pull_limit = timedelta(minutes=self.settings.image_pull_timeout_minutes)

        running_since = _parse_rfc3339(status.get("running_since"))
        if status.get("phase") == "running" and running_since is not None:
            if now - running_since > ready_limit:
                return (True, f"engine not ready {ready_minutes} "
                              "min after its container started", "")
            return (False, "", "")
        if status.get("phase") == "pulling":
            # Ask the cluster why the pod is not running yet, from the first
            # half minute rather than only once the pull budget is spent: a pod
            # waiting for cards reads as waiting right away, and one no node
            # could ever hold fails now instead of 45 minutes later.
            if now - started > timedelta(seconds=PLACEMENT_CHECK_AFTER_SECONDS):
                try:
                    early = driver.failure_reason(handle)
                except Exception:
                    early = None
                if early is not None:
                    if is_transient_placement(early[0]):
                        return (False, "", early[1])
                    if early[0] == "unplaceable":
                        return (True, early[1], "")
            if now - started > pull_limit:
                # Prefer the substrate's own reason (e.g. the unschedulable pod's
                # "0/N nodes available: …") over a generic timeout — a pod stuck
                # this long has a concrete cause worth surfacing.
                try:
                    reason = driver.failure_reason(handle)
                except Exception:
                    reason = None
                if reason is not None:
                    # A QUEUED run is not a late one. On a cluster we share with
                    # production, "no cards yet" is the scheduler working
                    # correctly, and the run schedules the moment a node frees
                    # what it asked for. Failing it here is what used to spend a
                    # candidate's whole retry budget on a busy evening and then
                    # drop it from the grid. So the pull timeout stops being a
                    # deadline for these and becomes the point where we start
                    # SAYING what is happening; the machine's lease is the real
                    # bound, and drains the run like any other when it ends.
                    if is_transient_placement(reason[0]):
                        return (False, "", reason[1])
                    return (True, reason[1], "")
                return (True, f"pod still not running {self.settings.image_pull_timeout_minutes} "
                              "min after launch (scheduling / image pull)", "")
            return (False, "", "")
        # Unknown substrate: the original single-timeout behaviour, unchanged.
        if now - started > ready_limit:
            return (True, f"not ready after {ready_minutes} min", "")
        return (False, "", "")

    def _record_result(self, session: Session, run: Run, source: str, outcome) -> None:
        if source == "llmbench" and is_probe(run):
            # A probe measured a workload of the policy's choosing. Its result
            # is kept under its own source and goes back to the policy as it
            # is: not judged by the campaign's objective, not a trial, not
            # held to the campaign's dataset, and no reason to judge the
            # campaign's results again.
            source = PROBE
        result = Result(
            run_id=run.id,
            source=source,
            passed=outcome.status == EvalStatus.PASSED,
            score=outcome.metrics.get("score_total"),
            metrics=outcome.metrics,
            raw=outcome.raw,
        )
        if source in ("llmbench", PROBE):
            # A benchmark result is a measurement of the config the run ran,
            # on the benchmark LLMBench stamped it with (app/ledger).
            config = ledger_configs.of_run(session, run)
            result.config_id = config.id if config is not None else None
            result.benchmark_hash = str((outcome.raw or {}).get("benchmark_config_hash") or "")[:16]
            result.method = "llmbench"
        # Resolve the objective now, against the objective this campaign had
        # when the run was measured. Only the benchmark reports the metrics an
        # objective names; a health probe has nothing to score.
        #
        # Which objective depends on the STAGE: a verification run submits to a
        # different benchmark, whose metric names the screening objective does
        # not contain. Scoring it against the campaign's own objective yields
        # None, which every reader downstream takes to mean "this run measured
        # nothing" — the expensive stage would produce no usable evidence at all.
        if source == "llmbench" and run.campaign is None:
            # A job's measurement: judged by whoever asked for it (a Hub
            # track, an agent), against its own objective, not here.
            result.feasible = result.passed
        elif source == "llmbench":
            # Through a Reader, so an objective may name measures
            # (output_tpm_per_gpu, ttft_ms@p99) as well as raw LLMBench keys.
            reader = reader_for(
                outcome.metrics, outcome.raw, run.candidate.config if run.candidate else None,
                run.campaign,
            )
            # A quality floor relative to production is resolved against
            # production's score so far (app/quality.py).
            objective = _stage_objective(run.campaign, stage_of_run(run))
            stored = quality.judge(session, run.campaign, objective, reader).as_dict()
            result.objective_value = stored["objective_value"]
            result.feasible = stored["feasible"]
            result.constraints = stored["constraints"]
            result.breaches = stored["breaches"]
            self._check_dataset(session, run, outcome.metrics)
            if run.policy_session_id is not None:
                self._record_policy_trial(session, run, stored, outcome.metrics)
        session.add(result)
        if run.campaign is None:
            return
        if source == "llmbench" and quality.is_production(run.candidate, run.campaign) and any(
            quality.relative_redlines(_stage_objective(run.campaign, stage))
            for stage in (SCREEN, VERIFY)
        ):
            # Production's score moved: every result held to it is judged again.
            session.flush()
            quality.rescore(
                session, run.campaign,
                lambda r: _stage_objective(r.campaign, stage_of_run(r)),
            )

    def _record_policy_trial(
        self, session: Session, run: Run, stored: dict, metrics: dict
    ) -> None:
        """A platform-measured benchmark becomes a trial with `source:
        "platform"` — the observability stream the UI shows live and the
        cross-night history a policy warm-starts from (docs/api/policy-contract
        .md). The policy self-reports only its OWN benchmarks; these it does not,
        so if the platform does not record them the trial ledger stays empty.

        Idempotent on the run: `_record_result` runs once per completion, but a
        redelivery must not double-count."""
        key = f"platform-run-{run.id}"
        already = session.execute(
            select(PolicyTrial.id).where(PolicyTrial.idempotency_key == key)
        ).first()
        if already is not None:
            return
        candidate = session.get(Candidate, run.candidate_id) if run.candidate_id else None
        seq = session.execute(
            select(func.count(PolicyTrial.id)).where(
                PolicyTrial.session_id == run.policy_session_id
            )
        ).scalar_one()
        session.add(
            PolicyTrial(
                session_id=run.policy_session_id,
                campaign_id=run.campaign_id,
                seq=seq + 1,
                config=(candidate.config if candidate else {}),
                config_hash=(candidate.config_hash if candidate else ""),
                source="platform",
                run_id=run.id,
                reported_metrics=metrics,
                reported_objective_value=stored["objective_value"],
                reported_feasible=stored["feasible"],
                idempotency_key=key,
            )
        )

    def _check_dataset(self, session: Session, run: Run, metrics: dict) -> None:
        """Verify the run replayed the dataset its campaign pinned.

        Owning the profile is what makes the pin hold; reading it back off
        every result is what makes it provable — and it is the only check that
        survives a mistake on either side, including a benchmark quietly
        pointed at a different profile.

        A mismatch does not fail the run. The measurement is real and stays in
        the store; it simply cannot be ranked against numbers taken with a
        different instrument, which is a question for whoever reads the
        leaderboard, not a reason to throw an hour of GPU time away.
        """
        found = pinning.mismatch(run.campaign, metrics)
        if found is None:
            return
        build_id, sha = found
        self._event(
            session, "dataset_mismatch", campaign_id=run.campaign_id, run_id=run.id,
            payload={
                "profile": run.campaign.dataset_profile,
                "pinned": run.campaign.dataset_build_id,
                "replayed": build_id,
                "replayed_sha256": sha,
            },
        )
        logger.warning(
            "run %d replayed %s but campaign %d pinned %s — not comparable",
            run.id, build_id or sha, run.campaign_id, run.campaign.dataset_build_id,
        )
    def _usable_machines(self, session: Session, campaign: Campaign) -> list[Machine]:
        """Machines this campaign is allowed to place work on.

        Campaigns pin machines by name because they are tied to a model, an
        image and a GPU layout — running one on an arbitrary free box (as
        happened live: an sglang campaign landed on the CPU-only platform host)
        wastes a slot at best.

        RESERVED is included: it means "some run is live here", which with
        machine sharing no longer implies the machine is full. AWAY does mean
        hands off — it has not been handed over to the platform.

        A DRAINING machine is excluded even though it is still ours: its lease
        holder has been told no further work will start, and a placement made
        after that promise is a placement that has to be killed to keep it. A
        quarantined machine (needs_attention) is excluded too: the platform
        could not confirm it clean, so it is held for a human rather than handed
        to the next run on top of whatever is still stuck on it.
        """
        query = select(Machine).where(
            Machine.state != MachineState.AWAY.value,
            Machine.needs_attention.is_(False),
        )
        allowed = campaign.machine_names or []
        if allowed:
            query = query.where(Machine.name.in_(allowed))
        machines = session.scalars(query.order_by(Machine.id)).all()
        # A machine hosting a live policy session is that session's exclusively
        # for the night — accepts_new_work cannot see this (it has no DB
        # session), so it is asked here. The session's own campaign gets the
        # machine back through the session engine, not through this list.
        # The exception is a policy campaign that shares: its session takes a
        # card slice next to the tenants already there, and the session engine
        # (`_allocation_on`) decides whether there is room. Classic campaigns
        # keep the exclusion — the classic scheduler only sees a session's RUNS,
        # not the idle cards it has reserved, and would place on top of them.
        joins = bool(campaign.share_machine and campaign.policy_id is not None)
        return [
            m
            for m in machines
            if accepts_new_work(m)
            and (joins or is_node_pool(m) or not machine_has_live_session(session, m))
        ]
    def _startable_slots(self, session: Session, campaign: Campaign) -> int:
        """Upper bound on runs this campaign could start on the next tick.

        One slot per free card — the most a tp=1 candidate could occupy. Cards
        are the only capacity signal available before a config exists, and
        over-estimating here just means a slightly deeper queue, never an
        overcommitted machine: placement is still decided by the packer.
        """
        group = self._group_for_campaign(session, campaign)
        if group is not None:
            # A gang runs on the whole group or not at all, so the group's idle
            # capacity is the answer — and it is 0 while any member is busy,
            # which is exactly what `_start_gang` will find.
            if not self._group_is_idle(session, group):
                return 0
            return sum(m.gpu_count for _, m in members_by_rank(session, group) if m.gpu_count > 0)
        slots = 0
        for machine in self._usable_machines(session, campaign):
            # A member of a live gang contributes no single-node slots while the
            # gang runs — the same closure `_start_one` applies, so the proposal
            # budget and the packer agree on the capacity.
            if machine_hosts_live_gang(session, machine.id):
                continue
            live = self._live_runs_on(session, machine)
            if live and not self._may_share(
                session, bool(campaign.share_machine), live, machine
            ):
                continue
            if machine.gpu_count <= 0:
                slots += 0 if live else 1  # CPU-only box hosts exactly one run
                continue
            taken = {
                index
                for node in self._live_nodes_on(session, machine)
                for index in (node.gpu_indices or [])
            }
            slots += len(free_indices(machine.gpu_count, taken))
        return slots

    def _group_is_idle(self, session: Session, group: MachineGroup) -> bool:
        """Could this group host a gang RIGHT NOW?

        Every member ours, handed over, un-quarantined, with no run and no
        policy session on it. A gang is exclusive — its ranks share an
        interconnect and a host — so "enough free cards" is not the bar; idle is.
        """
        for _, machine in members_by_rank(session, group):
            if not accepts_new_work(machine) or machine.needs_attention:
                return False
            if machine.gpu_count <= 0:
                return False
            if machine_has_live_session(session, machine):
                return False
            if self._live_runs_on(session, machine) or self._teardown_pending_on(session, machine):
                return False
            if alloc_book.held_on(session, machine):
                return False
        return True

    def _campaign_nodes(self, session: Session, campaign: Campaign) -> int:
        """How many machines this campaign's runs span. 1 unless it pins a group."""
        group = self._group_for_campaign(session, campaign)
        if group is None:
            return 1
        return max(1, len(members_by_rank(session, group)))

    def _group_for_campaign(self, session: Session, campaign: Campaign) -> MachineGroup | None:
        if not campaign.node_group:
            return None
        return session.scalars(
            select(MachineGroup).where(MachineGroup.name == campaign.node_group)
        ).first()

    def _validation_gpu_count(self, session: Session, campaign: Campaign) -> int:
        """The GPUs one candidate may ask for and still be placeable.

        Validating against the whole fleet is wrong the moment the fleet is
        heterogeneous: a campaign pinned to a 4-card box would accept a tp=8
        candidate because some OTHER machine has eight cards. The candidate is
        then marked valid, never fits anywhere the campaign is allowed to run,
        and the scheduler retries it forever — the campaign cannot even finish,
        because a pending candidate keeps it out of DONE.

        For a node group this is the group's TOTAL: `tp=16` across two 8-card
        boxes is exactly the deployment the group exists for, and judging it
        against one box would reject it. The per-node split is then checked
        separately (`_check_multi_node_shape`), because "fits in total" and
        "divides evenly" are different questions.
        """
        group = self._group_for_campaign(session, campaign)
        if group is not None:
            counts = [m.gpu_count for _, m in members_by_rank(session, group) if m.gpu_count > 0]
            if counts:
                return min(counts) * len(counts)
            return 0
        machines = self._usable_machines(session, campaign)
        counts = [m.gpu_count for m in machines if m.gpu_count > 0]
        if counts:
            return max(counts)
        # No pinned machine reports any cards (a CPU-only test host, or a fleet
        # not described yet). validate_config treats <= 0 as "capacity unknown"
        # and skips the fit check rather than rejecting everything.
        return 0 if machines else 8

    def _window_allows_new_run(self, campaign: Campaign) -> bool:
        return window_allows_new_run(campaign, self.settings.default_max_run_minutes)

    def _window_allows_stage(self, campaign: Campaign, stage: str) -> bool:
        return window_allows_run_of(
            campaign,
            timing.window_minutes(
                campaign, stage,
                _stage_max_run_minutes(campaign, stage, self.settings.default_max_run_minutes),
                self.settings.default_max_run_minutes,
            ),
        )

    def _not_planned_yet(self, session: Session, campaign: Campaign) -> bool:
        """A campaign _plan will enumerate that has no candidate at all yet."""
        if campaign.policy_id is not None or not (campaign.search_space or {}):
            return False
        if next(iter(expand(campaign.search_space)), None) is None:
            return False
        return session.scalars(
            select(Candidate.id).where(Candidate.campaign_id == campaign.id).limit(1)
        ).first() is None

    def _maybe_finish_campaign(self, session: Session, campaign: Campaign) -> None:
        pending = session.scalars(
            select(Candidate).where(
                Candidate.campaign_id == campaign.id,
                Candidate.status.in_(
                    [CandidateStatus.PENDING.value, CandidateStatus.VALID.value]
                ),
            ).limit(1)
        ).first()
        live = session.scalars(
            select(Run).where(
                Run.campaign_id == campaign.id,
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            ).limit(1)
        ).first()
        if pending is None and live is None and self._not_planned_yet(session, campaign):
            # It became active after this tick's _plan ran (the API commits
            # between the two steps): nothing is pending because nothing has
            # been enumerated yet, not because the search is over. The next
            # tick plans it. Finishing it here ended a campaign that had never
            # run anything.
            return
        if pending is None and live is None:
            # The search is out of ideas — but the leader may only be leading
            # by noise. Queue repeats of the best candidates before calling it.
            if self._schedule_confirmations(session, campaign):
                return
            # A campaign that pins its dataset has nothing to verify against
            # until the pin lands. Holding here rather than finishing is the
            # point: the build is seconds to minutes away, and calling the
            # campaign done would throw away the expensive stage entirely.
            if self._waiting_on_dataset(campaign):
                return
            # Cheap evidence is in and settled; now spend the expensive
            # benchmark on the few candidates that earned it. Deliberately
            # after confirmation: a config leading on one lucky sample would
            # otherwise consume a slot that costs an hour rather than minutes.
            if self._schedule_verification(session, campaign):
                return
            campaign.status = CampaignStatus.DONE.value
            self._event(session, "campaign_done", campaign_id=campaign.id)

    def _waiting_on_dataset(self, campaign: Campaign) -> bool:
        """Is a stage that will replay still waiting to learn what it replays?

        Not staged-only any more: when the single benchmark IS the replay, the
        primary stage waits here too, so its first run does not measure a
        different slice of traffic than its last. True while the build is in
        flight; False once it has pinned (to the fresh build, or an older one
        when the build failed) or concluded no build is coming — a campaign must
        not sit out its window waiting for a dataset that has already said no.
        """
        if not pinning.uses_pinning(campaign):
            return False
        if pinning.is_pinned(campaign):
            return False
        return campaign.dataset_policy_applied != pinning.APPLIED_UNAVAILABLE

    # --------------------------------------------------------- confirmation

    def _ranked_screen_configs(
        self, session: Session, campaign: Campaign
    ) -> list[tuple[str, list[Run], float]]:
        """Configurations this campaign has screened, best first.

        Screening runs only. A verification run measures the same config
        against a different benchmark, so its objective value is on another
        scale entirely — averaging the two would produce a number that means
        nothing, and comparing configs by it would rank whichever ones happened
        to reach the second stage.
        """
        runs = [
            run
            for run in session.scalars(
                select(Run).where(
                    Run.campaign_id == campaign.id,
                    Run.kind == RunKind.EXPERIMENT.value,
                )
            ).all()
            # The baseline is measured on the same benchmark but is not a search
            # point: it must not take a shortlist slot, nor be ranked against the
            # configs it exists to be the reference for.
            if stage_of(run.candidate) == SCREEN and not is_baseline_candidate(run.candidate)
        ]
        if not runs:
            return []
        results = {
            result.run_id: result
            for result in session.scalars(
                select(Result)
                .where(
                    Result.run_id.in_([r.id for r in runs]),
                    Result.source == "llmbench",
                )
                .order_by(Result.id)
            ).all()
        }

        by_config: dict[str, list[Run]] = {}
        for run in runs:
            by_config.setdefault(run.candidate.config_hash, []).append(run)

        ranked: list[tuple[str, list[Run], float]] = []
        for config_hash, group in by_config.items():
            values = [
                summary.objective_value
                for summary in (
                    summary_of(results.get(run.id), campaign.objective)
                    for run in group
                    if run.status == RunStatus.SUCCEEDED.value
                )
                if summary.feasible and summary.objective_value is not None
            ]
            if values:
                # Rank on the mean of what we have. A config leading on one
                # lucky sample is exactly what this exists to catch, so it must
                # not be ranked on its best sample.
                ranked.append((config_hash, group, sum(values) / len(values)))
        ranked.sort(key=lambda row: sort_key(row[2], campaign.objective))
        return ranked

    def _schedule_confirmations(self, session: Session, campaign: Campaign) -> bool:
        """Re-run the best candidates so a winner is a measurement, not a draw.

        One benchmark per config is the weakest part of a night's evidence.
        Measurement noise on this rig is ~0.25%, which is small — but node-24
        also produced a config that passed every functional check on one run
        and regressed on another at the same settings. A single sample cannot
        tell "fastest" from "fastest that night", and promoting the second is
        how a tuner loses trust.

        Returns True when it queued work, which keeps the campaign ACTIVE for
        another pass. Bounded by construction: attempts are counted from runs
        that already exist, so once a config has `confirm_repeats` of them
        nothing further is created and the campaign finishes.
        """
        if campaign.confirm_top_k <= 0:
            return False
        target = max(1, campaign.confirm_repeats)
        ranked = self._ranked_screen_configs(session, campaign)
        if not ranked:
            return False

        created = 0
        for config_hash, group, value in ranked[: campaign.confirm_top_k]:
            # Every attempt counts, not just the successful ones: a config
            # whose repeats keep failing must stop being retried, and the
            # infrastructure retry path already covers blameless failures.
            missing = target - len(group)
            if missing <= 0:
                continue
            root = min(run.candidate_id for run in group)
            source = session.get(Candidate, root)
            for _ in range(missing):
                session.add(
                    Candidate(
                        campaign_id=campaign.id,
                        config=source.config,
                        # Same hash on purpose: this is the same point, so a
                        # search must keep reading it as already explored.
                        config_hash=config_hash,
                        status=CandidateStatus.VALID.value,
                        kind=CandidateKind.CONFIRMATION.value,
                        repeat_of=root,
                    )
                )
                created += 1
            self._event(
                session,
                "confirmation_scheduled",
                campaign_id=campaign.id,
                payload={
                    "config": source.config,
                    "repeats": missing,
                    "measured_so_far": len(group),
                    "mean_objective": value,
                },
            )
        if created:
            logger.info(
                "queued %d confirmation run(s) for campaign %d", created, campaign.id
            )
        return created > 0

    # --------------------------------------------------------- verification

    def _schedule_verification(self, session: Session, campaign: Campaign) -> bool:
        """Send the best screened configs to the expensive benchmark.

        A synthetic sweep with random tokens cannot see prefix cache reuse, and
        real traffic is 16-64K-token prompts against a service whose cache hit
        rate decides most of its throughput. So the sweep's ranking is a
        shortlist, not an answer: this re-measures the top of it against
        replayed production requests, and that measurement is what the report
        crowns.

        One verification per config, ever. Not because one measurement is
        enough — it is the same single-sample weakness confirmation exists to
        fix — but because a repeat costs the better part of an hour, and a
        campaign that silently spent a second night on it would be worse than
        one that says plainly what it measured. Anyone wanting more raises
        `verify_top_k` and reads the spread across configs.
        """
        if not is_staged(campaign):
            return False
        if self._waiting_on_dataset(campaign):
            return False
        ranked = self._ranked_screen_configs(session, campaign)
        if not ranked:
            return False

        already = set(
            session.scalars(
                select(Candidate.config_hash).where(
                    Candidate.campaign_id == campaign.id,
                    Candidate.kind == CandidateKind.VERIFICATION.value,
                )
            ).all()
        )
        created = 0
        for config_hash, group, value in ranked[: campaign.verify_top_k]:
            if config_hash in already:
                continue
            root = min(run.candidate_id for run in group)
            source = session.get(Candidate, root)
            session.add(
                Candidate(
                    campaign_id=campaign.id,
                    config=source.config,
                    # Same hash as the point it verifies, for the same reason a
                    # confirmation carries it: this is not new territory.
                    config_hash=config_hash,
                    status=CandidateStatus.VALID.value,
                    kind=CandidateKind.VERIFICATION.value,
                    repeat_of=root,
                )
            )
            created += 1
            self._event(
                session,
                "verification_scheduled",
                campaign_id=campaign.id,
                payload={
                    "config": source.config,
                    "benchmark": campaign.verify_benchmark_slug,
                    "screened_over": len(group),
                    "mean_screen_objective": value,
                },
            )
        # And the baseline is verified too — always, not as part of the
        # shortlist but as the reference the verify stage is ranked against.
        # Without it the expensive stage has no drift-robust anchor, which is
        # the whole reason a second stage measures real traffic at all.
        if campaign.run_baseline_canary and not self._has_baseline_candidate(
            session, campaign, VERIFY
        ):
            baseline = self._campaign_baseline(session, campaign)
            if baseline is not None:
                created += self._add_baselines(
                    session, campaign, baseline, CandidateKind.VERIFICATION.value, VERIFY
                )
        if created:
            logger.info(
                "queued %d verification run(s) for campaign %d against %s",
                created, campaign.id, campaign.verify_benchmark_slug,
            )
        return created > 0

    def _event(self, session: Session, kind: str, **kwargs) -> None:
        payload = kwargs.pop("payload", {})
        session.add(Event(actor="worker", kind=kind, payload=payload, **kwargs))
