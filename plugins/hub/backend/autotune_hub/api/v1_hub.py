"""The Hub on the product API: /api/v1/hub (docs/rework/api-reference.md, "Hub plugin").

Tracks, their entries and their boards, for the standalone Baseline Hub client.
Every answer is read through the same code as the Hub's canonical handlers
(`board.rank`, `enter_track`, `tracks_api`, `templates_api`, `recipe_rules_api`),
so boards, policies and admin operations behave identically everywhere. An entry
is measured by a platform job; `/entries/{id}/job` follows it.

All Hub operations — reads, submissions, track administration, templates, recipe
rules, weights checks, and narrow Hub metadata (`machines`, `card-types`) — live
here so clients only need the Hub plugin API and never reach into raw Core admin
endpoints like `/api/machines`.
"""

from __future__ import annotations

import json
from typing import Any

from app.plugin_api import (
    GPU_TYPES,
    ApiError,
    ConfigRecord,
    Job,
    Pool,
    Principal,
    get_async_session,
    get_principal,
    job_out,
    require_admin_principal,
)
from fastapi import APIRouter, Body, Depends, Header, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub import board
from autotune_hub.api import recipe_rules as recipe_rules_api
from autotune_hub.api import submissions as submissions_api
from autotune_hub.api import templates as templates_api
from autotune_hub.api import tracks as tracks_api
from autotune_hub.api.tracks import _rank_rules, _track_or_404, enter_track
from autotune_hub.api.tuning_agent_link import browser_base
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
)
from autotune_hub.schemas import (
    BaselineResubmit,
    BaselineTrackCreate,
    BaselineTrackOut,
    BaselineTrackUpdate,
    HubEntryInput,
    NodeWeights,
    ParamsRollout,
    ParamsRolloutOut,
    RecipeRuleIn,
    RecipeRuleOut,
    TemplateSyncIn,
    TemplateSyncOut,
    TrackAdoptResult,
    TrackBenchmarkSet,
    TrackEntryCreate,
    TrackEntryPreflight,
    TrackGateSet,
    TrackMetricPreview,
    TrackParamsSet,
    TrackRedlinesSet,
    TrackReferencePlan,
    TrackReferenceSet,
    TrackTemplateCheck,
    TrackTemplateDetail,
    TrackTemplateFlags,
    TrackTemplateIn,
    WeightsCheckIn,
)

router = APIRouter(prefix="/v1/hub", tags=["Hub plugin"])

_ENTRY_STATUS = {
    BaselineSubmissionStatus.QUEUED.value: "queued",
    BaselineSubmissionStatus.RUNNING.value: "measuring",
    BaselineSubmissionStatus.MEASURED.value: "measured",
    BaselineSubmissionStatus.FAILED.value: "failed",
    BaselineSubmissionStatus.ABORTED.value: "aborted",
}


def _iso(moment) -> str | None:
    return moment.isoformat() if moment is not None else None


def _track(track: BaselineTrack, entries: int) -> dict[str, Any]:
    from autotune_hub.publications import target_document

    binding = track.publication
    return {
        "slug": track.slug,
        "title": track.name,
        "track_id": track.id,
        "current_revision_id": track.current_revision_id,
        "publication_no": track.publication_no,
        "write_sequence": track.write_sequence,
        "measurement_batch": track.measurement_batch,
        "pool_id": track.pool_id,
        "pinned_node_ids": list(track.pinned_node_ids or []),
        "metric_categories": track.metric_categories,
        "metric_choices": track.metric_choices,
        "grid_report_levels": track.grid_report_levels,
        "metric_displays": track.metric_displays,
        "quality_sources": track.quality_sources,
        "measurement_only": track.measurement_only,
        "status": track.status,
        "allow_custom_image": track.allow_custom_image,
        "target": {
            **target_document(track),
            "id": str(binding.target_id) if binding and binding.target_id else None,
            "revision": binding.target_revision if binding else None,
            "track": track.slug,
            "created_at": _iso(track.created_at),
        },
        "reference_entry": (
            str((track.reference or {}).get("submission_id"))
            if (track.reference or {}).get("submission_id")
            else None
        ),
        "entries": entries,
        "created_at": _iso(track.created_at),
    }


def _agent(source: dict[str, Any]) -> dict[str, Any] | None:
    """Which agent produced an entry: a hand-off from a workspace says, and
    TuningAgent's own submissions mark themselves."""
    agent = (source or {}).get("agent")
    if isinstance(agent, dict) and agent.get("kind"):
        return {"kind": str(agent["kind"]), "version": str(agent.get("version") or "")}
    if (source or {}).get("kind") != "tuning_agent":
        return None
    return {"kind": "tuning-agent", "version": str(source.get("agent_version") or "")}


