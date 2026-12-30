"""Jobs: one config measured once on a locked benchmark (Ledger).

A job outside any workspace waits in the same machine queue as everything
else (app/control/orchestrator/jobs.py). Hub entries are measured this way.
Its measurements are its runs' benchmark results, one per module, by
measure name and by raw LLMBench key.
"""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError, IdempotencyKey, PageCursor
from app.api.v1.benchmarks import check_target_metrics
from app.control.orchestrator import jobs as job_book
from app.core.auth import Principal, get_principal, job_stop_denial
from app.db.base import get_async_session
from app.db.models import (
    ConfigRecord,
    Event,
    Job,
    JobMode,
    JobStatus,
    Node,
    Pool,
    Result,
    Run,
    RunStatus,
    Target,
    User,
    Workspace,
)
from app.evaluation.base import EvaluatorRejected
from app.evaluation.benchmark_pin import (
    evaluation_rules_missing,
    reference,
    rule_pin,
    verify_measurement_identity,
)
from app.evaluation.bfcl_sweep import BFCLSweepPlan
from app.evaluation.llmbench import LLMBenchClient, module_reports
from app.ledger import configs as ledger
from app.ledger import refs
from app.measures import measures_of
from app.reporting.run_log import read_run_log

router = APIRouter(prefix="/jobs", tags=["Ledger"])

# What a job may take, setup included, when it does not say.
DEFAULT_MINUTES = 150


def _iso(moment) -> str | None:
    return moment.isoformat() if moment is not None else None


