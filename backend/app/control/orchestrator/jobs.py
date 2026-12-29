"""Jobs: one config measured once, with no campaign underneath.

A job launches its config record on the machines it names, gates on liveness
(retried, never on speed), runs its benchmark module by module, and releases
the engine. It does that as a run, through the same state machine every run
goes through (Supervisor._advance_one); the run carries the job instead of a
campaign and a candidate, and `plan_of` answers what the run launches from
the job, in the names that state machine reads off a campaign.

Its life, on the job row:

    queued ─▶ launching ─▶ gating ─▶ benchmarking ─▶ releasing ─▶ done
       ▲          │           │            │                      failed
       └── infrastructure failure (up to MAX_ATTEMPTS), back in line  cancelled

- queued: a waiter in the machine queue (Supervisor._schedule), in arrival
  order with everything else; placed on its machines when they are free.
- the run's status moves the job's (`sync`, every tick); each step records
  when it started and ended.
- an infrastructure failure (a machine lost, a pod unplaceable) queues the job
  again, at the back; anything the config did ends it.
- a benchmark that ran to the end is a measurement even when the config
  failed its redlines: the job is done, and the result says how it did.
- cancel and the deadline stop the run where it is.

In a workspace a job has a mode (JobMode). "measure" is the above. "deploy"
is the agent's deployment: launch and gate, then serve on the allocation
until released (cancelled, or the workspace's deadline), and end done. It
fails if it never served or its engine died while serving; only one that
never served is queued again. "bench" measures a serving deployment: gate
and benchmark, no launch and no release, placed when its deployment serves
and nothing else is benchmarking it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from app.control.engines import ALLOWED_ENGINES
from app.control.launch.failures import is_infrastructure
from app.control.orchestrator.lifecycle import as_utc, now
from app.control.recipe.check import CONTEXT_FLAGS
from app.control.recipe.legacy import from_fields
from app.control.recipe.model import Recipe
from app.control.recipe.shape import shape
from app.db.models import (
    JOB_TERMINAL,
    TERMINAL_RUN_STATES,
    ConfigRecord,
    Event,
    Job,
    JobMode,
    JobStatus,
    Result,
    Run,
    RunStatus,
)
from app.schemas.core import served_name_for

logger = logging.getLogger(__name__)

# Placements a job gets before an infrastructure failure ends it.
MAX_ATTEMPTS = 3
# The port an engine is asked to listen on when nothing else says; the next
# free one on the machine is taken (Supervisor._free_port).
DEFAULT_PORT = 28200

STEPS = ("launch", "gate", "serve", "benchmark", "release")
# A run the platform stopped before the job's deadline (a lease ending, a
# machine drained): queued again, like an infrastructure failure.
INTERRUPTED = "interrupted"


_STEP_OF_RUN = {
    RunStatus.PENDING.value: ("launch", JobStatus.LAUNCHING),
    RunStatus.LAUNCHING.value: ("launch", JobStatus.LAUNCHING),
    RunStatus.WAITING_READY.value: ("launch", JobStatus.LAUNCHING),
    RunStatus.HEALTH_CHECK.value: ("gate", JobStatus.GATING),
    RunStatus.BENCHING.value: ("benchmark", JobStatus.BENCHMARKING),
    RunStatus.SERVING.value: ("serve", JobStatus.SERVING),
}


class JobRefused(ValueError):
    """The job cannot be made as asked; the message says why."""


# -- what a job's run launches --------------------------------------------------


def host_volumes(recipe: Recipe) -> dict[str, str]:
    """The recipe's host-path volumes as the launch drivers take them,
    {host path: mount path[:ro]}: what a driver that applies flags, env and
    volumes only (ssh_docker, a Deployment) mounts. A recipe's other volume
    kinds only an LLMService can mount."""
    values = recipe.values or {}
    mounts = {m.get("name"): m for m in values.get("volumeMounts") or [] if isinstance(m, dict)}
    out: dict[str, str] = {}
    for volume in values.get("volumes") or []:
        if not isinstance(volume, dict):
            continue
        host = (volume.get("hostPath") or {}).get("path")
        mount = mounts.get(volume.get("name"))
        if not host or mount is None or not mount.get("mountPath"):
            continue
        out[str(host)] = str(mount["mountPath"]) + (":ro" if mount.get("readOnly") else "")
    return out


def engine_args(recipe: Recipe) -> dict[str, Any]:
    """The exact flat flags used by the command drivers."""
    flags = dict(recipe.flags())
    context = str((recipe.values.get("model") or {}).get("contextLength") or "")
    if context and not CONTEXT_FLAGS & set(flags):
        flags["max_model_len" if recipe.engine == "vllm" else "context_length"] = context
    return flags


def command_recipe(document: dict, files: dict | None = None) -> bool:
    """A Deployment can reproduce a command import only if it round-trips losslessly.

    A chart may add scripts, inputs, env sources, mounts, probes or other behaviour
    the command driver cannot preserve. Never infer compatibility from flags alone.
    """
    if files:
        return False
    try:
        recipe = Recipe.model_validate(document)
        return recipe == from_fields(
            engine=recipe.engine, image=recipe.image, served_model_name=recipe.served_name,
            engine_args=engine_args(recipe), extra_env=recipe.env(),
            extra_volumes=host_volumes(recipe),
        )
    except (ValueError, TypeError, AttributeError, KeyError):
        return False


@dataclass
class JobPlan:
    """What a job's run launches, in the names the run path reads off a
    campaign (Supervisor._spec_for, _bench_context, _free_port): the config
    record's recipe and files, where the weights are, and where it may run."""

    job: Job
    recipe: dict[str, Any]
    files: dict[str, str]
    model_path: str
    pool_id: int | None
    node_ids: list[int]
    nodes_count: int
    gang_name: str
    node_names: list[str]
    share_machine: bool
    service_port: int = DEFAULT_PORT
    extra_env: dict[str, str] = field(default_factory=dict)
    extra_volumes: dict[str, str] = field(default_factory=dict)
    # Nothing to search, so a "campaign" of one: the run path asks for these.
    search_space: dict[str, Any] = field(default_factory=dict)
    objective: dict[str, Any] = field(default_factory=dict)
    owner_id: int | None = None
    ready_timeout_minutes: int | None = None
    policy_id: int | None = None

    @property
    def id(self) -> None:
        return None

    @property
    def name(self) -> str:
        return f"job #{self.job.id}"

    @property
    def parsed(self) -> Recipe:
        return Recipe.model_validate(self.recipe)

    @property
    def engine(self) -> str:
        return self.parsed.engine

    @property
    def image(self) -> str:
        return self.parsed.image

    @property
    def served_model_name(self) -> str:
        return self.parsed.served_name

    @property
    def chart_version(self) -> str:
        return self.parsed.chart.version

    @property
    def window_end(self) -> datetime | None:
        return self.job.deadline

    @property
    def max_run_minutes(self) -> int:
        return self.job.max_minutes


