"""The supervisor: a tick loop that advances campaigns and the run state
machine. The only component with authority to spend resources.

Each tick (non-blocking per run):
  1. reconcile     re-attach to non-terminal runs after a restart
  2. plan          expand candidates for active campaigns (space + validator)
  3. schedule      start runs while machines are free and the window allows
  4. advance       move each live run one step through its state machine
  5. enforce       hard-kill anything past the campaign window end
"""

import hashlib
import logging
import os
import time
import traceback
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import plugins
from app.control.engines.env_keys import split_env
from app.control.launch import (
    DeploymentDriver,
    DeploymentState,
    K8sDriver,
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
    waiting_kind_for,
)
from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator import jobs as job_book
from app.control.orchestrator import timing
from app.control.orchestrator.container_logs import (
    Snapshots,
    clip,
    collapse_progress,
    read_text,
    tail_by_section,
    with_head,
)
from app.control.orchestrator.jobs import config_of, plan_of
from app.control.orchestrator.lifecycle import (
    USER_STOP_ERROR,
    accepts_new_work,
    drain_kills_running,
    frozen_by_pause,
    lease_expired,
    live_runs_on,
    node_has_live_session,
    teardown_pending_on,
)
from app.control.orchestrator.lifecycle import (
    as_utc as _as_utc,
)
from app.control.orchestrator.lifecycle import (
    now as _now,
)
from app.control.orchestrator.machine_queue import (
    allocation_key,
    job_key,
    waiter_key,
)
from app.control.orchestrator.node_ports import port_busy_reason, port_siblings
from app.control.orchestrator.occupancy import busy_reason, holds, reservations_on
from app.control.orchestrator.packing import free_indices
from app.control.orchestrator.queue_tickets import Entry, TicketBook, place_in_line
from app.control.orchestrator.states import can_transition
from app.control.recipe.campaign import base_recipe, config_cards, run_recipe, split_flat
from app.control.run_nodes import node_hosts_live_gang, nodes_of, run_ids_on_node
from app.core.config import get_settings
from app.datasets import pinning, refresh
from app.datasets.profiles import (
    BuildInFlight,
    DatasetProfileClient,
    maintenance_client,
)
from app.db.models import (
    HELD_KINDS,
    JOB_TERMINAL,
    TERMINAL_RUN_STATES,
    Allocation,
    AllocationStatus,
    Campaign,
    Candidate,
    CandidateStatus,
    Cluster,
    Event,
    Job,
    JobMode,
    JobStatus,
    LeaseEndMode,
    LeaseState,
    Node,
    NodeState,
    Pool,
    ReplayDataset,
    Result,
    Run,
    RunKind,
    RunNode,
    RunStatus,
    User,
)
from app.evaluation import (
    EvalOutcome,
    EvalStatus,
    Evaluator,
    EvaluatorBusy,
    EvaluatorRejected,
    HealthEvaluator,
    LLMBenchEvaluator,
    SubmissionUnconfirmed,
)
from app.evaluation.benchmark_pin import apply_pin, checked_outcome, evaluation_rules_missing
from app.hardware import CAPACITY_REFRESH_SECONDS, is_node_pool, record_capacity
from app.ledger import configs as ledger_configs
from app.staging import (
    VERIFY,
    is_probe,
    stage_of_run,
)
from app.staging import (
    benchmark_slug as _benchmark_slug,
)

logger = logging.getLogger(__name__)

# How often the supervisor looks for replay datasets due a new sample. Samples
# are hours apart; looking every tick would only load LLMBench.
DATASET_REFRESH_CHECK_SECONDS = 300
# How long after launch a pod that is not running yet is first asked why: the
# scheduler needs a moment to place even a pod that fits.
PLACEMENT_CHECK_AFTER_SECONDS = 30