def measurements(
    job: Job, result: Result | None, run: Run | None, *, partial: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """One measurement per benchmark module: its operating point by measure
    name, its own raw keys by raw LLMBench key. `partial` is a running
    benchmark's progress: the modules already done, readable before the rest."""
    if result is not None:
        metrics, raw = dict(result.metrics or {}), dict(result.raw or {})
        try:
            reports = module_reports(raw) if raw else []
        except Exception:
            reports = []
        at, rid = _iso(result.created_at), f"r{result.id}"
        done = None
    elif partial:
        metrics, reports, at, rid = dict(partial.get("metrics") or {}), [], None, f"j{job.id}"
        done = {m.get("key") for m in partial.get("modules") or [] if m.get("status") == "done"}
    else:
        return []
    try:
        cards = float(job_book.cards_of(job))
    except Exception:
        cards = None
    out = []
    for scenario in measures_of(metrics, reports, cards):
        if done is not None and scenario.key not in done:
            continue
        prefixes = (f"{scenario.key}.", f"{scenario.key}/")
        out.append({
            "id": f"{rid}.{scenario.key}",
            "job": str(job.id),
            "module": scenario.key,
            "benchmark_hash": (result.benchmark_hash if result is not None else "")
            or job.benchmark_hash,
            "target_revision": (job.benchmark_pin or {}).get("target_revision"),
            "method": job.method,
            "metrics": {k: v for k, v in scenario.operating.items() if v is not None},
            "raw": {k: v for k, v in metrics.items() if k.startswith(prefixes)},
            "at": at,
            "partial": result is None,
        })
    return out


def _qualification(job: Job, run: Run | None, result: Result | None) -> dict | None:
    """Report the worker's stored decision for the last attempt, never re-score a result."""
    pin = job.benchmark_pin or {}
    keys = ("benchmark_id", "benchmark_hash", "benchmark_digest", "target_id", "target_revision")
    if (
        job.origin_kind != "api" or job.workspace_id is not None or job.submitted_by_id is None
        or job.mode != JobMode.MEASURE.value or job.status != JobStatus.DONE.value
        or pin.get("measurement_only") is not True or evaluation_rules_missing(pin)
        or pin.get("id") != job.benchmark_slug or not all(pin.get(k) for k in keys)
        or run is None or result is None or result.run_id != run.id
        or run.status not in (RunStatus.SUCCEEDED.value, RunStatus.FAILED.value)
    ):
        return None
    raw = result.raw or {}
    if (
        raw.get("status") != "done" or raw.get("passed") is not None
        or not isinstance(raw.get("measurement_manifest"), dict) or not raw["measurement_manifest"]
        or not isinstance(raw.get("runs"), list) or not raw["runs"]
        or not isinstance(run.benchmark_receipt, dict)
    ):
        return None
    try:
        verify_measurement_identity(run, raw)
    except (EvaluatorRejected, KeyError, TypeError, ValueError):
        return None

    # A false Result.passed can also mean missing evidence or incomparable conditions.
    status = "undetermined"
    if result.passed is True and run.status == RunStatus.SUCCEEDED.value and not run.failure_class:
        status = "qualified"
    elif (result.passed is False and run.status == RunStatus.FAILED.value
          and run.failure_class == "benchmark_not_passed"):
        status = "unqualified"
    levels = {}
    for row in raw["runs"]:
        module = row.get("instance") if isinstance(row, dict) else None
        if not isinstance(module, str) or not module:
            return None
        level = (result.metrics or {}).get(f"{module}.reported_concurrency")
        if type(level) is int and level > 0:
            levels[module] = level
    return {"status": status, "reported_concurrency": levels}


def out(session: Session, job: Job, known: list | None = None, *,
        managed: bool = False) -> dict[str, Any]:
    """A job as the product API returns it. A workspace's finished
    measurement carries the figures to weigh its score with
    (`for_reference`); a listing passes the workspace's measurements in
    (`known`) so they are read once, not once per job."""
    runs = job_book.runs_of(session, job)
    latest = runs[-1] if runs else None
    result = None
    for run in reversed(runs):
        result = job_book.measurement_of(session, run)
        if result is not None:
            break
    partial = None
    if result is None and latest is not None and latest.status == RunStatus.BENCHING.value:
        partial = latest.progress or None
    failure = None
    if job.failure_class:
        failure = {
            "class": job_book.failure_kind(job.failure_class),
            "reason": job.failure_class,
            "message": job.error,
        }
    try:
        requested = job_book.requested_cards(job.config)
    except (ValueError, TypeError, AttributeError, KeyError):
        # History may predate the current recipe schema.
        requested = None
    steps = job.steps or {}
    pool = session.get(Pool, job.pool_id) if job.pool_id else None
    pinned_ids = list(job.node_ids or []) or [-1]
    pinned_names = [
        n.name for n in session.scalars(select(Node).where(Node.id.in_(pinned_ids))).all()
    ]
    item = {
        "id": str(job.id),
        "workspace": str(job.workspace_id) if job.workspace_id else None,
        "mode": job.mode,
        "config": {"id": str(job.config_id), "config_hash": job.config.config_hash},
        "benchmark": job.benchmark_slug,
        "benchmark_pin": job.benchmark_pin,
        "benchmark_hash": job.benchmark_hash,
        "target_revision": (job.benchmark_pin or {}).get("target_revision"),
        "dataset": job.dataset or ("validation" if job.workspace_id else ""),
        "pool": pool.name if pool is not None else None,
        "pool_id": job.pool_id,
        "nodes": pinned_names,
        "pinned_node_ids": list(job.node_ids or []),
        "nodes_count": int(job.nodes_count or 1),
        "cards": requested,
        "gang_name": job.gang_name or "",
        "deployment": str(job.deployment_id) if job.deployment_id else None,
        "method": job.method,
        "final": bool(job.final),
        "status": job.status,
        "attempts": job.attempts,
        "deadline": _iso(job.deadline),
        "steps": [
            {"step": step, **{k: steps[step].get(k) for k in ("status", "started_at",
                                                               "ended_at")}}
            for step in job_book.STEPS if step in steps
        ],
        "failure": failure,
        "measurements": measurements(job, result, latest, partial=partial),
        "runs": [str(r.id) for r in runs],
        "origin": {"kind": job.origin_kind, "ref": job.origin_ref},
        "actor": job.created_by,
        "created_at": _iso(job.created_at),
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "annotations": dict(job.annotations or {}),
        "for_reference": _reference(session, job, known),
        "objective": _objective(session, job, known),
    }
    if not managed and (qualification := _qualification(job, latest, result)):
        item["qualification"] = qualification
    if managed:
        for key in ("nodes", "pinned_node_ids", "pool", "pool_id", "gang_name", "origin",
                    "actor", "runs"):
            item.pop(key)
        if failure:
            failure.pop("message", None)
        for measurement in item["measurements"]:
            measurement.pop("raw", None)
    return item


def _objective(session: Session, job: Job, known: list | None) -> dict[str, Any] | None:
    """A workspace measurement's own score on the target's objective."""
    if job.workspace_id is None or job.status != JobStatus.DONE.value or (
        job.mode == JobMode.DEPLOY.value
    ):
        return None
    from app.workspaces import core, insights

    ws = session.get(Workspace, job.workspace_id)
    doc = core.target_document(session, ws)
    metric = doc["objective"]["metric"]
    rows = insights.measurements(session, ws) if known is None and not job.final else known
    if job.final:
        result = core._measured(session, job)
        value = core._judgement(doc, job, result)["value"] if result is not None else None
    else:
        value = next((m.value for m in rows or [] if m.job.id == job.id), None)
    return {"metric": metric, "value": value}


def _reference(session: Session, job: Job, known: list | None) -> dict[str, Any] | None:
    if job.workspace_id is None or job.final or job.status != JobStatus.DONE.value or (
        job.mode == JobMode.DEPLOY.value
    ):
        return None
    from app.workspaces import insights

    ws = session.get(Workspace, job.workspace_id)
    return insights.reference(session, ws, job, known)


def config_ref(session: Session, ref: Any, *, actor: str = "", origin_kind: str = "agent",
               origin_ref: str = "") -> ConfigRecord:
    """The config a request names (app/ledger/refs.py: an id, a hash, a
    document, or another config with changes), stored if it is new."""
    if ref is None:
        raise ApiError(422, "invalid", "name the config",
                       [{"path": "/config", "message": "required"}])
    try:
        return refs.resolve(session, ref, actor=actor, origin_kind=origin_kind,
                            origin_ref=origin_ref)
    except refs.RefRefused as exc:
        raise ApiError(exc.status, exc.code, str(exc),
                       [{"path": exc.path, "message": str(exc)}]) from exc


_config_ref = config_ref


def retry_conflict(field: str) -> ApiError:
    return ApiError(
        409, "state_conflict",
        "This Idempotency-Key is already in use. Use a new key for a different job.",
        [{"path": f"/{field}", "message": "This value differs from the original job."}],
    )


def check_retry_config(session: Session, job: Job, ref: Any) -> None:
    """Match the launch, including files, without writing a rejected inline config."""
    try:
        recipe, files, row = refs.build(session, ref)
        if row is None:
            _, row = ledger.identify(session, recipe, files)
    except (TypeError, ValueError, AttributeError, KeyError):
        raise retry_conflict("config") from None
    if row is None or row.id != job.config_id:
        raise retry_conflict("config")


def _resolve_job_placement(
    session: Session, body: dict[str, Any], config: ConfigRecord, placement: dict,
) -> tuple[int, list[int], int, str]:
    from app.control import pools as pool_book

    pool_ref = body.get("pool") if body.get("pool") is not None else body.get("pool_id")
    node_refs = body.get("nodes") or body.get("node_ids") or body.get("pinned_node_ids") or []
    if not isinstance(node_refs, list):
        raise ApiError(422, "invalid", "nodes must be a list")
    try:
        cards = job_book.requested_cards(config)
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise ApiError(422, "invalid", "cannot determine this config's GPU request",
                       [{"path": "/config", "message": "check the saved recipe"}]) from exc
    try:
        shape = pool_book.job_shape(body, cards)
        pool, nodes = pool_book.resolve_placement(
            session, pool_ref=pool_ref, node_refs=node_refs,
            parent_pool_id=placement.get("pool_id"), parent_node_ids=placement.get("node_ids"),
        )
        assert pool is not None
        if placement.get("gpu_type"):
            from app.hardware import normalize_gpu_type

            if normalize_gpu_type(pool.gpu_type) != normalize_gpu_type(placement["gpu_type"]):
                raise _target_error("/pool", "pool does not match the target card type")
        pool_book.check_job_capacity(
            nodes or pool_book.pool_nodes(session, pool.id), shape, pinned=bool(nodes),
        )
    except pool_book.PlacementRefused as exc:
        raise ApiError(exc.status, exc.code, str(exc), exc.problems) from exc
    return pool.id, [n.id for n in nodes], shape.nodes_count, shape.gang_name


def _target_error(path: str, message: str, status: int = 422) -> ApiError:
    code = {404: "not_found", 409: "state_conflict"}.get(status, "invalid")
    return ApiError(status, code, message, [{"path": path, "message": message}])


def _target_ref(body: dict) -> tuple[int, int, str | None] | None:
    raw = body.get("target")
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"id", "revision", "track_revision"}:
        raise _target_error("/target", "expected a target id and revision")

    def number(key: str) -> int:
        value = str(raw.get(key))
        if (len(value) > 10 or not value.isascii() or not value.isdecimal()
                or not 0 < int(value) <= 2**31 - 1):
            raise _target_error(f"/target/{key}", "expected a positive integer")
        return int(value)

    track = raw.get("track_revision")
    if track is not None and (not isinstance(track, str) or not track.strip()):
        raise _target_error("/target/track_revision", "expected a non-empty track revision")
    return number("id"), number("revision"), track