def _target_served_name(job: Job) -> str:
    session = object_session(job)
    if session is None or job.workspace_id is None:
        return ""
    from app.db.models import Workspace
    from app.workspaces.core import target_document

    ws = session.get(Workspace, job.workspace_id)
    if ws is None or ws.target_id is None:
        return ""
    return str((target_document(session, ws).get("model") or {}).get("served_name") or "")


def plan_for(job: Job) -> JobPlan:
    record = job.config
    recipe = Recipe.model_validate(record.recipe or {})
    values = dict(record.recipe or {})
    if not recipe.served_name:
        # A config that names no served model (one imported from a live
        # replica drops it: it is how the replica is reached, not how it
        # serves) is served under the target's served name, as production
        # serves it; else the name the platform derives from the weights'
        # path, as for any launch where nobody chose one.
        inner = dict(values.get("values") or {})
        inner["model"] = {**(inner.get("model") or {}),
                          "name": _target_served_name(job)
                          or served_name_for(job.model_path or "")}
        values["values"] = inner
    return JobPlan(
        job=job,
        recipe=values,
        files=dict(record.files or {}),
        model_path=job.model_path or "",
        pool_id=job.pool_id,
        node_ids=[int(i) for i in (job.node_ids or [])],
        nodes_count=int(job.nodes_count or 1),
        gang_name=job.gang_name or "",
        node_names=list(job.node_names or []),
        share_machine=bool(job.share_machine),
        extra_volumes=host_volumes(recipe),
    )