def _entry(
    sub: BaselineSubmission, slug: str, latest: BaselineMeasurement | None,
    job_status: str = "",
) -> dict[str, Any]:
    source = dict(sub.source or {})
    verdict = None
    if latest is not None:
        verdict = "pass" if latest.passed and latest.feasible is not False else "fail"
    return {
        "id": str(sub.id),
        "track": slug,
        "name": sub.name,
        "config": {"id": str(sub.config_id) if sub.config_id else None,
                   "config_hash": sub.config_hash or ""},
        "bfcl_sweep": dict(sub.bfcl_sweep or {}),
        "job": str(sub.job_id) if sub.job_id else None,
        "job_status": job_status,
        "status": _ENTRY_STATUS.get(sub.status, sub.status),
        "cancel_requested": sub.abort_requested_at is not None,
        "failure": ({"class": sub.failure_class, "message": sub.error}
                    if sub.failure_class else None),
        "verdict": verdict,
        "objective": ({"mean": latest.objective_value}
                      if latest is not None and latest.objective_value is not None else None),
        "metrics": dict(latest.metrics or {}) if latest is not None else {},
        "provenance": {"workspace": source.get("workspace"), "agent": _agent(source)},
        "submitted_by": sub.created_by_name or "",
        # Who may cancel or resubmit it: the user's id on this install.
        "submitted_by_id": str(sub.created_by) if sub.created_by else None,
        "version": sub.version,
        "supersedes": str(sub.supersedes_id) if sub.supersedes_id else None,
        # The run its latest measurement came from: what a catalog export names.
        "run": str(latest.run_id) if latest is not None and latest.run_id else None,
        "created_at": _iso(sub.created_at),
        "annotations": dict(source.get("annotations") or {}),
    }


async def _latest(session: AsyncSession, subs: list[BaselineSubmission]) -> dict:
    rows = (await session.execute(
        select(BaselineMeasurement)
        .where(BaselineMeasurement.submission_id.in_([s.id for s in subs] or [0]))
        .order_by(BaselineMeasurement.id)
    )).scalars().all()
    return {m.submission_id: m for m in rows}


async def _job_statuses(session: AsyncSession, subs: list[BaselineSubmission]) -> dict:
    ids = [s.job_id for s in subs if s.job_id]
    if not ids:
        return {}
    rows = (await session.execute(select(Job.id, Job.status).where(Job.id.in_(ids)))).all()
    return dict(rows)


def _page(items: list, limit: int, key) -> tuple[list, str | None]:
    more = len(items) > limit
    items = items[:limit]
    return items, (str(key(items[-1])) if more and items else None)