def _job_rules(
    session: Session, body: dict, benchmark: dict, ref: tuple[int, int, str | None] | None,
    held: dict,
) -> tuple[dict, dict]:
    """Bind one measurement to a saved revision. Never infer a track from a slug."""
    from sqlalchemy.exc import NoResultFound

    from app.workspaces import targets

    if not benchmark.get("measurement_only"):
        if ref is not None:
            raise _target_error("/target", "this benchmark uses its own scoring, omit target")
        return benchmark, {}
    if ref is None:
        raise _target_error(
            "/target", "a measurement-only benchmark needs target.id and target.revision; "
            "use the target published by the track or create a matching target",
        )
    tid, revision, expected_track = ref
    target = session.get(Target, tid)
    if target is None:
        raise _target_error("/target/id", "unknown target", 404)
    try:
        doc = targets.revision(session, target, revision).document
    except NoResultFound:
        raise _target_error("/target/revision", "unknown target revision", 404) from None
    if doc.get("final_benchmark"):
        raise _target_error("/target", "use a workspace for separate search and final benchmarks")
    expected = doc.get("benchmark") or {}
    fields = ("id", "benchmark_id", "benchmark_hash", "benchmark_digest", "measurement_only")
    if not all(benchmark.get(k) and benchmark[k] == expected.get(k) for k in fields):
        raise _target_error("/benchmark", "the target needs this exact sealed benchmark revision",
                            409)
    pin = {
        **benchmark, "target_id": tid, "target_revision": revision, "evaluation": rule_pin(doc),
    }
    if evaluation_rules_missing(pin):
        raise _target_error("/target", "the target revision needs an objective metric")
    placement = {"gpu_type": doc.get("card_type")}
    if target.track_id:
        from app.workspaces.core import WorkspaceRefused

        try:
            binding = targets.track_binding(session, target.track)
        except (targets.TargetRefused, WorkspaceRefused) as exc:
            raise _target_error("/target/revision", str(exc), 409) from None
        if (not binding or not binding.get("revision_id") or not binding.get("placement")
                or binding.get("target_id") != tid
                or binding.get("target_revision") != revision
                or binding.get("track_id") != target.track_id):
            raise _target_error("/target/revision", "refresh the track's published target", 409)
        pin.update(track_id=target.track_id, track_revision=binding["revision_id"])
        placement = binding["placement"]
    if expected_track is not None and expected_track != pin.get("track_revision"):
        raise _target_error("/target/track_revision", "the track changed, refresh the target", 409)
    if doc.get("model_path") and body.get("model_path") != doc["model_path"]:
        raise _target_error("/model_path", "provide the model path for this target revision")
    # Published targets can use aliases owned by their track contract.
    if not target.track_id and not target.track:
        check_target_metrics(held, doc, saved=True)
    return pin, placement