_FAILED_CAPACITY = "supervisor.failed_capacity"
_CAPACITY_MAX_READS = 8
_ADMISSION_DEADLINE = "supervisor.admission_deadline"
_ADMISSION_RESUME = "supervisor.admission_resume"
_DEFERRED = "capacity check deferred to the next tick"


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
    if (outcome.raw or {}).get("passed") is False or outcome.unqualified:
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
        self._capacity_pool = ThreadPoolExecutor(max_workers=_CAPACITY_MAX_READS,
                                                 thread_name_prefix="capacity")
        self._capacity_reads: dict[int, Future] = {}
        self._inventory_after = 0
        self._resume_admission: int | None = None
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
            self._dataset_profiles = maintenance_client()
        return self._dataset_profiles

    # ------------------------------------------------------------------ tick

    def tick(self) -> None:
        with self.session_factory() as session:
            # Only a failed capacity read survives until the end of this tick.
            # A new transaction must retry even if inventory refresh is not due.
            session.info[_FAILED_CAPACITY] = {}
            session.info[_ADMISSION_RESUME] = self._resume_admission
            self._resume_admission = None
            # Plugins' steps before everything else: whatever a step queues is
            # placed and advanced by the rest of this same tick.
            self._run_plugin_steps(session)
            # Then the lease clock: a machine whose lease just ended takes no
            # new work this tick.
            self._advance_leases(session)

            self._process_stop_requests(session)
            self._refresh_k8s_capacity(session)
            self._refresh_datasets(session)
            # Cards held past their deadline come back before the queue runs.
            alloc_book.expire(session)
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

        # Retention never participates in the lifecycle transaction. Even a
        # failed connection or a rollback of this batch leaves the tick intact.
        try:
            with self.session_factory() as session:
                workspace_datasets.cleanup(session)
                session.commit()
        except Exception:
            logger.exception("dataset retention failed; retrying on the next tick")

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
            if allocation and (allocation.annotations or {}).get("cpu_only"):
                return
            names = list((allocation.held_cards or {}) if allocation else [])
            node = session.scalars(
                select(Node).where(Node.name == names[0])).first() if names else None
            if node is None:
                return
            info = self._machine_info(node)
            driver = self._driver_for(info)
            if getattr(type(driver), "run_in_image", None) in (
                None, DeploymentDriver.run_in_image
            ):
                return
            images = workspaces.engine_images(session, ws)
            model_path = workspaces.target_document(session, ws).get("model_path") or ""
            accelerator = vocabulary_store.accelerator_of(info)
            for engine, image in images:
                if vocabulary_store.needs_reading(session, engine, image, accelerator):
                    vocabulary_store.in_background(
                        self.session_factory, (f"image:{engine}:{accelerator}", image),
                        lambda engine=engine, image=image: EngineVocabulary(
                            **vocabulary_store.read_image(driver, info, engine, image)
                        ),
                    )
            if images and model_path and vocabulary_store.needs_model_reading(
                session, model_path
            ):
                vocabulary_store.in_background(
                    self.session_factory, ("model", model_path),
                    lambda: ModelConfig(**model_facts.read_model(
                        driver, info, images[0][1], model_path,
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

    # ------------------------------------------------------- node capacity

    @staticmethod
    def _record_k8s_capacity(session: Session, node: Node, probe: dict) -> None:
        from app.control import pools as pool_book

        record_capacity(node, probe)
        failures = session.info.get(_FAILED_CAPACITY)
        if failures is not None and node.gpu_free is None:
            # The same cluster can serve several independent selectors. Retain
            # only this node's refusal, never a positive admission decision.
            failures[node.id] = pool_book.capacity_problem(node, 1)

    def _capacity_deadline(self) -> float:
        # Reserve half a tick interval each for inventory and fresh admission.
        # This bounds waiting on capacity reads, not other work in the transaction.
        return time.monotonic() + (self.settings.worker_tick_seconds or 1) / 2

    def _read_capacity(
        self, node_id: int, driver: DeploymentDriver, info: MachineInfo, deadline: float,
    ) -> dict | None:
        """None defers an unstarted read. Late results never update a row or admit a job."""
        reads = self._capacity_reads
        for key, read in list(reads.items()):
            if read.done():
                del reads[key]
        if node_id in reads:
            return {"supported": False}
        remaining = deadline - time.monotonic()
        if remaining <= 0 or len(reads) >= _CAPACITY_MAX_READS:
            return None
        # No ORM objects cross the thread boundary. Never queue behind a full
        # pool or start a second probe while the first is still timing out.
        read = reads[node_id] = self._capacity_pool.submit(driver.probe_capacity, info)
        try:
            probe = read.result(timeout=remaining)
            return probe if time.monotonic() <= deadline else {"supported": False}
        except TimeoutError:
            read.cancel()
            return {"supported": False}

    def _refresh_k8s_capacity(self, session: Session) -> None:
        """Read each leased k8s machine's nodes again (hardware.record_capacity),
        so the cards it shows and the widest launch it accepts follow nodes
        being added, cordoned and filled by other workloads. For people and for
        refusing what no node could hold; placement is the cluster's."""
        if (not self._inventory_after
                and time.monotonic() - self._capacity_checked_at < CAPACITY_REFRESH_SECONDS):
            return
        nodes = session.scalars(
            select(Node)
            .join(Pool, Pool.id == Node.pool_id)
            .join(Cluster, Cluster.id == Pool.cluster_id)
            .where(Cluster.driver == "k8s", Node.state != NodeState.AWAY.value,
                   Node.id > self._inventory_after)
            .order_by(Node.id)
        ).all()
        deadline = self._capacity_deadline()
        for node in nodes:
            try:
                info = self._machine_info(node)
                probe = self._read_capacity(node.id, self._driver_for(info), info, deadline)
                if probe is None:
                    return  # resume here next tick, not after the full refresh interval
                self._record_k8s_capacity(session, node, probe)
            except Exception:
                self._record_k8s_capacity(session, node, {"supported": False})
                logger.exception("reading the nodes of %s failed", node.name)
            self._inventory_after = node.id
        self._inventory_after = 0
        self._capacity_checked_at = time.monotonic()

    # ------------------------------------------------------- dataset pinning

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
            if profile is None:
                continue
            try:
                # A bad profile, a failed build or a database error in its event
                # must not roll back other profiles or the scheduling tick.
                with session.begin_nested():
                    if not refresh.is_due(row.refresh_hours, profile, now):
                        continue
                    current = self.datasets.current(profile)
                    if current is not None and pinning.holders(session, row.name, current.build_id):
                        continue
                    build_row = self.datasets.trigger_build(int(profile["id"]))
                    self._event(
                        session, "dataset_refresh_requested",
                        payload={"profile": row.name, "build_row": build_row},
                    )
            except BuildInFlight:
                continue
            except Exception as exc:
                logger.warning("dataset refresh: %s: %s", row.name, exc)
                continue
            logger.info("asked %s for its %d-hourly sample (build %d)",
                        row.name, row.refresh_hours, build_row)

    # -------------------------------------------------------- machine leases

    def _advance_leases(self, session: Session) -> None:
        for node in session.scalars(select(Node)).all():
            try:
                if lease_expired(node) and not frozen_by_pause(session, node):
                    self._begin_drain(session, node, LeaseEndMode.POLITE.value,
                                      actor="worker", reason="lease_due")
                if node.lease_state != LeaseState.DRAINING.value:
                    continue
                self._advance_drain(session, node)
            except Exception:
                logger.exception("lease handling for %s failed", node.name)

    def _begin_drain(
        self, session: Session, node: Node, mode: str, actor: str, reason: str = ""
    ) -> None:
        node.lease_state = LeaseState.DRAINING.value
        node.lease_end_mode = mode
        self._event(
            session, "lease_end_requested",
            payload={"node": node.name, "mode": mode, "reason": reason, "by": actor},
        )
        logger.info("lease on %s is ending (%s, %s)", node.name, mode, reason or actor)

    def _advance_drain(self, session: Session, node: Node) -> None:
        live = session.scalars(
            select(Run).where(
                Run.id.in_(run_ids_on_node(node.id)),
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            )
        ).all()

        if live:
            if not drain_kills_running(node):
                return
            for run in live:
                if run.llmbench_submission_id:
                    self.bench.cancel(run.llmbench_submission_id)
                self._finish(session, run, RunStatus.KILLED, error="lease ended")
            return

        node.lease_state = LeaseState.RELEASED.value
        node.lease_released_at = _now()
        node.state = NodeState.AWAY.value
        self._event(
            session, "lease_released",
            payload={"node": node.name, "mode": node.lease_end_mode},
        )
        logger.info("lease on %s released; node handed back", node.name)

    # ------------------------------------------------------- policy sessions

    def _release_machine_if_idle(self, session: Session, node: Node) -> None:
        if node.state != NodeState.RESERVED.value:
            return
        if self._live_runs_on(session, node):
            return
        if self._teardown_pending_on(session, node):
            return
        if node_has_live_session(session, node):
            return
        if alloc_book.held_on(session, node):
            return
        node.state = NodeState.AVAILABLE.value

    def _release_allocated_machines(self, session: Session) -> None:
        reserved = session.scalars(
            select(Node).where(Node.state == NodeState.RESERVED.value)
        ).all()
        for node in reserved:
            self._release_machine_if_idle(session, node)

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
            elapsed = (_now() - (_as_utc(run.finished_at) or _now())).total_seconds()
            try:
                spec = self._spec_for(session, run)
                driver = self._driver_for(spec.machine)
                handle = driver.attach(spec)
            except Exception:
                logger.exception("teardown reap for run %d failed to attach", run.id)
                if elapsed >= giveup and run.status in TERMINAL_RUN_STATES:
                    self._quarantine_unreachable_run(session, run)
                continue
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
                    names = [rn.machine.name for rn in stuck]
                except Exception:
                    logger.exception("could not tell which node of run %d is stuck", run.id)
                    names = [run.host_node.name] if run.host_node is not None else []
                nodes = (
                    session.scalars(select(Node).where(Node.name.in_(names))).all()
                    if names
                    else []
                )
                for node in nodes or ([run.host_node] if run.host_node else []):
                    self._quarantine_machine(
                        session, node,
                        f"run {run.id} on {node.name} would not tear down after "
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

    def _quarantine_unreachable_run(self, session: Session, run: Run) -> None:
        # No handle means we cannot ask which ranks are still alive. Keep every
        # assigned node out of rotation, including a legacy master without a rank.
        ids = {rn.node_id for rn in nodes_of(session, run.id)}
        ids.add(run.node_id)
        ids.discard(None)
        nodes = session.scalars(select(Node).where(Node.id.in_(ids))).all()
        if not nodes or len(nodes) != len(ids):
            return
        for node in nodes:
            self._quarantine_machine(
                session, node,
                f"Run {run.id}: unable to verify teardown. Check the workload before reuse.",
            )
        run.teardown_pending = False
        self._event(
            session, "run_teardown_quarantined", run_id=run.id, job_id=run.job_id,
            campaign_id=run.campaign_id, payload={"node_ids": sorted(node.id for node in nodes)},
        )

    def _release_run_machines(self, session: Session, run: Run) -> None:
        released = False
        for rn in nodes_of(session, run.id):
            if rn.node_id is None:
                continue
            node = session.get(Node, rn.node_id)
            if node is not None:
                self._release_machine_if_idle(session, node)
                released = True
        if not released and run.host_node is not None:
            self._release_machine_if_idle(session, run.host_node)

    def _confirm_teardown(self, session: Session, run: Run) -> None:
        run.teardown_pending = False
        self._event(
            session, "run_teardown_confirmed",
            campaign_id=run.campaign_id, run_id=run.id,
            payload={"attempts": run.teardown_attempts},
        )
        self._release_run_machines(session, run)

    def _quarantine_machine(
        self, session: Session, node: Node | None, reason: str
    ) -> None:
        if node is None or node.needs_attention:
            return
        node.needs_attention = True
        node.attention_reason = reason
        node.attention_at = _now()
        self._event(
            session, "node_quarantined",
            payload={"node": node.name, "reason": reason},
        )
        logger.warning("node %s quarantined: %s", node.name, reason)

    @staticmethod
    def _machine_info(node: Node) -> MachineInfo:
        return MachineInfo.of(node)

    def _driver_for(self, machine: MachineInfo) -> DeploymentDriver:
        driver = self._cluster_driver(machine)
        if machine.cpu_only and isinstance(driver, K8sDriver):
            if driver.settings.k8s_workload_kind == "deployment":
                # Preserve the same endpoint and fixed port the scheduler reserved.
                return driver
            # Engine charts reserve GPUs. The platform mock runs as a CPU Deployment
            # in the same namespace, with the same selector, credentials and RBAC.
            return K8sDriver(
                api=driver.api,
                settings=replace(
                    driver.settings,
                    k8s_workload_kind="deployment",
                    k8s_service_nodeport=(
                        driver.settings.k8s_service_nodeport
                        if driver.settings.k8s_endpoint == "nodeport" else 0
                    ),
                ),
            )
        return driver

    def _cluster_driver(self, machine: MachineInfo) -> DeploymentDriver:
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
        key = (wanted, cluster_id)
        cached = self._drivers.get(key)
        if wanted == "k8s" and cluster_id and cached is not None and hasattr(cached, "settings"):
            # The resolver refreshes DB settings on its TTL. A long-lived
            # worker must adopt edits to the public endpoint without restart.
            if cached.settings != resolve_cluster(cluster_id):
                cached = None
        if cached is not None:
            return cached
        # Injected test doubles (CompletingDriver, NullDriver, etc.) carry a
        # non-substrate name and take precedence unless a per-(driver, cluster)
        # entry was explicitly cached in self._drivers.
        if self.driver.name not in ("ssh_docker", "k8s"):
            return self.driver
        # The platform default ssh_docker driver serves every ssh_docker cluster;
        # k8s clusters each get their own cached driver keyed by cluster_id.
        if wanted == self.driver.name and (wanted != "k8s" or not cluster_id):
            return self.driver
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
            # Already ended earlier in this loop: stopping a deployment stops
            # the benchmarks on it, which have stop requests of their own.
            if run is None or run.status in {s.value for s in TERMINAL_RUN_STATES}:
                continue
            if run.llmbench_submission_id:
                self.bench.cancel(run.llmbench_submission_id)
            # A person stopping a job's run means the job: it is cancelled,
            # not queued again as if the platform had cut it off.
            if run.job is not None and run.job.cancel_requested_at is None:
                run.job.cancel_requested_at = _now()
            self._finish(session, run, RunStatus.KILLED, error=USER_STOP_ERROR)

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

    # -------------------------------------------------------------- schedule

    def _schedule(self, session: Session) -> None:
        """The machine queue: everything waiting to run, in ticket order, one
        run per turn (orchestrator/queue_tickets.py).

        Waiters are every queued job outside an allocation, every waiting
        allocation, and whatever enabled plugins add (`Plugin.queue_waiters`).
        Each keeps a ticket while it waits.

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
            elif entry.kind == "job":
                admitted = self.place_job(session, entry.item, blocked=blocked, busy=busy)
            elif entry.kind == "allocation":
                admitted = self._grant_allocation(
                    session, entry.item, blocked=blocked, busy=busy,
                )
            else:
                admitted = False
            if admitted:
                book.served(entry)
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
        nodes = sorted(
            (n for n in (session.get(Node, nid) for nid in entry.busy) if n is not None),
            key=lambda n: n.id,
        )
        if not nodes:
            return ("", "")
        campaign_id = (
            entry.item.id if entry.kind == "campaign"
            else getattr(entry.item, "campaign_id", None)
        )
        for node in nodes:
            if entry.needs_port:
                port = port_busy_reason(session, node, campaign_id=campaign_id)
                if port is not None:
                    return (WaitingFor.NODE_PORT, port)
        node = nodes[0]
        ahead = held_by.get(node.id)
        if ahead is not None and ahead is not entry:
            if node.id not in ahead.busy:
                return (WaitingFor.NODE_PORT, (
                    f"behind {ahead.ticket.label}: the node port {node.name} shares "
                    "goes to it first"
                ))
            return (
                WaitingFor.CARDS, f"behind {ahead.ticket.label}, which waits for {node.name}",
            )
        why = self._occupancy_reason(session, entry, node, campaign_id)
        return (WaitingFor.CARDS, f"{node.name}: {why}" if why else
                f"no room on {node.name} yet")

    def _occupancy_reason(
        self, session: Session, entry: Entry, node: Node, campaign_id: int | None
    ) -> str | None:
        if entry.kind == "job":
            job = entry.item
            return busy_reason(
                session, node, cards=job_book.cards_of(job), share=bool(job.share_machine),
            )
        if entry.kind == "allocation":
            row = entry.item
            return busy_reason(
                session, node, cards=row.cards, share=bool(row.share_machine),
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
            session, node, cards=cards, share=bool(campaign.share_machine),
            campaign_id=campaign_id,
        )

    def _free_cards_for(
        self,
        session: Session,
        node: Node,
        *,
        share: bool,
        campaign_id: int | None,
        blocked: set[int] | frozenset[int],
        busy: set[int],
        reasons: dict[str, str] | None = None,
    ) -> tuple[list[int], list[Run]] | None:
        def unavailable(reason: str = "busy") -> None:
            busy.add(node.id)
            if reasons is not None:
                reasons[node.name] = reason

        if node.id in blocked and not (
            campaign_id is not None and holds(session, node, campaign_id)
        ):
            return unavailable(alloc_book.EARLIER)
        held = reservations_on(session, node, exclude_campaign=campaign_id)
        if held and (not share or any(not r.share for r in held)):
            return unavailable(alloc_book.EXCLUSIVE)
        reserved_cards = sum(r.cards for r in held)
        allocated = alloc_book.held_on(session, node)
        if allocated and not is_node_pool(node) and (
            not share or any(not row.share_machine for row in allocated)
        ):
            return unavailable(alloc_book.EXCLUSIVE)
        if port_busy_reason(session, node, campaign_id=campaign_id):
            return unavailable()
        if node_hosts_live_gang(session, node.id):
            return unavailable()

        live = self._live_runs_on(session, node)
        if live and not self._may_share(session, share, live, node):
            return unavailable(alloc_book.EXCLUSIVE)
        blockers = live + self._teardown_pending_on(session, node)
        run_nodes = self._live_nodes_on(session, node) + self._teardown_pending_nodes_on(
            session, node
        )
        if node.gpu_count > 0 and any(not (rn.gpu_indices or []) for rn in run_nodes):
            return unavailable()

        if node.gpu_count <= 0:
            if blockers or held or allocated:
                return unavailable()
            return [], blockers
        taken = {index for rn in run_nodes for index in (rn.gpu_indices or [])}
        taken |= alloc_book.taken_on(session, node)
        free = free_indices(node.gpu_count, taken)
        return free[: max(0, len(free) - reserved_cards)], blockers

    # ------------------------------------------------------------ jobs

    def _job_nodes(self, session: Session, job: Job) -> list[Node]:
        from app.control import pools as pool_book

        if not job.pool_id and not job.node_ids:
            job.annotations = {**(job.annotations or {}), "placement_blocker": "missing placement"}
            return []
        candidates = pool_book.resolve_placement_nodes(
            session,
            pool_id=job.pool_id,
            node_ids=list(job.node_ids or []) or None,
            include_away=False,
        )
        return [
            n for n in candidates
            if not n.needs_attention
            and accepts_new_work(n)
            and (is_node_pool(n) or not node_has_live_session(session, n))
        ]

    def place_job(
        self,
        session: Session,
        job: Job,
        *,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        busy = set() if busy is None else busy
        if job.status != JobStatus.QUEUED.value or job.cancel_requested_at is not None:
            return False
        from app.control import pools as pool_book

        # Jobs queued before rule binding was required must not claim a device.
        if evaluation_rules_missing(job.benchmark_pin):
            job_book.refuse(
                session, job, "evaluation_rules_missing",
                "No pinned evaluation rules for managed measurement",
            )
            return True
        plan = job_book.plan_for(job)
        world = job_book.cards_of(job)
        if int(job.nodes_count or 1) > 1 or job.gang_name:
            return self._place_job_gang(session, job, plan, world, blocked, busy)
        for node in self._job_nodes(session, job):
            cpu = pool_book.cpu_node(node)
            problem = self._can_place(session, node, 0 if cpu else world, {"cpu_only": cpu})
            if problem:
                job.annotations = {**(job.annotations or {}), "placement_blocker": problem}
                continue
            found = self._free_cards_for(
                session, node, share=bool(job.share_machine), campaign_id=None,
                blocked=blocked, busy=busy,
            )
            if found is None:
                continue
            free, blockers = found
            if node.gpu_count <= 0:
                cards: list[int] = []
            elif len(free) < world:
                if node.gpu_count >= world:
                    busy.add(node.id)
                continue
            else:
                cards = free[:world]
            if "placement_blocker" in (job.annotations or {}):
                job.annotations = {
                    k: v for k, v in job.annotations.items() if k != "placement_blocker"
                }
            self._create_run(session, plan, node, None, cards, blockers, job=job)
            return True
        return False

    def _place_allocation_jobs(self, session: Session) -> None:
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
            held_map = dict(row.held_cards or {})
            if len(held_map) > 1 and int(job.nodes_count or 1) > 1:
                # Multi-node allocation gang job
                gang_nodes: list[Node] = []
                node_plan: list[tuple[Node, list[int]]] = []
                per_node = world // len(held_map) if world % len(held_map) == 0 else 0
                ok = per_node > 0
                for name, held in held_map.items():
                    node = session.scalars(select(Node).where(Node.name == name)).first()
                    if node is None or not accepts_new_work(node) or node.needs_attention:
                        ok = False
                        break
                    blockers = self._live_runs_on(session, node) + self._teardown_pending_on(
                        session, node
                    )
                    if blockers or len(held) < per_node:
                        ok = False
                        break
                    gang_nodes.append(node)
                    node_plan.append((node, list(held[:per_node])))
                if ok and gang_nodes:
                    port = self._free_port_across(session, plan, gang_nodes)
                    master = gang_nodes[0]
                    pool = session.get(Pool, master.pool_id)
                    dist_port = (
                        int(pool.dist_port)
                        if pool is not None and pool.dist_port
                        else self._free_dist_port(session, master, exclude={port})
                    )
                    self._create_run(
                        session, plan, master, None, node_plan[0][1], [],
                        node_plan=node_plan, service_port=port, dist_port=dist_port,
                        gang_name=row.gang_name or "", job=job,
                    )
                continue

            for name, held in held_map.items():
                node = session.scalars(select(Node).where(Node.name == name)).first()
                if node is None or port_busy_reason(session, node):
                    continue
                if not accepts_new_work(node) or node.needs_attention:
                    continue
                live = self._live_runs_on(session, node)
                blockers = live + self._teardown_pending_on(session, node)
                mine = [r for r in blockers
                        if r.job_id and (r.job.allocation_id if r.job else None) == row.id]
                if node.gpu_count <= 0 or (
                    row.cards == 0 and (row.annotations or {}).get("cpu_only")
                ):
                    if mine:
                        continue
                    cards: list[int] = []
                else:
                    used = {i for r in mine for rn in nodes_of(session, r.id)
                            for i in (rn.gpu_indices or [])}
                    free = [i for i in held if i not in used]
                    if len(free) < world:
                        continue
                    cards = free[:world]
                self._create_run(session, plan, node, None, cards, blockers, job=job)
                break

    def _place_on_deployment(self, session: Session, job: Job) -> None:
        deployment = session.get(Job, job.deployment_id) if job.deployment_id else None
        engine = job_book.live_run(session, deployment) if deployment is not None else None
        if deployment is None or deployment.status in JOB_TERMINAL or (
            deployment.cancel_requested_at is not None
        ):
            job_book.refuse(session, job, "deployment_gone",
                            f"deployment {job.deployment_id} is no longer up")
            return
        if engine is None or engine.status != RunStatus.SERVING.value:
            return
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
            node_id=engine.node_id,
            pool_id=engine.pool_id,
            kind=RunKind.EXTERNAL.value,
            status=RunStatus.HEALTH_CHECK.value,
            endpoint_url=engine.endpoint_url,
            gpu_indices=[],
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
        """Place a multi-node / PP job across a gang inside its Pool."""
        from app.control import pools as pool_book

        pool = session.get(Pool, job.pool_id) if job.pool_id else None
        if pool is None:
            return False
        wanted = max(2, int(job.nodes_count or 2))
        candidates = pool_book.resolve_gang_candidates(
            session,
            pool,
            nodes_count=wanted,
            pinned_node_ids=list(job.node_ids or []) or None,
            gang_name=job.gang_name or "", blocked=blocked,
            eligible=lambda n: not self._can_place(session, n, max(1, world // wanted), {}),
        )
        for gname, members in candidates:
            ready_members = self._gang_members(session, members, None, blocked, busy)
            if ready_members is None:
                continue
            nodes = len(ready_members)
            per_node_capacity = min(n.gpu_count for n in ready_members)
            if world < nodes or world % nodes or world // nodes > per_node_capacity:
                continue
            per_node = world // nodes
            node_plan = [(n, list(range(per_node))) for n in ready_members]
            port = self._free_port_across(session, plan, ready_members)
            master = ready_members[0]
            dist_port = (
                int(pool.dist_port)
                if pool.dist_port
                else self._free_dist_port(session, master, exclude={port})
            )
            self._create_run(
                session, plan, master, None, node_plan[0][1], [],
                node_plan=node_plan, service_port=port, dist_port=dist_port,
                gang_name=gname, job=job,
            )
            return True
        return False

    def _can_place(self, session: Session, node: Node, cards: int, context: dict) -> str:
        """Check the lease and fresh capacity before testing local occupancy."""
        from app.control import pools as pool_book

        if not accepts_new_work(node) or node.needs_attention or lease_expired(node):
            return "unavailable, quarantined or draining"
        if not cards:
            return "" if context.get("cpu_only") else "no GPU requested"
        if node.driver == "k8s" and session.info.get(_ADMISSION_RESUME):
            # Give last tick's first deferred node a turn. If it left the queue,
            # this preference expires with this tick's session.
            if node.id != session.info[_ADMISSION_RESUME]:
                return _DEFERRED
            session.info.pop(_ADMISSION_RESUME)
        if reason := session.info.get(_FAILED_CAPACITY, {}).get(node.id):
            return reason
        if node.driver == "k8s":
            try:
                info = self._machine_info(node)
                driver = self._driver_for(info)
                deadline = session.info.setdefault(_ADMISSION_DEADLINE, self._capacity_deadline())
                probe = self._read_capacity(node.id, driver, info, deadline)
                if probe is None:
                    self._resume_admission = self._resume_admission or node.id
                    return _DEFERRED
                types = probe.get("gpu_types") or []
                if len(set(types)) > 1 or (probe.get("gpu_type") and node.gpu_type
                                            and probe["gpu_type"] != node.gpu_type):
                    return "GPU type changed"
                self._record_k8s_capacity(session, node, probe)
            except Exception:
                self._record_k8s_capacity(session, node, {"supported": False})
                return pool_book.capacity_problem(node, cards)
        return pool_book.capacity_problem(node, cards)

    def _allocation_weights(self, node: Node, row: Allocation) -> tuple[list[str], str]:
        """Only probe a candidate that could receive the allocation this tick."""
        from app.control import pools as pool_book

        context = row.annotations or {}
        if not row.cards or not context.get("model_path"):
            return [], ""
        try:
            info = self._machine_info(node)
            presence = self._driver_for(info).model_presence(
                info, image=context.get("image") or "", model_path=context["model_path"]
            )
        except Exception as exc:
            return [], f"weight check failed: {str(exc)[:160]}"
        return pool_book.weight_hosts(node, presence, row.cards)

    def _grant_allocation(
        self,
        session: Session,
        row: Allocation,
        *,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        """Reserve exactly the requested shape in one pool. Never expand a stale pin."""
        from app.control import pools as pool_book

        busy = set() if busy is None else busy
        context = row.annotations or {}
        nodes_count = max(1, int(row.nodes_count or 1))
        candidates = pool_book.grant_nodes(session, {
            "pool_id": row.pool_id, "node_ids": row.node_ids,
            "candidate_pool_ids": context.get("candidate_pool_ids"),
            "gpu_type": context.get("gpu_type"),
        })
        if not candidates:
            alloc_book.release_allocation(
                session, row, reason="unplaceable: node or pool pin changed"
            )
            return False
        waiting: set[int] = set()
        reasons = {}
        eligible = []
        for node in candidates:
            if node.id in blocked or (
                not is_node_pool(node) and node_has_live_session(session, node)
            ):
                waiting.add(node.id)
                reasons[node.name] = alloc_book.EARLIER if node.id in blocked else "busy"
                continue
            problem = self._can_place(session, node, row.cards, context)
            if problem:
                reasons[node.name] = problem
                continue
            if nodes_count > 1:
                if pool_book.node_blockers(session, node):
                    waiting.add(node.id)
                    reasons[node.name] = "unavailable for gang"
                    continue
                # Dynamic SSH gangs need all eligible members before grouping.
                _, problem = self._allocation_weights(node, row)
                if problem:
                    reasons[node.name] = problem
                    continue
            eligible.append(node)
        for name, members in pool_book.placement_groups(
            eligible, nodes_count=nodes_count, gang_name=row.gang_name or "",
        ):
            if nodes_count > 1:
                if self._gang_members(session, members, None, blocked, waiting) is None:
                    continue
                grants = {n.name: list(range(row.cards)) for n in members}
                hosts = []
            else:
                node = members[0]
                found = self._free_cards_for(
                    session, node, share=bool(row.share_machine), campaign_id=None,
                    blocked=blocked, busy=waiting, reasons=reasons,
                )
                if found is None:
                    continue
                if len(found[0]) < row.cards:
                    waiting.add(node.id)
                    reasons[node.name] = alloc_book.SHORTAGE
                    continue
                # A Kubernetes weights check launches a synchronous probe Job.
                # A waiting workspace must not launch one on every worker tick.
                hosts, problem = self._allocation_weights(node, row)
                if problem:
                    reasons[node.name] = problem
                    continue
                grants = {node.name: found[0][:row.cards]}
            row.pool_id = members[0].pool_id
            row.gang_name = name
            row.annotations = {**context, "placement_blockers": reasons,
                               "weight_hosts": hosts,
                               "assigned_node_ids": [n.id for n in members]}
            alloc_book.grant(session, row, grants)
            for n in members:
                n.state = NodeState.RESERVED.value
            return True
        if not pool_book.placement_groups(
            candidates, nodes_count=nodes_count, gang_name=row.gang_name
        ):
            alloc_book.release_allocation(
                session, row, reason="unplaceable: requested topology changed"
            )
        elif all(n.driver != "k8s" and 0 < n.gpu_count < row.cards for n in candidates):
            alloc_book.release_allocation(
                session, row, reason=f"unplaceable: no pool node has {row.cards} cards",
            )
        row.annotations = {**context, "placement_blockers": reasons}
        busy.update(waiting)
        return False


    def _gang_members(
        self,
        session: Session,
        members: list[Node],
        campaign_id: int | None,
        blocked: set[int] | frozenset[int],
        busy: set[int] | None,
    ) -> list[Node] | None:
        if len(members) < 2:
            return None
        if (
            not self._nodes_idle_for_gang(session, members)
            or any(
                n.id in blocked
                and not (campaign_id is not None and holds(session, n, campaign_id))
                for n in members
            )
            or any(reservations_on(session, n, exclude_campaign=campaign_id) for n in members)
        ):
            if busy is not None and all(
                accepts_new_work(n) and not n.needs_attention
                for n in members
            ):
                busy.update(n.id for n in members)
            return None
        if any((n.driver or "ssh_docker") != "ssh_docker" for n in members):
            logger.info(
                "gang %s spans a non-ssh substrate; multi-node launch is not implemented yet",
                [n.name for n in members],
            )
            return None
        return members

    def _free_port_across(
        self, session: Session, campaign: Campaign | job_book.JobPlan, nodes: list[Node]
    ) -> int:
        used: set[int] = set()
        for node in nodes:
            for run in self._live_runs_on(session, node) + self._teardown_pending_on(
                session, node
            ):
                used.add(run.service_port or (run.campaign.service_port if run.campaign else 0))
        used.discard(0)
        port = campaign.service_port
        for _ in range(256):
            if port not in used and not 30000 <= port <= 32767:
                return port
            port += 1
        return campaign.service_port

    def _free_dist_port(
        self, session: Session, master: Node, exclude: set[int] | None = None
    ) -> int:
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
        node: Node,
        candidate: Candidate | None,
        cards: list[int],
        blockers: list[Run],
        *,
        node_plan: list[tuple[Node, list[int]]] | None = None,
        service_port: int | None = None,
        dist_port: int = 0,
        gang_name: str = "",
        job: Job | None = None,
    ) -> None:
        for member, _ in (node_plan or [(node, cards)]):
            member.state = NodeState.RESERVED.value
        run = Run(
            campaign_id=campaign.id if job is None else None,
            candidate_id=candidate.id if candidate is not None else None,
            job_id=job.id if job is not None else None,
            kind=(RunKind.DEPLOYMENT.value
                  if job is not None and job.mode == JobMode.DEPLOY.value
                  else RunKind.EXPERIMENT.value),
            benchmark_slug=job.benchmark_slug if job is not None else "",
            node_id=node.id,
            pool_id=node.pool_id,
            status=RunStatus.PENDING.value,
            gpu_indices=cards,
            service_port=(
                service_port if service_port is not None
                else self._free_port(campaign, blockers)
            ),
            dist_port=dist_port,
            gang_name=gang_name,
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
        for rank, (member, member_cards) in enumerate(node_plan or []):
            if rank == 0:
                continue
            session.add(
                RunNode(
                    run_id=run.id,
                    node_id=member.id,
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
                "node": node.name,
                "pool_id": node.pool_id,
                "config": candidate.config if candidate is not None else {},
                "config_id": job.config_id if job is not None else None,
                "gpus": cards,
                "port": run.service_port,
                "sharing_with": [r.id for r in blockers],
                "nodes": [member.name for member, _ in (node_plan or [])],
                "dist_port": dist_port,
                "gang_name": gang_name,
            },
        )

    def _live_runs_on(self, session: Session, node: Node) -> list[Run]:
        return live_runs_on(session, node)

    def _teardown_pending_on(self, session: Session, node: Node) -> list[Run]:
        return teardown_pending_on(session, node)

    def _live_nodes_on(self, session: Session, node: Node) -> list[RunNode]:
        return list(
            session.scalars(
                select(RunNode)
                .join(Run, Run.id == RunNode.run_id)
                .where(
                    RunNode.node_id == node.id,
                    Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
                )
            ).all()
        )

    def _teardown_pending_nodes_on(self, session: Session, node: Node) -> list[RunNode]:
        return list(
            session.scalars(
                select(RunNode)
                .join(Run, Run.id == RunNode.run_id)
                .where(
                    RunNode.node_id == node.id,
                    Run.teardown_pending.is_(True),
                )
            ).all()
        )

    def _may_share(
        self, session: Session, share: bool, live: list[Run], node: Node
    ) -> bool:
        if is_node_pool(node):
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
            node = session.get(Node, run.node_id) if run.node_id else None
            held = port_busy_reason(session, node, exclude_run=run.id) if node else None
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
                if run.job_id and run.job.workspace_id:
                    from app.workspaces.engines import placement_error

                    problem = placement_error(session, run.job, run.env_snapshot or {})
                    if problem:
                        self._capture_failure(
                            session, run, handle, failure_class="configuration", error=problem,
                        )
                        return
                self._transition(session, run, RunStatus.HEALTH_CHECK)
            elif state == DeploymentState.CRASHED:
                self._capture_failure(session, run, handle)
            else:
                # Two clocks: a cold image pull gets a generous budget, the
                # model load a tighter one from when its container started — so a
                # slow first pull no longer trips a false ready_timeout.
                timed_out, why, waiting, kind = self._startup_timed_out(run, driver, handle)
                if timed_out:
                    self._capture_failure(
                        session, run, handle, failure_class="ready_timeout", error=why,
                    )
                else:
                    # Queued, or no longer queued — either way say so before
                    # the status transition, so a run that has been waiting
                    # since 19:40 reads as waiting and not as a launch that has
                    # been LAUNCHING for three hours. WHAT it waits for comes
                    # from the substrate: cards that are busy clear on their
                    # own, a pod no node matches does not, and calling the
                    # second one "waiting for cards" sent readers to look at a
                    # busy cluster instead of at the labels.
                    self._note_placement(session, run, waiting, kind if waiting else "")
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
                context = self._bench_context(run)
                bench_ref = self.bench.start(
                    run.endpoint_url,
                    campaign.served_model_name,
                    context,
                )
            except EvaluatorBusy as exc:
                # Quota/cordon — the config is fine, the platform is busy.
                # Stay in HEALTH_CHECK and try again next tick.
                logger.info("run %d waiting for the benchmark platform: %s", run.id, exc)
                return
            except SubmissionUnconfirmed as exc:
                self._fail(session, run, "submission_unknown", str(exc))
                return
            except EvaluatorRejected as exc:
                # The benchmark platform refused this endpoint (preflight) —
                # that is a verdict on the run, not a transient condition.
                self._fail(session, run, "bench_preflight", str(exc)[:2000])
                return
            run.llmbench_submission_id = bench_ref
            run.benchmark_receipt = context.get("receipt") or None
            self._transition(session, run, RunStatus.BENCHING)

        elif run.status == RunStatus.BENCHING.value:
            pin = (run.job.benchmark_pin if run.job else None) or {}
            kwargs = {"managed": True} if pin.get("measurement_only") else {}
            outcome = self.bench.poll(run.llmbench_submission_id, **kwargs)
            if outcome.status == EvalStatus.RUNNING:
                _note_progress(run, outcome)
                return
            outcome = checked_outcome(run, outcome)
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
                context = self._bench_context(run)
                bench_ref = self.bench.start(
                    run.endpoint_url, served_model, context
                )
            except EvaluatorBusy as exc:
                logger.info("baseline run %d waiting for the platform: %s", run.id, exc)
                return
            except SubmissionUnconfirmed as exc:
                self._fail(session, run, "submission_unknown", str(exc))
                return
            except EvaluatorRejected as exc:
                self._fail(session, run, "bench_preflight", str(exc)[:2000])
                return
            run.llmbench_submission_id = bench_ref
            run.benchmark_receipt = context.get("receipt") or None
            self._transition(session, run, RunStatus.BENCHING)

        elif run.status == RunStatus.BENCHING.value:
            pin = (run.job.benchmark_pin if run.job else None) or {}
            kwargs = {"managed": True} if pin.get("measurement_only") else {}
            outcome = self.bench.poll(run.llmbench_submission_id, **kwargs)
            if outcome.status == EvalStatus.RUNNING:
                _note_progress(run, outcome)
                return
            outcome = checked_outcome(run, outcome)
            self._record_result(session, run, "llmbench", outcome)
            if outcome.status == EvalStatus.PASSED:
                self._finish(session, run, RunStatus.SUCCEEDED)
            else:
                self._fail(session, run, _bench_failure_class(outcome), outcome.error)

    # --------------------------------------------------------------- enforce

    def _enforce_windows(self, session: Session) -> None:
        """Each live job run against its job's deadline and cancel."""
        live_runs = session.scalars(
            select(Run).where(
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
                Run.job_id.is_not(None),
            )
        ).all()
        for run in live_runs:
            self._enforce_job(session, run)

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
        # A committed run survives a worker restart. Its own creation time
        # also separates run counters of independent AutoTune installations.
        created = _as_utc(run.created_at)
        if run.id is None or created is None:
            raise EvaluatorRejected("A persisted run is required before submitting to LLMBench")
        identity = f"autotune-run-v1/{run.id}/{created.astimezone(UTC).isoformat()}"
        context: dict = {
            "submission_key": hashlib.sha256(identity.encode()).hexdigest(),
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
        if run.host_node is not None:
            cards = config_cards(campaign, config)
            session = Session.object_session(run)
            engine_run = run.launch_run_id or run.id
            machine_count = len(nodes_of(session, engine_run)) if session is not None else 1
            machine_count = max(1, machine_count)
            context["hardware"] = {
                "cards_per_machine": max(1, cards // machine_count)
                if cards else (run.host_node.gpu_count or None),
                "machine_count": machine_count,
                "card_type": run.host_node.gpu_type or None,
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
        if ui:
            # A job's run opens on the runs page; an old campaign's link
            # redirects there too (the UI's /campaigns/:id route).
            context["source_url"] = (
                f"{ui}/runs?run={run.id}" if run.job_id is not None
                else f"{ui}/campaigns/{campaign.id}"
            )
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
        if run.job is not None:
            if isinstance(self.bench, LLMBenchEvaluator) and not (
                (run.job.benchmark_pin or {}).get("benchmark_hash")
            ):
                raise EvaluatorRejected("Unverified benchmark. Please re-submit this job.")
            apply_pin(context, run.job.benchmark_pin or {})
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
        for rn in nodes_of(session, run.id):
            node = session.get(Node, rn.node_id) if rn.node_id else None
            if node is None:
                continue
            info = self._machine_info(node)
            assignments.append(
                NodeAssignment(
                    machine=info,
                    gpu_indices=list(rn.gpu_indices or []),
                    rank=rn.rank,
                    container_name=rn.container_name
                    or f"autotune-run-{run.id}"
                    + ("" if rn.rank == 0 else f"-r{rn.rank}"),
                    data_host=info.interior_host,
                )
            )
        if assignments:
            return assignments
        if run.host_node is None:
            return []
        info = self._machine_info(run.host_node)
        return [
            NodeAssignment(
                machine=info,
                gpu_indices=list(run.gpu_indices or []),
                rank=0,
                container_name=run.container_name or f"autotune-run-{run.id}",
                data_host=info.interior_host,
            )
        ]

    def _pool_for_run(self, session: Session, run: Run) -> Pool | None:
        if run.pool_id:
            return session.get(Pool, run.pool_id)
        if run.host_node is not None:
            return run.host_node.pool or session.get(Pool, run.host_node.pool_id)
        return None

    def _spec_for(self, session: Session, run: Run) -> LaunchSpec:
        campaign = plan_of(run)
        config = config_of(run)
        node = run.host_node
        assert node is not None
        nodes = self._node_assignments(session, run)
        allocation = (
            session.get(Allocation, run.job.allocation_id)
            if run.job and run.job.allocation_id and not run.gpu_indices else None
        )
        cpu_only = bool(
            allocation and allocation.cards == 0 and (allocation.annotations or {}).get("cpu_only")
        )
        if cpu_only:
            for assignment in nodes:
                assignment.machine = assignment.machine.model_copy(
                    update={"gpu_count": 0, "gpu_type": "CPU", "cpu_only": True}
                )
        master_info = nodes[0].machine if nodes else self._machine_info(node)
        stored = base_recipe(campaign)
        recipe = run_recipe(campaign, config, run.image or "")
        if stored is not None:
            engine_args, config_env = job_book.engine_args(recipe), dict(recipe.env())
        else:
            flat, _ = split_flat(config)
            engine_args, config_env = split_env(flat)
        env = {**(campaign.extra_env or {}), **config_env}
        volumes = dict(campaign.extra_volumes or {})
        pool = self._pool_for_run(session, run)
        if cpu_only:
            env["NVIDIA_VISIBLE_DEVICES"] = "void"
            volumes = {}
        elif pool is not None:
            env.update(pool.extra_env or {})
            if len(nodes) > 1:
                env.update(pool.nccl_env or {})
            volumes = merge_volumes(volumes, pool.extra_volumes or {})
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
        """Save the end of each live engine's log, every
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
        live: dict[tuple[str, int], Run] = {("run", r.id): r for r in runs}
        for key in self._log_snapshots.due(list(live), interval):
            self._log_snapshots.mark(key)
            try:
                self._save_run_log(live[key], self._read_engine_log(session, live[key]))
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
        if run.host_node is not None and run.host_node.gpu_type:
            snapshot.setdefault("machine_gpu_type", run.host_node.gpu_type)
        card_type = snapshot.get("card_type") or (
            run.host_node.gpu_type if run.host_node is not None else ""
        )
        if card_type:
            snapshot["card_type_source"] = "driver" if snapshot.get("card_type") else "machine"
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

    def _startup_timed_out(self, run: Run, driver, handle) -> tuple[bool, str, str, str]:
        """Has a coming-up run overrun its budget — and if so, which one.

        Two clocks (see Settings.image_pull_timeout_minutes): while the pod is
        still scheduling or pulling its image, the generous pull budget from
        launch; once a container is running, the tight ready budget from when it
        started. A substrate that cannot tell the phases apart ('unknown') keeps
        the old single ready-timeout.

        Returns (timed_out, why, waiting, kind): `waiting` is a human reason
        the run is QUEUED rather than late — set only for placement the
        substrate calls transient, which never times out at all — and `kind`
        is the WaitingFor value it reads as (busy cards, or no matching node).
        """
        if run.started_at is None:
            return (False, "", "", "")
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
                              "min after its container started", "", "")
            return (False, "", "", "")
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
                        return (False, "", early[1], waiting_kind_for(early[0]))
                    if early[0] == "unplaceable":
                        return (True, early[1], "", "")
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
                        return (False, "", reason[1], waiting_kind_for(reason[0]))
                    return (True, reason[1], "", "")
                return (True, f"pod still not running {self.settings.image_pull_timeout_minutes} "
                              "min after launch (scheduling / image pull)", "", "")
            return (False, "", "", "")
        # Unknown substrate: the original single-timeout behaviour, unchanged.
        if now - started > ready_limit:
            return (True, f"not ready after {ready_minutes} min", "", "")
        return (False, "", "", "")

    def _record_result(self, session: Session, run: Run, source: str, outcome) -> None:
        result = Result(
            run_id=run.id,
            source=source,
            passed=outcome.status == EvalStatus.PASSED,
            score=outcome.metrics.get("score_total"),
            metrics=outcome.metrics,
            raw=outcome.raw,
        )
        if source == "llmbench":
            # A benchmark result is a measurement of the config the run ran,
            # on the benchmark LLMBench stamped it with (app/ledger). It is
            # judged by whoever asked for it (a Hub track, an agent), against
            # its own objective, not here.
            config = ledger_configs.of_run(session, run)
            result.config_id = config.id if config is not None else None
            result.benchmark_hash = str((outcome.raw or {}).get("benchmark_config_hash") or "")[:16]
            result.method = "llmbench"
            result.feasible = result.passed
        session.add(result)

    def _nodes_idle_for_gang(self, session: Session, members: list[Node]) -> bool:
        for node in members:
            if not accepts_new_work(node) or node.needs_attention:
                return False
            if node.gpu_count <= 0:
                return False
            if node_has_live_session(session, node):
                return False
            if self._live_runs_on(session, node) or self._teardown_pending_on(session, node):
                return False
            if alloc_book.held_on(session, node):
                return False
        return True

    # --------------------------------------------------------- confirmation

    # --------------------------------------------------------- verification

    def _event(self, session: Session, kind: str, **kwargs) -> None:
        payload = kwargs.pop("payload", {})
        session.add(Event(actor="worker", kind=kind, payload=payload, **kwargs))