@router.get("/tracks", summary="Tracks")
async def list_tracks(
    model: str | None = None,
    card_type: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    query = select(BaselineTrack).order_by(BaselineTrack.id)
    if model:
        query = query.where(BaselineTrack.model_name == model)
    if card_type:
        query = query.where(BaselineTrack.gpu_type == card_type)
    if cursor:
        if not cursor.isdigit():
            raise ApiError(422, "invalid", "cursor is the one a page gave")
        query = query.where(BaselineTrack.id > int(cursor))
    tracks, next_cursor = _page(
        list((await session.execute(query.limit(limit + 1))).scalars()), limit, lambda t: t.id)
    entries = dict((await session.execute(
        select(BaselineSubmission.track_id, func.count(BaselineSubmission.id))
        .where(BaselineSubmission.track_id.in_([t.id for t in tracks] or [0]))
        .group_by(BaselineSubmission.track_id)
    )).all())
    return {"items": [_track(t, entries.get(t.id, 0)) for t in tracks],
            "next_cursor": next_cursor}


@router.get("/tracks/{slug}", summary="A track")
async def get_track(
    slug: str,
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    track = await _track_or_404(session, slug)
    entries = (await session.execute(
        select(func.count(BaselineSubmission.id)).where(BaselineSubmission.track_id == track.id)
    )).scalar_one()
    return {
        **_track(track, entries),
        "has_registered_machine": await submissions_api._has_track_machine(session, track),
    }


@router.get("/tracks/{slug}/entries", summary="A track's entries, newest first")
async def list_entries(
    slug: str,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    track = await _track_or_404(session, slug)
    query = (select(BaselineSubmission).where(BaselineSubmission.track_id == track.id)
             .order_by(BaselineSubmission.id.desc()))
    if status:
        inner = [k for k, v in _ENTRY_STATUS.items() if v == status]
        query = query.where(BaselineSubmission.status.in_(inner or [status]))
    if cursor:
        if not cursor.isdigit():
            raise ApiError(422, "invalid", "cursor is the one a page gave")
        query = query.where(BaselineSubmission.id < int(cursor))
    subs, next_cursor = _page(
        list((await session.execute(query.limit(limit + 1))).scalars()), limit, lambda s: s.id)
    latest, jobs = await _latest(session, subs), await _job_statuses(session, subs)
    return {"items": [_entry(s, slug, latest.get(s.id), jobs.get(s.job_id, ""))
                      for s in subs],
            "next_cursor": next_cursor}


@router.get("/entries",
            summary="Entries across tracks, newest first: `submitted_by=me` for one's own")
async def list_all_entries(
    submitted_by: str | None = None,
    track: str | None = None,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    query = (select(BaselineSubmission, BaselineTrack.slug)
             .join(BaselineTrack, BaselineTrack.id == BaselineSubmission.track_id)
             .order_by(BaselineSubmission.id.desc()))
    if submitted_by == "me":
        query = query.where(BaselineSubmission.created_by == principal.user.id)
    elif submitted_by:
        query = query.where(BaselineSubmission.created_by_name == submitted_by)
    if track:
        from autotune_hub.models import TrackAddress

        query = query.where(BaselineTrack.id == select(TrackAddress.track_id)
                            .where(TrackAddress.slug == track).scalar_subquery())
    if status:
        inner = [k for k, v in _ENTRY_STATUS.items() if v == status]
        query = query.where(BaselineSubmission.status.in_(inner or [status]))
    if cursor:
        if not cursor.isdigit():
            raise ApiError(422, "invalid", "cursor is the one a page gave")
        query = query.where(BaselineSubmission.id < int(cursor))
    rows, next_cursor = _page(list((await session.execute(query.limit(limit + 1))).all()),
                              limit, lambda r: r[0].id)
    subs = [sub for sub, _ in rows]
    latest, jobs = await _latest(session, subs), await _job_statuses(session, subs)
    return {"items": [_entry(sub, slug, latest.get(sub.id), jobs.get(sub.job_id, ""))
                      for sub, slug in rows],
            "next_cursor": next_cursor}


async def _config(session: AsyncSession, ref: Any) -> ConfigRecord:
    if isinstance(ref, dict):
        if "config_hash" in ref:
            row = (await session.execute(select(ConfigRecord).where(
                ConfigRecord.config_hash == str(ref["config_hash"])))).scalars().first()
            if row is None:
                raise ApiError(404, "not_found", f"no config {ref['config_hash']}")
            return row
        if "id" not in ref:
            raise ApiError(
                422, "not_supported",
                "name a config by id or hash; import anything else with "
                "POST /api/v1/configs/import first",
                [{"path": "/config", "message": "expected a config id"}],
            )
        ref = ref["id"]
    if not str(ref).isdigit():
        raise ApiError(422, "invalid", "config names a config id",
                       [{"path": "/config", "message": "expected a config id"}])
    row = await session.get(ConfigRecord, int(str(ref)))
    if row is None:
        raise ApiError(404, "not_found", f"no config {ref}")
    return row


@router.post("/tracks/{slug}/entries", status_code=202,
             summary="Submit a config; the Hub measures it with a job on the full benchmark")
async def submit_entry(
    slug: str,
    body: HubEntryInput,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    """Set expected_track_revision to the current_revision_id shown while drafting.
    A mismatch returns 409 for a new entry. A previously accepted Idempotency-Key
    returns its original entry, even after a revision change. On a standalone
    BFCL track, pass bfcl_sweep to scan. On a new version omit it to inherit
    the plan or pass null to use the benchmark defaults, including any preset grid."""
    if not body.config and body.from_entry is None:
        raise ApiError(422, "invalid", "an entry names its config, or the entry it is a new "
                       "version of (`from`)", [{"path": "/config", "message": "required"}])
    expected = body.expected_track_revision
    # Serialize the replay lookup with publication and creation. A replay has
    # already been measured or queued on its original revision.
    track = await _track_or_404(session, slug, lock=expected is not None or bool(idempotency_key))
    if idempotency_key:
        sub = await session.scalar(select(BaselineSubmission).where(
            BaselineSubmission.track_id == track.id,
            BaselineSubmission.created_by_name == principal.actor,
            BaselineSubmission.source["idempotency_key"].as_string() == idempotency_key,
        ).order_by(BaselineSubmission.id).limit(1))
        if sub is not None:
            if "bfcl_sweep" in body.model_fields_set:
                grid = body.bfcl_sweep.resolved() if body.bfcl_sweep else None
                if grid != (sub.bfcl_sweep or {}).get("resolved_concurrencies"):
                    raise ApiError(
                        409, "state_conflict", "use a new Idempotency-Key for a different grid",
                        [{"path": "/bfcl_sweep", "message": "different concurrency grid"}],
                    )
            return _entry(sub, slug, (await _latest(session, [sub])).get(sub.id))
    submissions_api._require_track_revision(track, expected)
    if body.from_entry is not None:
        return await _new_version(session, principal, slug, body, idempotency_key)
    config = await _config(session, body.config)
    note = body.note or ""
    entry = TrackEntryCreate(
        name=(note[:128] or f"config {config.id}"),
        notes=note,
        bfcl_sweep=body.bfcl_sweep,
        recipe_text=json.dumps(config.recipe or {}),
        recipe_source=f"config {config.id}",
        files=dict(config.files or {}),
    )
    source = {"kind": "config", "config_id": config.id, "config_hash": config.config_hash,
              "annotations": body.annotations or {}}
    if idempotency_key:
        source["idempotency_key"] = idempotency_key
    out = await enter_track(slug, entry, principal, session, source=source)
    sub = await session.get(BaselineSubmission, out.id)
    return _entry(sub, slug, None)


async def _entry_or_404(session: AsyncSession, slug: str, entry_id: str):
    track = await _track_or_404(session, slug)
    sub = await session.get(BaselineSubmission, int(entry_id)) if entry_id.isdigit() else None
    if sub is None or sub.track_id != track.id:
        raise ApiError(404, "not_found", f"track {slug} has no entry {entry_id}")
    return sub


def _require_owner(sub: BaselineSubmission, principal: Principal) -> None:
    """Only whoever submitted an entry, or an admin, changes it."""
    if principal.user.role == "admin" or (sub.created_by and sub.created_by == principal.user.id):
        return
    raise ApiError(403, "forbidden",
                   f"entry {sub.id} was submitted by {sub.created_by_name or 'someone else'}")


async def _new_version(session, principal, slug, body: HubEntryInput, idempotency_key):
    """`from: {"entry": id}`: the next version of that entry, its config
    measured again, or `config` in its place. The old version and its
    measurement stay as they were."""
    old = await _entry_or_404(session, slug, str(body.from_entry["entry"]))
    _require_owner(old, principal)
    overrides: dict[str, Any] = {}
    if body.note:
        overrides["notes"] = body.note
    if "bfcl_sweep" in body.model_fields_set:
        overrides["bfcl_sweep"] = body.bfcl_sweep
    if body.config:
        config = await _config(session, body.config)
        if dict(config.files or {}) != dict(old.files or {}):
            raise ApiError(
                422, "not_supported",
                "a new version keeps the files its engine mounts; submit a config with "
                "other files as an entry of its own",
                [{"path": "/config", "message": "its files differ from the entry's"}])
        overrides["recipe_text"] = json.dumps(config.recipe or {})
    source = {"kind": "version", "from_entry": old.id, "annotations": body.annotations or {}}
    if idempotency_key:
        source["idempotency_key"] = idempotency_key
    out = await submissions_api.resubmit_entry(
        old.id, BaselineResubmit(**overrides), principal, session, source=source,
    )
    sub = await session.get(BaselineSubmission, out.id)
    return _entry(sub, slug, None)


@router.post("/tracks/{slug}/entries/check",
             summary="Every check an entry meets on its way to a measurement, without submitting")
async def check_entry(
    slug: str,
    body: HubEntryInput = Body(default_factory=HubEntryInput),
    stream: bool = False,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    """`{"config": id}` checks that config on the track; `{"from": {"entry":
    id}}` checks an entry's config again; no body checks the track itself,
    with its first verified image. `stream=true` answers as it goes, one JSON
    object per line, as the old preflight does."""
    track = await _track_or_404(session, slug)
    submissions_api._require_track_revision(track, body.expected_track_revision)
    old = None
    if body.from_entry is not None:
        old = await _entry_or_404(session, slug, str(body.from_entry["entry"]))
    await tracks_api.bfcl_sweep_snapshot(submissions_api._sweep_plan(body, old), track, session)
    raw: dict[str, Any] = {}
    config = None
    if body.config:
        config = await _config(session, body.config)
    elif old is not None:
        if not old.config_id:
            raise ApiError(409, "state_conflict",
                           f"entry {old.id} has no config record; check a config instead")
        config = await _config(session, {"id": old.config_id})
    if config is not None:
        raw = {"recipe_text": json.dumps(config.recipe or {}), "files": dict(config.files or {})}
    return await tracks_api.preflight_entry(slug, TrackEntryPreflight(**raw), stream,
                                            principal, session)


@router.post("/tracks/{slug}/entries/{entry_id}/cancel", status_code=202,
             summary="Cancel an entry: queued, it ends now; measuring, its job is stopped")
async def cancel_entry(
    slug: str,
    entry_id: str,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    sub = await _entry_or_404(session, slug, entry_id)
    _require_owner(sub, principal)
    if sub.status in submissions_api._TERMINAL:
        raise ApiError(409, "state_conflict",
                       f"entry {entry_id} is already {_ENTRY_STATUS.get(sub.status, sub.status)}")
    await submissions_api.abort_submission(sub.id, principal, session)
    sub = await session.get(BaselineSubmission, sub.id)
    jobs = await _job_statuses(session, [sub])
    return _entry(sub, slug, (await _latest(session, [sub])).get(sub.id),
                  jobs.get(sub.job_id, ""))


@router.get("/tracks/{slug}/entries/{entry_id}", summary="An entry, its job and its verdict")
async def get_entry(
    slug: str,
    entry_id: str,
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    sub = await _entry_or_404(session, slug, entry_id)
    jobs = await _job_statuses(session, [sub])
    return _entry(sub, slug, (await _latest(session, [sub])).get(sub.id),
                  jobs.get(sub.job_id, ""))


@router.get("/tracks/{slug}/entries/{entry_id}/job",
            summary="The job measuring the entry: its steps and measurements so far")
async def get_entry_job(
    slug: str,
    entry_id: str,
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    sub = await _entry_or_404(session, slug, entry_id)
    if not sub.job_id:
        raise ApiError(404, "not_found",
                       f"entry {entry_id} has no job yet" if sub.status == "queued"
                       else f"entry {entry_id} was measured before jobs")
    job_id = sub.job_id
    return await session.run_sync(lambda s: job_out(s, s.get(Job, job_id)))


@router.get("/configs/{config_id}/measurements")
async def config_measurements(
    config_id: int,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    from sqlalchemy.orm import undefer

    from autotune_hub.baselines import source

    if principal.managed:
        raise ApiError(404, "not_found", "No Hub measurement history")
    rows = await session.scalars(
        select(BaselineMeasurement)
        .options(undefer(BaselineMeasurement.historical_evidence))
        .where(BaselineMeasurement.config_id == config_id)
        .order_by(BaselineMeasurement.id)
    )
    items = []
    for row in rows:
        track = await session.get(BaselineTrack, row.track_id) if row.track_id else None
        uses = []
        if track and track.reference.get("measurement_id") == row.id:
            uses.append("reference")
        if track:
            uses.extend(
                f"quality:{k}"
                for k, v in track.quality_sources.items()
                if v.get("measurement_id") == row.id
            )
        items.append(
            {
                **source(row),
                "track": track.slug if track else None,
                "uses": uses,
                "historical_evidence": row.historical_evidence,
            }
        )
    return {"items": items}


@router.get("/tracks/{slug}/board", summary="The ranking of a track's entries")
async def get_board(
    slug: str,
    method: str = "llmbench",
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    if method != "llmbench":
        raise ApiError(422, "invalid", "the Hub measures with llmbench only",
                       [{"path": "/method", "message": "unknown method"}])
    track = await _track_or_404(session, slug)
    measurements = list((await session.execute(
        select(BaselineMeasurement).where(BaselineMeasurement.track_id == track.id)
        .order_by(BaselineMeasurement.id)
    )).scalars())
    by_id = {m.id: m for m in measurements}
    rows = board.rank(measurements, include_metrics=True, **_rank_rules(track))
    out = []
    for row in rows:
        m = by_id[row["measurement_id"]]
        agent = _agent(row.get("source") or {})
        out.append(
            {
                "rank": row["rank"],
                "entry": str(row["submission_id"]),
                "config": str(row["config_id"]) if row.get("config_id") else None,
                "objective": row["value"],
                "metrics": row["metrics"],
                "judgement": row["judgement"],
                "comparison": row["comparison"],
                "verdict": "pass" if row["passed"] and row["feasible"] is not False else "fail",
                "benchmark_hash": row["benchmark_config_hash"],
                "stale_benchmark": row["stale_benchmark"],
                "unranked_reason": row["unranked_reason"] or None,
                "agent": f"{agent['kind']}@{agent['version']}" if agent else None,
                "measurement": str(m.id),
                "measurement_revision": (m.source or {}).get("track_revision"),
                "measurement_batch": (m.source or {}).get("measurement_batch"),
                "scoring_revision": None if row["stale_benchmark"] else track.current_revision_id,
                "workspace": (m.source or {}).get("workspace"),
                "job": str(m.job_id) if m.job_id else None,
                "run": str(m.run_id) if m.run_id else None,
            }
        )
    return {"track": track.slug, "revision": _track(track, 0)["target"]["revision"],
            "rows": out}


@router.get("/tracks/{slug}/benchmark", summary="The track's benchmark, as LLMBench holds it")
async def get_benchmark(
    slug: str,
    format: str = Query("summary", pattern="^(summary|yaml)$"),
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    """`summary`: its modules, the live config hash against the one the track
    recorded, and a link. `yaml` (admins): LLMBench's own export, params
    included."""
    track = await _track_or_404(session, slug)
    out = {"id": track.benchmark_slug or None,
           "benchmark_hash": track.benchmark_config_hash or ""}
    if format == "yaml":
        if principal.user.role != "admin":
            raise ApiError(403, "forbidden", "the benchmark's YAML is for admins")
        if not track.benchmark_slug:
            raise ApiError(409, "state_conflict", f"track {slug} has no benchmark yet")
        import anyio

        read = await anyio.to_thread.run_sync(
            tracks_api._read_benchmark, {"id": track.id, "benchmark_slug": track.benchmark_slug})
        if not read["ok"]:
            raise ApiError(502, "upstream_error", read["error"])
        return {**out, "yaml": tracks_api.to_yaml(read["doc"])}
    live = await tracks_api.track_benchmark(slug, principal, session)
    return {**out, **live.model_dump(exclude={"recorded_config_hash"})}


@router.get("/templates", summary="The benchmark templates a track can be created from")
async def list_templates(
    all: bool = False,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    rows = await templates_api.track_templates(all, principal, session)
    return {"items": [r.model_dump() if hasattr(r, "model_dump") else r for r in rows]}


@router.post("/templates/check", response_model=TrackTemplateCheck,
             summary="Validate a track benchmark template YAML without saving")
async def check_template(
    body: TrackTemplateIn,
    name: str = Query(""),
    principal: Principal = Depends(require_admin_principal),
):
    return await templates_api.check_track_template(body, name, principal)


@router.get("/templates/{name}", summary="One template: its YAML and the tracks made from it")
async def get_template(
    name: str,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    return await templates_api.get_track_template(name, principal, session)


@router.put("/templates/{name}", response_model=TrackTemplateDetail,
            summary="Create or replace a benchmark template")
async def save_template(
    name: str,
    body: TrackTemplateIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await templates_api.save_track_template(name, body, principal, session)


@router.patch("/templates/{name}", response_model=TrackTemplateDetail,
              summary="Toggle listed/default flags on a benchmark template")
async def flag_template(
    name: str,
    body: TrackTemplateFlags,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await templates_api.flag_track_template(name, body, principal, session)


@router.delete("/templates/{name}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Delete an unused benchmark template")
async def delete_template(
    name: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    await templates_api.delete_track_template(name, principal, session)


@router.get("/recipe-rules", summary="Recipe rules enforced on Hub entries and catalog exports")
async def list_recipe_rules(
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    rows = await recipe_rules_api.recipe_rules(principal, session)
    return {"items": [r.model_dump(mode="json") for r in rows]}


@router.put("/recipe-rules/{name}", response_model=RecipeRuleOut,
            summary="Create or update a recipe rule")
async def save_recipe_rule(
    name: str,
    body: RecipeRuleIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await recipe_rules_api.save_recipe_rule(name, body, principal, session)


@router.delete("/recipe-rules/{name}", status_code=status.HTTP_204_NO_CONTENT,
               summary="Delete a recipe rule")
async def delete_recipe_rule(
    name: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    await recipe_rules_api.delete_recipe_rule(name, principal, session)


@router.get("/machines", include_in_schema=False)
@router.get("/nodes", summary="Pool and node choices for track placement (admins only)")
async def list_nodes(
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    rows = await tracks_api.pinnable_machines(_, session)
    pools = (await session.scalars(select(Pool).order_by(Pool.name, Pool.id))).all()
    return {
        "pools": [{"id": p.id, "name": p.name, "gpu_type": p.gpu_type} for p in pools],
        "items": rows
    }


@router.get("/card-types", summary="Canonical accelerator card types offered by Hub forms")
async def list_card_types(_: Principal = Depends(get_principal)):
    return {"card_types": list(GPU_TYPES)}


@router.post("/parse", summary="Compile a pasted launch command into structured Hub fields")
async def parse_command(
    body: dict[str, Any] = Body(...),
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await submissions_api.parse_command(body, principal, session)


# -- track administration (admins only) ----------------------------------------------


@router.post("/tracks", response_model=BaselineTrackOut, status_code=status.HTTP_201_CREATED,
             summary="Create a new Baseline Hub track")
async def create_track(
    body: BaselineTrackCreate,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.create_track(body, principal, session)


@router.post("/tracks/{slug}/changes/preview")
async def preview_change(
    slug: str, body: dict[str, Any] = Body(...),
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    from autotune_hub.changes import plan_change

    return await plan_change(session, slug, principal, body)


@router.post("/tracks/{slug}/changes/apply")
async def publish_change(
    slug: str, body: dict[str, Any] = Body(...),
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    from autotune_hub.changes import apply_change

    result = await apply_change(
        session, slug, principal, body, preview_id=body.pop("preview_id", None)
    )
    await session.commit()
    return result


@router.get("/tracks/{slug}/publications")
async def publications(
    slug: str, _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    from autotune_hub.models import TrackPublication, TrackRevision

    track = await tracks_api._track_or_404(session, slug)
    rows = await session.execute(
        select(TrackPublication, TrackRevision.document)
        .join(TrackRevision, TrackRevision.id == TrackPublication.revision_id)
        .where(TrackPublication.track_id == track.id).order_by(TrackPublication.sequence.desc())
    )
    return {"track_id": track.id, "slug": track.slug, "items": [
        {"revision_id": row.revision_id, "sequence": row.sequence,
         "target_id": row.target_id, "target_revision": row.target_revision,
         "measurement_batch": row.measurement_batch, "actor": row.actor,
         "created_at": _iso(row.created_at), "document": doc} for row, doc in rows
    ]}


@router.patch("/tracks/{slug}", response_model=BaselineTrackOut,
              summary="Update a track's editable settings")
async def update_track(
    slug: str,
    body: BaselineTrackUpdate,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.update_track(slug, body, principal, session)


@router.post("/tracks/{slug}/gate", response_model=BaselineTrackOut,
             summary="Change a track's SLO gate")
async def set_track_gate(
    slug: str,
    body: TrackGateSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.set_track_gate(slug, body, principal, session)


@router.post("/tracks/{slug}/retry-benchmark", response_model=BaselineTrackOut,
             summary="Retry creating/binding a draft track's benchmark")
async def retry_benchmark(
    slug: str,
    body: dict[str, Any] | None = Body(default=None),
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.retry_benchmark(slug, body, principal, session)


@router.post("/tracks/{slug}/benchmark", response_model=BaselineTrackOut,
             summary="Replace or rebind a track's LLMBench benchmark")
async def set_track_benchmark(
    slug: str,
    body: TrackBenchmarkSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.set_track_benchmark(slug, body, principal, session)


@router.post("/tracks/{slug}/reference", response_model=TrackReferencePlan,
             summary="Preview or confirm a track's reference baseline entry")
async def confirm_reference(
    slug: str,
    body: TrackReferenceSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.confirm_reference(slug, body, principal, session)


@router.post("/tracks/{slug}/redlines", response_model=BaselineTrackOut,
             summary="Adjust a track's quality redlines")
async def set_track_redlines(
    slug: str,
    body: TrackRedlinesSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.set_track_redlines(slug, body, principal, session)


@router.post("/tracks/{slug}/params", response_model=BaselineTrackOut,
             summary="Edit LLMBench module parameters for a track")
async def set_track_params(
    slug: str,
    body: TrackParamsSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.set_track_params(slug, body, principal, session)


@router.post("/tracks/{slug}/template-sync", response_model=TemplateSyncOut,
             summary="Sync a track's benchmark with its template")
async def track_template_sync(
    slug: str,
    body: TemplateSyncIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.track_template_sync(slug, body, principal, session)


@router.post("/tracks/{slug}/retire", response_model=BaselineTrackOut,
             summary="Retire an open track")
async def retire_track(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.retire_track(slug, principal, session)


@router.post("/tracks/{slug}/reopen", response_model=BaselineTrackOut,
             summary="Reopen a retired track")
async def reopen_track(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.reopen_track(slug, principal, session)


@router.post("/tracks/{slug}/adopt-submissions", response_model=TrackAdoptResult,
             summary="Adopt matching free-form submissions into a track")
async def adopt_submissions(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.adopt_submissions(slug, principal, session)


@router.post("/tracks/{slug}/weights/check", response_model=list[NodeWeights],
             summary="Recheck weights presence on every candidate machine for a track")
async def recheck_weights(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.recheck_weights(slug, principal, session)


@router.post("/track-metrics", summary="Preview a new track's metric choices without creating it")
async def preview_track_metrics(
    body: TrackMetricPreview,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Supply a template and its search gate, or an existing benchmark slug.

    This admin preview never imports or seals a benchmark. Each metric belongs to a
    specific module instance. Filter by `uses` and preserve the selected key and unit.
    The binding step still validates against the actual benchmark at creation time.
    """
    import anyio

    custom = await templates_api.saved_templates(session) if body.template else {}
    return await anyio.to_thread.run_sync(tracks_api.preview_track_metrics, body, custom)


@router.post("/weights-check", response_model=list[NodeWeights],
             summary="Probe weights presence before creating a track")
async def check_weights_now(
    body: WeightsCheckIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.check_weights_now(body, principal, session)


@router.post("/params-rollout", response_model=ParamsRolloutOut,
             summary="Roll out benchmark parameter changes across multiple tracks")
async def params_rollout(
    body: ParamsRollout,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await tracks_api.params_rollout(body, principal, session)


@router.post("/tracks/{slug}/entries/{entry_id}/set-reference",
             summary="Toggle whether a track entry is marked as a baseline reference")
async def set_entry_reference(
    slug: str,
    entry_id: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    sub = await _entry_or_404(session, slug, entry_id)
    return await submissions_api.set_reference(sub.id, principal, session)


@router.get("/track-defaults", summary="What a new track starts from")
async def get_track_defaults(
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    return await tracks_api.track_defaults(principal, session)


@router.get("/flags", summary="The engine flag catalog the entry editor reads")
async def get_flags(_: Principal = Depends(get_principal)):
    return {"engines": submissions_api.catalog_payload()}


@router.get("/leaderboard", summary="Every measurement ranked within its own partition")
async def get_leaderboard(
    model: str = "",
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    """Partitions are (served model, card type, card count, benchmark, metric):
    numbers are never ranked across them."""
    rows = await submissions_api.leaderboard(model, principal, session)
    items = []
    for row in rows:
        r = row.model_dump(mode="json")
        r["measurement"] = str(r.pop("measurement_id"))
        r["entry"] = str(r.pop("submission_id")) if r.get("submission_id") else None
        r.pop("submission_id", None)
        items.append(r)
    return {"items": items}


@router.get("/legacy-calls", summary="Who still calls the old /api/baseline-hub routes")
async def get_legacy_calls(principal: Principal = Depends(get_principal)):
    """Calls since this API process started, per route and caller. An install
    with several API pods answers for the pod asked."""
    if principal.user.role != "admin":
        raise ApiError(403, "forbidden", "admins only")
    from autotune_hub import legacy

    return {"items": legacy.calls()}


# -- the platform's hooks: a track as a target, a hand-off to a track ----------------


def track_target(db, slug: str) -> dict[str, Any] | None:
    """`Plugin.track_targets`: the track's target document, for a workspace
    with `target: {"track": slug}`."""
    from autotune_hub.publications import find_track, target_document

    track = find_track(db, slug)
    if track is None:
        return None
    target = target_document(track)
    return target


async def handoff_to_track(session: AsyncSession, principal, config, evidence: dict,
                           settings: dict) -> dict[str, Any]:
    """`Plugin.handoff_destinations["track"]`: the config becomes an entry,
    which the Hub measures on the track's benchmark with a job."""
    from fastapi import HTTPException

    slug = str(settings.get("slug") or "")
    source: dict[str, Any] = {"kind": "handoff", "config_id": config.id,
                              "config_hash": config.config_hash, **evidence}
    workspace = (evidence or {}).get("workspace")
    if workspace:
        from app.plugin_api import Workspace

        row = await session.get(Workspace, int(workspace["id"]))
        if row is not None:
            # The receiving Track may already have moved on. The tuning pin and
            # its start config come from the Workspace, never from today's Track.
            source["workspace"] = {
                **workspace,
                "track_revision": row.track_revision_id,
                "target_id": row.target_id,
                "target_revision": row.target_revision,
                "start_config_id": (row.search or {}).get("start"),
            }
            source["agent"] = {k: (row.agent or {}).get(k) for k in ("kind", "version")}
    entry = TrackEntryCreate(
        name=str(settings.get("name") or f"config {config.id}")[:128],
        notes=str(settings.get("note") or "Handed on with its evidence."),
        recipe_text=json.dumps(config.recipe or {}),
        recipe_source=f"config {config.id}",
        files=dict(config.files or {}),
    )
    try:
        track = await _track_or_404(session, slug, lock=True)
        if "track_id" in settings and str(settings["track_id"]) != str(track.id):
            raise ValueError("the destination no longer matches this track; reload the workspace")
        out = await enter_track(track.slug, entry, principal, session, source=source, commit=False)
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc
    receipt = await session.get(BaselineSubmission, out.id)
    result = {
        "entry": str(out.id), "track": track.slug, "track_id": track.id,
        "track_revision": receipt.benchmark_pin["track_revision"],
        "url": f"/api/v1/hub/tracks/{track.slug}/entries/{out.id}",
    }
    site = browser_base("AUTOTUNE_HUB_PUBLIC_URL")
    if site:
        result["entry_url"] = f"{site}/baseline-hub/{out.id}"
    return result