def _scan_grid(body: dict) -> list[int] | None:
    """Use the same submission-time plan as Hub. Never accept arbitrary LLMBench extras."""
    for field in ("bfcl_concurrency_grid", "concurrency_grid", "extra_params"):
        if field in body:
            raise _target_error(f"/{field}", "use bfcl_sweep with min, max and points")
    if body.get("bfcl_sweep") is None:
        return None
    try:
        return BFCLSweepPlan.model_validate(body["bfcl_sweep"]).resolved()
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        loc = error["loc"]
        path = "/bfcl_sweep"
        if loc and loc[0] in BFCLSweepPlan.model_fields:
            path += f"/{loc[0]}"
        raise _target_error(path, error["msg"]) from None


def _check_replay(
    job: Job, slug: str, ref: tuple[int, int, str | None] | None, grid: list[int] | None,
) -> None:
    """A retry reads its frozen rules even after the publication has moved on."""
    pin = job.benchmark_pin or {}
    if grid != pin.get("bfcl_concurrency_grid"):
        raise _target_error("/bfcl_sweep", "use a new Idempotency-Key for a different grid", 409)
    if ref is None and not pin.get("target_id"):
        if slug != job.benchmark_slug:
            raise retry_conflict("benchmark")
        return
    if (not ref or slug != job.benchmark_slug
            or ref[:2] != (pin.get("target_id"), pin.get("target_revision"))
            or (ref[2] is not None and ref[2] != pin.get("track_revision"))):
        raise _target_error("/target", "use a new Idempotency-Key for a different target", 409)