def plan_of(run: Run) -> Any:
    """What a run launches: its campaign, or its job's plan."""
    if run.job_id is not None and run.job is not None:
        return plan_for(run.job)
    return run.campaign


def config_of(run: Run) -> dict[str, Any]:
    """The addresses a run changes in what it launches: its candidate's
    config, or nothing for a job (its record is the whole config)."""
    if run.candidate is not None:
        return dict(run.candidate.config or {})
    return {}


def requested_cards(config: ConfigRecord) -> int:
    """Total GPU request in the saved recipe, independent of live availability."""
    return shape(Recipe.model_validate(config.recipe or {})).total_gpus


def cards_of(job: Job) -> int:
    """Scheduling width, including the single slot for a cardless recipe."""
    return max(1, requested_cards(job.config))


def shares(session: Session, run: Run) -> bool:
    """Whether a live run lets others onto its machine: its campaign's or its
    job's choice. A run whose campaign is gone holds only the cards it
    recorded, as it always has."""
    if run.job_id is not None:
        job = session.get(Job, run.job_id)
        return bool(job is not None and job.share_machine)
    return run.campaign is None or bool(run.campaign.share_machine)


# -- making and stopping one ------------------------------------------------------


def create_job(
    session: Session,
    *,
    config: ConfigRecord,
    benchmark_slug: str,
    benchmark_pin: dict[str, Any] | None = None,
    pool_id: int | None = None,
    node_ids: list[int] | None = None,
    nodes_count: int = 1,
    gang_name: str = "",
    model_path: str = "",
    node_names: list[str] | None = None,
    share_machine: bool = False,
    max_minutes: int = 150,
    origin_kind: str = "",
    origin_ref: str = "",
    actor: str = "",
    submitted_by_id: int | None = None,
    annotations: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    mode: str = JobMode.MEASURE.value,
    deployment: Job | None = None,
) -> Job:
    """A queued job, flushed (it has an id), committing with the caller."""
    if mode not in {m.value for m in JobMode}:
        raise JobRefused(f"no job mode {mode!r}")
    if (mode == JobMode.BENCH.value) != (deployment is not None):
        raise JobRefused("a bench job, and only a bench job, names its deployment")
    if not benchmark_slug:
        raise JobRefused("a job names the benchmark it runs")
    if pool_id is None and not node_ids:
        raise JobRefused("a job names the pool (or nodes) it runs on")
    if nodes_count < 1:
        raise JobRefused("nodes_count must be >= 1")
    if max_minutes <= 0:
        raise JobRefused("a job needs a time limit")
    engine = Recipe.model_validate(config.recipe or {}).engine
    if engine not in ALLOWED_ENGINES:
        raise JobRefused(f"engine must be {'|'.join(sorted(ALLOWED_ENGINES))}, not {engine!r}")
    from app.control import pools as pool_book

    try:
        pool, resolved = pool_book.resolve_placement(
            session, pool_ref=pool_id, node_refs=list(node_ids or [])
        )
    except pool_book.PlacementRefused as exc:
        raise JobRefused(str(exc)) from exc
    pool_id = pool.id
    clean_node_ids = [n.id for n in resolved]
    if clean_node_ids and len(clean_node_ids) < nodes_count:
        raise JobRefused("fewer candidate nodes than requested")
    if gang_name and nodes_count < 2:
        raise JobRefused("a gang requires at least two nodes")
    job = Job(
        config_id=config.id,
        config=config,
        benchmark_slug=benchmark_slug,
        benchmark_pin=benchmark_pin,
        pool_id=pool_id,
        node_ids=clean_node_ids,
        nodes_count=int(nodes_count),
        gang_name=gang_name.strip(),
        model_path=model_path,
        node_names=list(node_names or []),
        share_machine=share_machine,
        max_minutes=int(max_minutes),
        status=JobStatus.QUEUED.value,
        steps={},
        origin_kind=origin_kind,
        origin_ref=origin_ref[:255],
        created_by=actor[:128],
        submitted_by_id=submitted_by_id,
        annotations=dict(annotations or {}),
        idempotency_key=idempotency_key,
        mode=mode,
        deployment_id=deployment.id if deployment is not None else None,
        created_at=now(),
    )
    session.add(job)
    session.flush()
    session.add(Event(actor=actor or "worker", kind="job_created", job_id=job.id, payload={
        "config": config.id,
        "benchmark": benchmark_slug,
        "pool_id": pool_id,
        "node_ids": clean_node_ids,
        "nodes_count": int(nodes_count),
        "gang_name": gang_name.strip(),
        "origin": f"{origin_kind} {origin_ref}".strip(),
        "mode": mode,
        **({"deployment": deployment.id} if deployment is not None else {}),
    }))
    return job


