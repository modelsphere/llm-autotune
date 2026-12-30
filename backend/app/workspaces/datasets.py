"""Datasets Setup builds and freezes (plan P4, S2; `/api/v1/datasets`).

Three origins:

    {"online": {endpoint, window_hours, requests, layout}}
        A sample of one production replica's traffic. The platform sets up a
        collection profile on LLMBench filtered to that replica, asks for one
        build, and freezes it when it is ready (`advance`, every tick). The
        build's load reading (idle, moderate, busy or unclear, with C_typ) and
        request summary come with it.
    {"frozen": {"name"}}
        An LLMBench frozen dataset taken as it is (an imported one, say).
    {"synthetic": {requests, input_tokens, output_tokens, prefix_share}}
        A workload described in numbers. Nothing is sampled: the benchmark
        generates it, so it has no content and no timing.

The requests stay on LLMBench; this row is what the platform knows of them.
Deleting the content keeps the row and every measurement made on it.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import as_utc
from app.core import platform_settings
from app.datasets import editor
from app.datasets.profiles import maintenance_client
from app.db.models import (
    JOB_TERMINAL,
    DatasetRecord,
    Job,
    TargetRevision,
    Workspace,
    WorkspaceStatus,
)
from app.workspaces import discovery
from app.workspaces.core import now

logger = logging.getLogger(__name__)

ORIGINS = ("online", "frozen", "synthetic")
BUILDING, FROZEN, FAILED, CONTENT_DELETED = "building", "frozen", "failed", "content_deleted"


class DatasetRefused(ValueError):
    def __init__(self, message: str, problems: list[dict[str, str]] | None = None, *,
                 code: str = "invalid", status: int = 422):
        super().__init__(message)
        self.problems = problems or []
        self.code = code
        self.status = status


def _client():
    from app.datasets.profiles import DatasetProfileClient

    return DatasetProfileClient()


def _one_origin(body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    given = [k for k in ORIGINS if k in body]
    if len(given) != 1:
        raise DatasetRefused(f"name one of {', '.join(ORIGINS)}",
                             [{"path": "", "message": "expected exactly one origin"}])
    settings = body[given[0]]
    if not isinstance(settings, dict):
        raise DatasetRefused(f"{given[0]} takes an object",
                             [{"path": f"/{given[0]}", "message": "expected an object"}])
    return given[0], settings


def _number(settings: dict, key: str, default: float, path: str, *, low: float,
            high: float) -> float:
    value = settings.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not low <= value <= high:
        raise DatasetRefused(f"{key} is a number from {low:g} to {high:g}",
                             [{"path": f"{path}/{key}", "message": "out of range"}])
    return float(value)


def create(session: Session, body: dict[str, Any], *, actor: str,
           submitted_by_id: int | None = None,
           idempotency_key: str | None = None) -> DatasetRecord:
    """A dataset row, and its build started where it needs one."""
    if idempotency_key:
        if submitted_by_id is None:
            raise DatasetRefused("a dataset retry key needs a submitting account")
        matches = select(DatasetRecord).where(DatasetRecord.idempotency_key == idempotency_key)
        owned = matches.where(DatasetRecord.submitted_by_id == submitted_by_id)
        found = session.scalar(owned)
        if found is not None:
            return found
        if session.scalar(matches.where(DatasetRecord.submitted_by_id.is_(None),
                                        DatasetRecord.actor == actor[:128])):
            raise DatasetRefused(
                "a previous dataset request has no verified owner; check it before retrying",
                code="state_conflict", status=409,
            )
    origin, settings = _one_origin(body)
    retention = body.get("retention_days")
    if retention is not None and (
        type(retention) is not int or not 1 <= retention <= 2_147_483_647
    ):
        raise DatasetRefused("retention_days must be a whole number from 1 to 2147483647",
                             [{"path": "/retention_days", "message": "invalid"}])
    row = DatasetRecord(name=str(body.get("name") or "")[:128], actor=actor[:128],
                        submitted_by_id=submitted_by_id,
                        retention_days=retention, idempotency_key=idempotency_key,
                        created_at=now())
    if origin == "online":
        _online(session, row, settings)
    elif origin == "frozen":
        _frozen(row, settings)
    else:
        _synthetic(row, settings)
    if idempotency_key:
        # Reserve the request before triggering a remote build. The unique
        # constraint arbitrates concurrent arrivals without locking the user
        # or blocking unrelated submissions while LLMBench is responding.
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError:
            winner = session.scalar(owned)
            if winner is None:
                raise
            return winner
    else:
        session.add(row)
        session.flush()
    if origin == "online":
        _start_build(session, row)
    return row


def _online(session: Session, row: DatasetRecord, settings: dict[str, Any]) -> None:
    try:
        ref = discovery.endpoint_ref(str(settings.get("endpoint") or ""))
    except ValueError as exc:
        raise DatasetRefused(str(exc), [{"path": "/online/endpoint", "message": "unknown"}],
                             code="not_found", status=404) from exc
    layout = str(settings.get("layout") or "timed")
    if layout not in ("timed", "closed"):
        raise DatasetRefused("layout is timed or closed",
                             [{"path": "/online/layout", "message": "unknown"}])
    hours = _number(settings, "window_hours", 24, "/online", low=1, high=24 * 30)
    requests = int(_number(settings, "requests", 1500, "/online", low=1, high=1_000_000))
    if not platform_settings.resolve_sync(session).victorialogs_url:
        raise DatasetRefused("no log store is set (Settings → External platforms)",
                             code="not_configured")
    row.layout = layout
    row.model = ref.model
    row.requests = requests
    row.origin = {"online": {"endpoint": ref.id, "model": ref.model, "address": ref.address,
                             "window_hours": hours, "requests": requests}}
    row.name = row.name or f"{ref.model} @ {ref.address}"


def _start_build(session: Session, row: DatasetRecord) -> None:
    """The collection profile for the replica, and its one build."""
    from app.datasets.profiles import BuildInFlight, DatasetProfileError

    online = row.origin["online"]
    url = platform_settings.resolve_sync(session).victorialogs_url
    form = editor.DatasetForm(
        model=online["model"], forwarded_to=[online["address"]],
        sample_size=online["requests"], window_hours=max(1, int(online["window_hours"])),
        refresh_hours=0, layout="timed" if row.layout == "timed" else "sampled",
        display_name=row.name[:200], keep_builds=1,
    )
    client = _client()
    row.profile_name = f"autotune-ds-{row.id}"
    try:
        profile = client.create({"name": row.profile_name, **editor.profile_fields(form, url)})
        row.profile_id = int(profile["id"])
        try:
            row.build_row_id = client.trigger_build(row.profile_id)
        except BuildInFlight:
            row.build_row_id = client.latest_build_row(row.profile_id) or None
    except DatasetProfileError as exc:
        row.status, row.error = FAILED, f"LLMBench refused the sample: {exc}"[:2000]


def _frozen(row: DatasetRecord, settings: dict[str, Any]) -> None:
    from app.datasets.profiles import DatasetProfileError

    name = str(settings.get("name") or "")
    try:
        found = next((d for d in _client().frozen() if d.get("name") == name), None)
    except DatasetProfileError as exc:
        raise DatasetRefused(f"could not read LLMBench's frozen datasets: {exc}",
                             code="llmbench_unavailable", status=502) from exc
    if found is None:
        raise DatasetRefused(f"LLMBench has no frozen dataset {name!r}",
                             [{"path": "/frozen/name", "message": "unknown"}],
                             code="not_found", status=404)
    row.status, row.frozen_name, row.frozen_at = FROZEN, name, now()
    row.requests = int(found.get("records") or 0)
    row.sha256 = str(found.get("sha256") or "")
    row.layout = "timed" if found.get("timed") else "closed"
    row.timing = bool(found.get("timed"))
    row.origin = {"frozen": {"name": name, "source_profile": found.get("source_profile") or ""}}
    row.name = row.name or name


def _synthetic(row: DatasetRecord, settings: dict[str, Any]) -> None:
    requests = int(_number(settings, "requests", 500, "/synthetic", low=1, high=1_000_000))
    share = _number(settings, "prefix_share", 0, "/synthetic", low=0, high=1)
    shapes = {}
    for key in ("input_tokens", "output_tokens"):
        value = settings.get(key, 2048 if key == "input_tokens" else 512)
        if isinstance(value, dict):
            value = value.get("mean") or value.get("p50")
        if not isinstance(value, (int, float)) or value < 1:
            raise DatasetRefused(f"{key} is a token count",
                                 [{"path": f"/synthetic/{key}", "message": "invalid"}])
        shapes[key] = int(value)
    row.status, row.layout, row.requests, row.frozen_at = FROZEN, "closed", requests, now()
    row.origin = {"synthetic": {"requests": requests, **shapes, "prefix_share": share}}
    row.summary = {"input_tokens": {"p50": shapes["input_tokens"]},
                   "output_tokens": {"p50": shapes["output_tokens"]}, "prefix_share": share}
    row.load = {"category": "unclear"}
    row.name = row.name or f"synthetic {shapes['input_tokens']}→{shapes['output_tokens']}"


# -- every tick ---------------------------------------------------------------------


def _load(stats: dict[str, Any]) -> dict[str, Any]:
    raw = stats.get("load") or {}
    if not raw:
        return {"category": "unclear"}
    out = {"category": raw.get("category") or "unclear"}
    if raw.get("c_typ") is not None:
        out["c_typ"] = raw["c_typ"]
    if raw.get("knee_group") is not None:
        out["knee"] = raw["knee_group"]
    for key in ("fitted_category", "w_log", "c_peak", "status"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    return out


def _summary(stats: dict[str, Any]) -> dict[str, Any]:
    raw = stats.get("summary") or {}
    out: dict[str, Any] = {}
    for ours, theirs in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
        part = raw.get(ours) or raw.get(theirs)
        if isinstance(part, dict):
            out[ours] = {k: part[k] for k in ("p50", "p90", "p99", "mean", "max") if k in part}
    if raw.get("prefix_share") is not None:
        out["prefix_share"] = raw["prefix_share"]
    timed = stats.get("timed") if isinstance(stats.get("timed"), dict) else {}
    if isinstance(timed.get("replay_s"), (int, float)):
        # How long one timed replay of it takes: its traffic plays in real time.
        out["replay_minutes"] = round(timed["replay_s"] / 60, 1)
    return out


def remember_definition(row: DatasetRecord | None, benchmark: dict[str, Any]) -> None:
    """Only release definitions compiled by Setup for our own sampled dataset."""
    if row is None or "online" not in row.origin or not row.frozen_build_id:
        return
    if benchmark.get("benchmark_digest") and benchmark.get("benchmark_id"):
        item = {"id": benchmark["benchmark_id"], "digest": benchmark["benchmark_digest"]}
        if item not in (row.managed_benchmarks or []):
            row.managed_benchmarks = [*(row.managed_benchmarks or []), item]


def _freeze(row: DatasetRecord) -> None:
    from app.datasets.profiles import DatasetProfileError

    if not row.profile_id:
        return
    client = maintenance_client()
    if not row.build_row_id:
        row.build_row_id = client.latest_build_row(row.profile_id) or None
        if not row.build_row_id:
            return
    build = client.build(row.build_row_id)
    if build.get("status") in ("failed", "error"):
        row.status, row.error = FAILED, str(build.get("error") or "the sample failed")[:2000]
        return
    if build.get("status") != "ready":
        return
    name = row.profile_name
    try:
        # The server handles duplicate names idempotently only for the original
        # account, profile, build and digest. Never infer success from error text.
        frozen = client.freeze(row.profile_id, row.build_row_id, name)
    except DatasetProfileError as exc:
        if exc.status is None or exc.status >= 500 or exc.status == 429:
            raise
        row.status, row.error = FAILED, f"could not freeze the sample: {exc}"[:2000]
        return
    if (not name or not build.get("build_id") or not build.get("sha256")
            or frozen.get("name") != name or frozen.get("source_profile") != name
            or frozen.get("source_build_id") != build["build_id"]
            or frozen.get("sha256") != build["sha256"]):
        row.status, row.error = FAILED, "frozen dataset identity did not match the sample"
        return
    stats = build.get("stats_json") or {}
    row.status, row.frozen_name, row.frozen_at = FROZEN, name, now()
    row.frozen_build_id, row.sha256 = build["build_id"], build["sha256"]
    row.requests = int(frozen.get("records") or build.get("records") or row.requests)
    row.load, row.summary, row.error = _load(stats), _summary(stats), ""
    row.timing = row.layout == "timed" and bool(stats.get("timed"))
    if row.layout == "timed" and not row.timing:
        row.layout = "closed"
        row.error = "LLMBench sampled without timing: timed replay is not offered"


def _live_reference(session: Session, row: DatasetRecord) -> str | None:
    """Keep a sample through Setup, resource waits, retries and the final check."""
    key = str(row.id)
    jobs = select(Job.id, Job.dataset, Job.benchmark_pin).where(Job.status.not_in(JOB_TERMINAL))
    for job_id, dataset, pin in session.execute(jobs):
        if dataset == key or (row.sha256 and (pin or {}).get("dataset_sha256") == row.sha256):
            return f"job {job_id}"
    active = (
        select(Workspace.id, Workspace.setup, Workspace.search, TargetRevision.document)
        .outerjoin(TargetRevision, (TargetRevision.target_id == Workspace.target_id)
                   & (TargetRevision.revision == Workspace.target_revision))
        .where(Workspace.status != WorkspaceStatus.STOPPED)
    )
    for ws_id, setup, search, target in session.execute(active):
        spec = (setup or {}).get("input") or {}
        workload = (spec.get("target") or {}).get("workload") or {}
        step = ((setup or {}).get("steps") or {}).get("workload") or {}
        refs = [workload.get("dataset"), step.get("dataset"),
                (target or {}).get("validation_dataset")]
        definitions = [(target or {}).get(k) or {} for k in ("benchmark", "final_benchmark")]
        for source in (search, (search or {}).get("pending"), spec.get("search")):
            if not isinstance(source, dict):
                continue
            refs.extend(source.get("search_datasets") or [])
            # Setup has not normalized held-out search datasets yet. Iterating
            # its dictionary would only give us the key "held_out".
            datasets = source.get("datasets")
            if isinstance(datasets, dict):
                held_out = datasets.get("held_out")
                if isinstance(held_out, dict) and isinstance(held_out.get("search_on"), list):
                    refs.extend(held_out["search_on"])
            elif isinstance(datasets, list):
                refs.extend(datasets)
            if isinstance(source.get("benchmarks"), dict):
                definitions.extend(source["benchmarks"].values())
        if key in map(str, refs) or (row.sha256 and any(
            b.get("dataset_sha256") == row.sha256 for b in definitions if isinstance(b, dict)
        )):
            return f"workspace {ws_id}"
    return None


def advance(session: Session) -> None:
    """One savepoint per dataset. A refused deletion cannot roll back a scheduling tick."""
    for row in session.scalars(select(DatasetRecord).where(DatasetRecord.status == BUILDING)):
        try:
            with session.begin_nested():
                _freeze(row)
        except Exception as exc:
            row.error = f"sample temporarily unavailable: {exc}"[:2000]
            logger.warning("sample %s will retry: %s", row.id, row.error)


def cleanup(session: Session) -> None:
    """Run after the scheduler commits, keeping failed transactions out of its unit of work."""
    current = as_utc(now())
    due = select(DatasetRecord).where(
        DatasetRecord.status == FROZEN, DatasetRecord.retention_days.is_not(None),
        DatasetRecord.frozen_at.is_not(None),
        (DatasetRecord.cleanup_retry_at.is_(None)) | (DatasetRecord.cleanup_retry_at <= current),
    ).order_by(DatasetRecord.cleanup_retry_at.asc().nullsfirst(), DatasetRecord.id)
    for row in session.scalars(due):
        # Large, valid database integers can exceed both datetime and timedelta.
        if (current - as_utc(row.frozen_at)).days < row.retention_days:
            continue
        try:
            with session.begin_nested():
                delete_content(session, row, actor="retention", maintenance=True)
        except Exception as exc:
            # A SQL error within a savepoint expires the row. Reload it before
            # recording the failure in the surrounding transaction.
            row.cleanup_attempts += 1
            status = getattr(exc, "status", None)
            row.cleanup_status = {409: "in_use", 403: "permission_denied"}.get(status, "retry")
            row.cleanup_error = str(exc)[:2000]
            delay = 3600 if status == 403 else min(3600, 30 * 2 ** min(row.cleanup_attempts - 1, 7))
            row.cleanup_retry_at = current + timedelta(seconds=delay)
            logger.warning("dataset %s retention deferred (%s): %s",
                           row.id, row.cleanup_status, row.cleanup_error)


def delete_content(session: Session, row: DatasetRecord, *, actor: str,
                   maintenance: bool = False) -> None:
    """The requests go; the row and every measurement on it stay."""
    from app.datasets.profiles import DatasetProfileError

    if row.status == CONTENT_DELETED:
        return
    if row.status == BUILDING:
        raise DatasetRefused("a sample is still building", code="in_use", status=409)
    ref = _live_reference(session, row)
    if ref:
        raise DatasetRefused(f"dataset still required by {ref}", code="in_use", status=409)
    if row.frozen_name and "online" in row.origin:
        client = maintenance_client() if maintenance else _client()
        try:
            if row.frozen_build_id:
                client.release_frozen(
                    row.frozen_name, profile=row.profile_name, build=row.frozen_build_id,
                    sha256=row.sha256, benchmarks=row.managed_benchmarks or [],
                )
            else:
                # A legacy name alone cannot prove that a reused name still
                # denotes this sample. Reconstruct the identity from its build.
                if row.build_row_id and row.profile_name and row.sha256:
                    build = client.build(row.build_row_id)
                    if not build.get("build_id") or build.get("sha256") != row.sha256:
                        raise DatasetRefused("sample build changed", code="in_use", status=409)
                    client.release_frozen(
                        row.frozen_name, profile=row.profile_name, build=build["build_id"],
                        sha256=row.sha256, benchmarks=[],
                    )
                else:
                    raise DatasetRefused("unverified legacy sample", code="in_use", status=409)
            if row.profile_id:
                client.delete(row.profile_id)
        except DatasetProfileError as exc:
            code = {409: "in_use", 403: "permission_denied"}.get(exc.status, "llmbench_unavailable")
            raise DatasetRefused(f"LLMBench did not delete it: {exc}", code=code,
                                 status=exc.status if exc.status in (409, 403) else 502) from exc
    row.status, row.content_deleted_at = CONTENT_DELETED, now()
    row.cleanup_status, row.cleanup_error, row.cleanup_retry_at = "deleted", "", None
    row.error = f"content deleted by {actor}"[:2000]



def out(row: DatasetRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "status": row.status,
        "layout": row.layout,
        "origin": row.origin,
        "model": row.model or None,
        "requests": row.requests,
        "sha256": row.sha256 or None,
        "load": row.load or {"category": "unclear"},
        "summary": row.summary or {},
        "timing": row.timing,
        "frozen_name": row.frozen_name or None,
        "retention_days": row.retention_days,
        "error": row.error or None,
        "frozen_build_id": row.frozen_build_id or None,
        "cleanup": {
            "status": row.cleanup_status or None, "attempts": row.cleanup_attempts,
            "error": row.cleanup_error or None,
            "retry_at": row.cleanup_retry_at.isoformat() if row.cleanup_retry_at else None,
        },
        "actor": row.actor,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
        "content_deleted_at": (row.content_deleted_at.isoformat()
                               if row.content_deleted_at else None),
    }


def loads_by_endpoint(session: Session) -> dict[str, dict[str, Any]]:
    """The latest load reading of each replica something was sampled from."""
    found: dict[str, dict[str, Any]] = {}
    for row in session.scalars(select(DatasetRecord).where(
        DatasetRecord.status.in_((FROZEN, CONTENT_DELETED))).order_by(DatasetRecord.id)):
        endpoint = (row.origin.get("online") or {}).get("endpoint")
        if endpoint and row.load:
            found[endpoint] = row.load
    return found