def _locked(slug: str, grid: list[int] | None = None) -> tuple[dict, dict]:
    """The benchmark must be one LLMBench holds, locked: a job measures on
    something that cannot change under it."""
    held = LLMBenchClient().get_benchmark(slug)
    if held is None:
        raise ApiError(404, "not_found", f"LLMBench has no benchmark {slug}",
                       [{"path": "/benchmark", "message": "unknown"}])
    if not held.get("is_locked"):
        raise ApiError(
            409, "conflict", f"benchmark {slug} is not locked; POST /benchmarks locks it",
            [{"path": "/benchmark", "message": "not locked"}],
        )
    pin = reference({**held, "slug": slug})
    if grid is not None:
        from app.evaluation.benchmark_spec import BFCL_MODULE, BFCLSpec

        modules = held.get("modules") or []
        if [m.get("module_name") for m in modules] != [BFCL_MODULE]:
            raise _target_error("/bfcl_sweep", "a scan requires a standalone BFCL benchmark")
        # Only validate the budget affected by the override. Module parameters stay in LLMBench.
        params = modules[0].get("params_json") or {}
        limits = {k: params[k] for k in ("max_seconds", "max_total_seconds") if k in params}
        try:
            BFCLSpec(concurrency_grid=grid, **limits)
        except ValidationError:
            raise _target_error("/bfcl_sweep", "check the scan budget (47 hours max)") from None
        pin["bfcl_concurrency_grid"] = grid
    # Only pin is stored. The full response is for local validation of a new job.
    return pin, held