def cancel_job(session: Session, job: Job, *, actor: str = "", reason: str = "") -> None:
    """Ask a job to stop. A queued one is cancelled at once; a running one
    is stopped by the worker (Supervisor._enforce_windows), which owns every
    teardown, and is cancelled once its engine is released."""
    if job.status in JOB_TERMINAL or job.cancel_requested_at is not None:
        return
    job.cancel_requested_at = now()
    session.add(Event(actor=actor or "worker", kind="job_cancel_requested", job_id=job.id,
                      payload={"reason": reason}))
    if job.status == JobStatus.QUEUED.value and live_run(session, job) is None:
        _end(session, job, JobStatus.CANCELLED, "cancelled", reason or "cancelled before it ran")


# -- reading one ----------------------------------------------------------------------


def runs_of(session: Session, job: Job) -> list[Run]:
    return list(session.scalars(select(Run).where(Run.job_id == job.id).order_by(Run.id)).all())


def live_run(session: Session, job: Job) -> Run | None:
    return session.scalars(
        select(Run).where(
            Run.job_id == job.id,
            Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
        ).limit(1)
    ).first()


def results_of(session: Session, job: Job) -> list[Result]:
    return list(session.scalars(
        select(Result)
        .join(Run, Result.run_id == Run.id)
        .where(Run.job_id == job.id, Result.source == "llmbench")
        .order_by(Result.id)
    ).all())


def measurement_of(session: Session, run: Run) -> Result | None:
    """The run's benchmark result, when the benchmark ran to the end: a
    measurement whether or not the config met its redlines."""
    result = session.scalars(
        select(Result).where(Result.run_id == run.id, Result.source == "llmbench")
        .order_by(Result.id.desc()).limit(1)
    ).first()
    if result is None:
        return None
    if run.status == RunStatus.SUCCEEDED.value or (result.raw or {}).get("status") == "done":
        return result
    return None


def failure_kind(failure_class: str) -> str:
    """"infra" when the platform or a machine let the job down, "config"
    when the config did."""
    return "infra" if is_infrastructure(failure_class) or failure_class in (
        "deadline", "cancelled", INTERRUPTED,
    ) else "config"


def waiting_since(session: Session, job: Job) -> datetime:
    """When the job joined the queue: made, or back after its last run."""
    last = session.scalars(
        select(func.max(Run.started_at)).where(Run.job_id == job.id)
    ).first()
    moments = [as_utc(m) for m in (job.created_at, last) if m is not None]
    return max(moments) if moments else now()


# -- following its run --------------------------------------------------------------