@router.post("", status_code=202, summary="A one-off measurement outside any workspace")
async def create_job(
    body: dict[str, Any] = Body(...),
    idempotency_key: IdempotencyKey = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    missing = [k for k in ("config", "benchmark") if not body.get(k)]
    if not any(body.get(k) for k in ("pool", "pool_id", "nodes", "node_ids", "pinned_node_ids")):
        missing.append("pool")
    if missing:
        raise ApiError(422, "invalid", f"a job needs {', '.join(missing)}",
                       [{"path": f"/{k}", "message": "required"} for k in missing])
    slug = str(body["benchmark"])
    target = _target_ref(body)
    grid = _scan_grid(body)
    minutes = body.get("max_minutes", DEFAULT_MINUTES)
    if type(minutes) is not int or minutes <= 0:
        raise ApiError(422, "invalid", "max_minutes is a positive number of minutes",
                       [{"path": "/max_minutes", "message": "expected a positive integer"}])
    annotations = body.get("annotations") or {}
    if not isinstance(annotations, dict):
        raise ApiError(422, "invalid", "annotations is an object",
                       [{"path": "/annotations", "message": "expected an object"}])

    def _again(session: Session) -> Job | None:
        if not idempotency_key:
            return None
        match = select(Job).where(
            Job.origin_kind == "api", Job.workspace_id.is_(None),
            Job.idempotency_key == idempotency_key, Job.created_by == principal.actor,
        )
        existing = session.scalar(match.where(Job.submitted_by_id == principal.user.id))
        if existing is None and session.scalar(match.where(Job.submitted_by_id.is_(None))):
            raise ApiError(409, "state_conflict",
                           "a previous submission has no verified owner; check it before retrying")
        if existing is not None:
            _check_replay(existing, slug, target, grid)
            check_retry_config(session, existing, body["config"])
            if existing.model_path != str(body.get("model_path") or ""):
                raise retry_conflict("model_path")
            if existing.max_minutes != minutes:
                raise retry_conflict("max_minutes")
            if existing.share_machine != bool(body.get("share_machine", False)):
                raise retry_conflict("share_machine")
        return existing

    again = await db.run_sync(_again)
    if again is not None:
        return await db.run_sync(lambda s: out(s, s.get(Job, again.id)))
    locked, held = await anyio.to_thread.run_sync(_locked, slug, grid)

    def _create(session: Session) -> int:
        # Another request can commit while we check the remote benchmark.
        # Lock only for the local lookup and write, never during LLMBench I/O.
        if idempotency_key:
            session.scalar(select(User.id).where(User.id == principal.user.id).with_for_update())
            existing = _again(session)
            if existing is not None:
                return existing.id
        config = _config_ref(session, body["config"])
        pin, placement = _job_rules(session, body, locked, target, held)
        pool_id, node_ids, nodes_count, gang_name = _resolve_job_placement(
            session, body, config, placement,
        )
        try:
            job = job_book.create_job(
                session, config=config, benchmark_slug=slug, benchmark_pin=pin, pool_id=pool_id,
                node_ids=node_ids, nodes_count=nodes_count, gang_name=gang_name,
                model_path=str(body.get("model_path") or ""),
                share_machine=bool(body.get("share_machine", False)), max_minutes=minutes,
                origin_kind="api", actor=principal.actor, annotations=annotations,
                idempotency_key=idempotency_key, submitted_by_id=principal.user.id,
            )
        except job_book.JobRefused as exc:
            raise ApiError(422, "invalid", str(exc)) from exc
        return job.id

    job_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: out(s, s.get(Job, job_id)))