def placed(job: Job, moment: datetime) -> None:
    """The scheduler placed a run of the job: its clock starts. A bench job's
    run starts at the gate: its engine is already up."""
    job.attempts = (job.attempts or 0) + 1
    job.started_at = job.started_at or moment
    job.deadline = moment + timedelta(minutes=job.max_minutes)
    if job.mode == JobMode.BENCH.value:
        _step(job, "gate", moment)
        job.status = JobStatus.GATING.value
        return
    _step(job, "launch", moment)
    job.status = JobStatus.LAUNCHING.value


def served(job: Job) -> bool:
    """A deployment that came up and served (whatever it does now)."""
    return "serve" in (job.steps or {})


def sync(session: Session) -> None:
    """Every unfinished job's status, from its latest run."""
    for job in session.scalars(
        select(Job).where(Job.status.not_in(list(JOB_TERMINAL))).order_by(Job.id)
    ).all():
        try:
            _sync_one(session, job)
        except Exception:
            logger.exception("following job %d failed", job.id)


def _sync_one(session: Session, job: Job) -> None:
    run = session.scalars(
        select(Run).where(Run.job_id == job.id).order_by(Run.id.desc()).limit(1)
    ).first()
    moment = now()
    if run is None:
        return
    if run.status not in {s.value for s in TERMINAL_RUN_STATES}:
        if job.status == JobStatus.QUEUED.value:
            return  # placed this tick by a pass that did not see it
        step, status = _STEP_OF_RUN.get(run.status, ("launch", JobStatus.LAUNCHING))
        _step(job, step, moment)
        if status == JobStatus.SERVING and job.status != JobStatus.SERVING.value:
            session.add(Event(actor="worker", kind="deployment_serving", job_id=job.id,
                              workspace_id=job.workspace_id, run_id=run.id,
                              payload={**_about(job), "endpoint": run.endpoint_url}))
        job.status = status.value
        return
    if job.status == JobStatus.QUEUED.value and (job.attempts or 0) >= _attempts(session, job):
        return  # its last run already ended; waiting for the next placement
    if job.mode == JobMode.DEPLOY.value:
        _sync_deployment(session, job, run, moment)
        return
    if job.mode == JobMode.BENCH.value:
        _close_step(job, "gate", moment)
        _close_step(job, "benchmark", moment)
    elif run.teardown_pending:
        _step(job, "release", moment)
        job.status = JobStatus.RELEASING.value
        return
    else:
        _step(job, "release", moment)
        _close_step(job, "release", moment)
    measured = measurement_of(session, run)
    if measured is not None:
        job.benchmark_hash = (job.benchmark_hash or measured.benchmark_hash or "")[:16]
        _end(session, job, JobStatus.DONE)
        return
    if job.cancel_requested_at is not None:
        _end(session, job, JobStatus.CANCELLED, "cancelled", run.error or "cancelled")
        return
    failure = run.failure_class or ""
    if not failure and run.status == RunStatus.KILLED.value:
        # Stopped by the platform: at the job's deadline, or under it (a lease
        # ended, a machine drained), which is no fault of the config.
        past = job.deadline is not None and moment >= as_utc(job.deadline)
        failure = "deadline" if past else INTERRUPTED
    if (is_infrastructure(failure) or failure == INTERRUPTED) and (
        job.attempts or 0
    ) < MAX_ATTEMPTS:
        job.status = JobStatus.QUEUED.value
        job.deadline = None
        job.steps = {}
        session.add(Event(actor="worker", kind="job_requeued", job_id=job.id, run_id=run.id,
                          payload={"attempt": job.attempts, "failure_class": failure,
                                   "error": (run.error or "")[:500]}))
        return
    _end(session, job, JobStatus.FAILED, failure or "failed",
         run.error or "the run ended without a measurement")


def refuse(session: Session, job: Job, failure_class: str, error: str) -> None:
    """End a queued job that can no longer run (a bench job whose deployment
    is gone)."""
    _end(session, job, JobStatus.FAILED, failure_class, error)


def _sync_deployment(session: Session, job: Job, run: Run, moment: datetime) -> None:
    """A deployment whose run ended: released (cancelled, or out of time)
    after serving is done; one that died serving failed; one that never came
    up is queued again on an infrastructure failure, like any job."""
    if run.teardown_pending:
        _step(job, "release", moment)
        job.status = JobStatus.RELEASING.value
        return
    _step(job, "release", moment)
    _close_step(job, "release", moment)
    stopped = run.status == RunStatus.KILLED.value or (
        run.status == RunStatus.SUCCEEDED.value
    )
    if served(job) and stopped and not run.failure_class:
        _end(session, job, JobStatus.DONE)
        return
    if job.cancel_requested_at is not None and not served(job):
        _end(session, job, JobStatus.CANCELLED, "cancelled", run.error or "released")
        return
    failure = run.failure_class or (INTERRUPTED if run.status == RunStatus.KILLED.value
                                    else "failed")
    if not served(job) and (is_infrastructure(failure) or failure == INTERRUPTED) and (
        job.attempts or 0
    ) < MAX_ATTEMPTS:
        job.status = JobStatus.QUEUED.value
        job.deadline = None
        job.steps = {}
        session.add(Event(actor="worker", kind="job_requeued", job_id=job.id, run_id=run.id,
                          payload={"attempt": job.attempts, "failure_class": failure,
                                   "error": (run.error or "")[:500]}))
        return
    _end(session, job, JobStatus.FAILED, failure,
         run.error or ("the engine stopped while serving" if served(job)
                       else "the engine never served"))


def _attempts(session: Session, job: Job) -> int:
    """Runs the job has had."""
    return session.scalars(select(func.count(Run.id)).where(Run.job_id == job.id)).first() or 0


def _end(
    session: Session, job: Job, status: JobStatus, failure_class: str = "", error: str = ""
) -> None:
    moment = now()
    for step in STEPS:
        _close_step(job, step, moment)
    job.status = status.value
    job.finished_at = moment
    if status != JobStatus.DONE:
        job.failure_class = failure_class[:64]
        job.error = error[:2000]
    session.add(Event(actor="worker", kind=f"job_{status.value}", job_id=job.id,
                      workspace_id=job.workspace_id, payload={
                          **_about(job), "failure_class": job.failure_class,
                          "error": job.error[:300]}))
    if job.mode == JobMode.DEPLOY.value:
        kind = "deployment_failed" if status == JobStatus.FAILED else "deployment_released"
        session.add(Event(actor="worker", kind=kind, job_id=job.id,
                          workspace_id=job.workspace_id,
                          payload={**_about(job), "error": job.error[:300]}))


def _about(job: Job) -> dict[str, Any]:
    """What an event about a job says it is about."""
    return {"job": job.id, "mode": job.mode, "config": job.config_id,
            "deployment": job.deployment_id if job.mode == JobMode.BENCH.value
            else (job.id if job.mode == JobMode.DEPLOY.value else None),
            "final": bool(job.final)}


def _step(job: Job, step: str, moment: datetime) -> None:
    """Open `step` (closing the ones before it) unless it is open already."""
    steps = {k: dict(v) for k, v in (job.steps or {}).items()}
    if step in steps and steps[step].get("status") == "running":
        return
    for earlier in STEPS[: STEPS.index(step)]:
        if earlier in steps and steps[earlier].get("status") == "running":
            steps[earlier].update(status="done", ended_at=moment.isoformat())
    steps[step] = {"status": "running", "started_at": moment.isoformat(), "ended_at": None}
    job.steps = steps


def _close_step(job: Job, step: str, moment: datetime) -> None:
    steps = {k: dict(v) for k, v in (job.steps or {}).items()}
    if step in steps and steps[step].get("status") == "running":
        steps[step].update(status="done", ended_at=moment.isoformat())
        job.steps = steps