@router.get("", summary="Jobs, newest first")
async def list_jobs(
    status: str | None = None,
    config: str | None = None,
    origin: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    cursor: PageCursor = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        query = select(Job).order_by(Job.id.desc())
        if principal.is_agent:
            query = query.where(Job.workspace_id == principal.workspace_id)
        if status:
            query = query.where(Job.status == status)
        if config:
            query = query.where(Job.config_id == int(config))
        if origin:
            query = query.where(Job.origin_kind == origin)
        if cursor:
            query = query.where(Job.id < int(cursor))
        page = list(session.scalars(query.limit(limit + 1)).all())
        more = len(page) > limit
        page = page[:limit]
        return {
            "items": [out(session, job, managed=principal.managed) for job in page],
            "next_cursor": str(page[-1].id) if more and page else None,
        }

    try:
        return await db.run_sync(_list)
    except ValueError as exc:
        raise ApiError(422, "invalid", "config and cursor are ids") from exc


async def _job(db: AsyncSession, job_id: int, principal: Principal | None = None) -> Job:
    job = await db.get(Job, job_id)
    # An agent reads its own workspace's jobs and no others.
    if job is None or (principal is not None and principal.is_agent
                       and job.workspace_id != principal.workspace_id):
        raise ApiError(404, "not_found", f"no job {job_id}")
    return job


@router.get("/{job_id}", summary="One job, its steps and its measurements")
async def get_job(
    job_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    await _job(db, job_id, principal)
    return await db.run_sync(lambda s: out(s, s.get(Job, job_id), managed=principal.managed))


@router.get("/{job_id}/vitals", summary="A finished measurement's vitals and flags")
async def job_vitals(
    job_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    await _job(db, job_id, principal)

    def _row(session: Session) -> dict[str, Any]:
        from app.workspaces import insights, vitals

        job = session.get(Job, job_id)
        if job.workspace_id is not None:
            ws = session.get(Workspace, job.workspace_id)
            found = next((m for m in insights.measurements(session, ws) if m.job.id == job.id),
                         None)
            if found is not None:
                return {"job": str(job.id), **vitals.run_row(found)}
        result = None
        for run in reversed(job_book.runs_of(session, job)):
            result = job_book.measurement_of(session, run)
            if result is not None:
                break
        if result is None:
            raise ApiError(409, "state_conflict", f"job {job_id} has no measurement yet")
        return {"job": str(job.id), **vitals.vitals_row(
            None, vitals.client_figures(result.metrics or {}), None)}

    return await db.run_sync(_row)


@router.post("/{job_id}/cancel", status_code=202, summary="Stop a job where it is")
async def cancel_job(
    job_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    # An agent cancels only its own workspace's jobs, as it reads only those.
    await _job(db, job_id, principal)

    def _cancel(session: Session) -> None:
        job = session.get(Job, job_id)
        ws = session.get(Workspace, job.workspace_id) if job.workspace_id is not None else None
        if reason := job_stop_denial(principal.user, job, ws):
            raise ApiError(403, "forbidden", reason)
        job_book.cancel_job(session, job, actor=principal.actor)

    await db.run_sync(_cancel)
    await db.commit()
    return await db.run_sync(lambda s: out(s, s.get(Job, job_id)))


@router.get("/{job_id}/log", response_class=PlainTextResponse,
            summary="The engine's log of one of the job's runs, the latest by default")
async def job_log(
    job_id: int,
    run: str | None = Query(None, description="one of the job's runs; the latest if left out"),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    job = await _job(db, job_id, principal)
    runs = await db.run_sync(lambda s: job_book.runs_of(s, s.get(Job, job.id)))
    if run is not None:
        runs = [r for r in runs if str(r.id) == run]
        if not runs:
            raise ApiError(404, "not_found", f"job {job_id} has no run {run}")
    if not runs:
        raise ApiError(409, "state_conflict", f"job {job_id} has not started a run yet")
    return await read_run_log(db, runs[-1])


@router.get("/{job_id}/events", summary="The job's own event stream")
async def job_events(
    job_id: int,
    limit: int = Query(100, ge=1, le=500),
    cursor: PageCursor = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    await _job(db, job_id, principal)

    def _events(session: Session) -> dict[str, Any]:
        run_ids = [r.id for r in session.scalars(select(Run).where(Run.job_id == job_id))]
        query = select(Event).where(
            or_(Event.job_id == job_id, Event.run_id.in_(run_ids or [0]))
        ).order_by(Event.id)
        if cursor:
            query = query.where(Event.id > int(cursor))
        page = list(session.scalars(query.limit(limit + 1)).all())
        more = len(page) > limit
        page = page[:limit]
        return {
            "items": [
                {"id": str(e.id), "at": _iso(e.ts), "kind": e.kind, "actor": e.actor,
                 "run": str(e.run_id) if e.run_id else None, "data": dict(e.payload or {})}
                for e in page
            ],
            "next_cursor": str(page[-1].id) if more and page else None,
        }

    return await db.run_sync(_events)
