"""A track for TuningAgent: what to tune, and taking its results back.

    GET  /api/agent/v1/tracks/{slug}/workspace     the track as a workspace body
    POST /api/agent/v1/tracks/{slug}/submissions   a TuningAgent result, as an entry
    GET  /api/agent/v1/submissions/{id}            how that entry is doing

The export answers the parts of a TuningAgent create body a track decides:
`target` (model, card, verified images, the benchmark by slug, the ranking
metric and every redline the benchmark judges) and `search.bases` (the
reference entry, as the recipe it ran). Redlines are written as raw LLMBench
keys (`perf_guidellm_sweep.ttft_p50_ms`), the exact numbers LLMBench judges,
so nothing is translated on the way.

A submission is always accepted when the Hub can run it: it is measured with
the track's whole benchmark and judged by the track's current rules, like
every entry. A benchmark changed since the workspace was bound is a warning
next to the entry's TuningAgent mark, never a refusal: an expensive run's
result deserves a measurement.
"""

from __future__ import annotations

import json
from typing import Any

import anyio
from app.plugin_api import (
    Campaign,
    Candidate,
    Principal,
    Run,
    direction,
    get_async_session,
    get_principal,
    run_recipe,
)
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub import board
from autotune_hub.api.agent_tracks import _error, _track_or_404
from autotune_hub.api.submissions import _queued_reasons
from autotune_hub.api.tracks import _rank_rules, enter_track
from autotune_hub.benchmark_binding import BenchmarkBinder
from autotune_hub.models import BaselineMeasurement, BaselineSubmission, BaselineTrack
from autotune_hub.provenance import TUNING_AGENT, warnings_for
from autotune_hub.schemas import TrackEntryCreate

router = APIRouter(prefix="/agent/v1", tags=["agent"])


# -- the export ------------------------------------------------------------------------


class WorkspaceExport(BaseModel):
    """The parts of a TuningAgent create body the track decides. The rest
    (search settings, grant, agent) is the console's."""

    target: dict[str, Any]
    search: dict[str, Any]
    # What the export could not carry, in plain words.
    warnings: list[str] = Field(default_factory=list)


def accepted_hashes(track: BaselineTrack) -> list[str]:
    """The benchmark hashes the track's board compares: the current one and
    the older ones kept in its lineage."""
    out = []
    for h in [track.benchmark_config_hash or "", *(track.benchmark_config_hashes or [])]:
        if h and h not in out:
            out.append(h)
    return out


def redlines_of(modules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every redline the benchmark judges, by module instance, as LLMBench
    keys: a minimum is `>=`, a maximum `<=`."""
    out = []
    for module in modules:
        for metric in module.get("metrics") or []:
            if metric.get("role") != "redline":
                continue
            ref = f"{module['key']}.{metric['key']}"
            if metric.get("min_val") is not None:
                out.append({"metric": ref, "op": ">=", "value": float(metric["min_val"])})
            if metric.get("max_val") is not None:
                out.append({"metric": ref, "op": "<=", "value": float(metric["max_val"])})
    return out


def _reference_recipe(sync, measurement: BaselineMeasurement) -> dict[str, Any] | None:
    """The reference entry as the recipe it ran: the entry's own recipe, or
    for an entry of flags, the recipe its run rendered."""
    if measurement.recipe:
        return dict(measurement.recipe)
    run = sync.get(Run, measurement.run_id) if measurement.run_id else None
    campaign = sync.get(Campaign, run.campaign_id) if run is not None else None
    if campaign is None:
        return None
    candidate = sync.get(Candidate, run.candidate_id) if run.candidate_id else None
    config = dict(candidate.config or {}) if candidate is not None else {}
    try:
        return run_recipe(campaign, config, run.image or "").model_dump()
    except Exception:
        # An engine or campaign shape the recipe rendering does not know: the
        # export says so (no start config) rather than failing.
        return None


@router.get("/tracks/{slug}/workspace", response_model=WorkspaceExport)
async def track_workspace(
    slug: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The track as the target and start config of a TuningAgent workspace."""
    track = await _track_or_404(session, slug)
    modules = await anyio.to_thread.run_sync(
        lambda: BenchmarkBinder().modules(track.benchmark_slug)
    )
    if not modules:
        raise _error(
            status.HTTP_502_BAD_GATEWAY, "benchmark_unreadable",
            detail=f"could not read benchmark {track.benchmark_slug!r} from LLMBench",
        )
    warnings: list[str] = []
    bases: list[dict[str, Any]] = []
    ref_id = (track.reference or {}).get("measurement_id")
    reference = await session.get(BaselineMeasurement, ref_id) if ref_id else None
    if reference is None:
        warnings.append("the track has no confirmed reference entry: give search.bases "
                        "a start config")
    else:
        recipe = await session.run_sync(lambda sync: _reference_recipe(sync, reference))
        if recipe is None:
            warnings.append(f"the reference entry (measurement {reference.id}) has no recipe "
                            "to start from (no run on record, or one its recipe can't be read "
                            "from): give search.bases a start config")
        else:
            bases.append({"name": f"reference (entry {reference.submission_id})",
                          "recipe": recipe})
        if reference.files:
            warnings.append("the reference entry mounts files ("
                            + ", ".join(sorted(reference.files))
                            + "), which a base cannot carry yet: the start config runs "
                            "without them")
    metric = track.ranking_metric or ""
    target = {
        "model": {
            "name": track.model_name or "",
            "path": track.model_path,
            "served_model_name": track.served_model_name,
            "precision": track.precision or "",
        },
        "hardware": {"gpu_type": track.gpu_type},
        "images": [str(i.get("image")) for i in track.images or [] if i.get("image")],
        "benchmark": {"slug": track.benchmark_slug},
        "objective": {
            "target_metric": metric,
            "direction": direction({"target_metric": metric}),
            "redlines": redlines_of(modules),
        },
        "track": {
            "slug": track.slug,
            "benchmark": track.benchmark_slug,
            "benchmark_hash": track.benchmark_config_hash or "",
            "accepted_benchmark_hashes": accepted_hashes(track),
        },
    }
    return WorkspaceExport(target=target, search={"bases": bases}, warnings=warnings)


# -- submissions -----------------------------------------------------------------------


class AgentSubmissionIn(BaseModel):
    """A TuningAgent result: the config as it ran, and where it came from."""

    name: str = Field(min_length=1, max_length=128)
    notes: str = ""
    # The resolved recipe ({engine, chart, values}) and the files it mounted,
    # exactly as the workspace measured them.
    recipe: dict[str, Any]
    files: dict[str, str] = Field(default_factory=dict)
    # The config's hash as the workspace's AutoTune computed it.
    config_hash: str = Field(default="", max_length=80)
    workspace: str = Field(min_length=1, max_length=64)
    result_id: str = Field(default="", max_length=64)
    # The run behind the result, on the workspace's AutoTune: for the record.
    run_id: int | None = None
    # The track benchmark's hash the workspace was bound under.
    benchmark_hash: str = Field(default="", max_length=16)
    contributor: str = Field(default="", max_length=255)
    contest_api_token: str = Field(default="", max_length=512)


class Verdict(BaseModel):
    passed: bool
    rank: int | None = None
    ranking_metric: str = ""
    value: float | None = None
    # Why it does not rank, when it does not.
    unranked_reason: str = ""


class AgentSubmissionOut(BaseModel):
    id: int
    track: str
    # queued | running | measured | failed | aborted
    status: str
    queued_reason: str = ""
    queue_ahead: list[str] = Field(default_factory=list)
    failure_class: str = ""
    error: str = ""
    config_hash: str = ""
    source: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    verdict: Verdict | None = None
    links: dict[str, str] = Field(default_factory=dict)


async def _submission_out(session: AsyncSession, sub: BaselineSubmission) -> AgentSubmissionOut:
    track = await session.get(BaselineTrack, sub.track_id) if sub.track_id else None
    if track is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_submission", id=sub.id)
    queued = (await _queued_reasons(session, [sub])).get(sub.id, {})
    measurements = (await session.execute(
        select(BaselineMeasurement).where(BaselineMeasurement.track_id == track.id)
    )).scalars().all()
    rows = board.rank(list(measurements), **_rank_rules(track))
    mine = [r for r in rows if r["submission_id"] == sub.id]
    latest = max(mine, key=lambda r: r["measurement_id"]) if mine else None
    if latest is not None:
        warnings = list(latest["warnings"])
        verdict = Verdict(
            passed=bool(latest["passed"]), rank=latest["rank"],
            ranking_metric=track.ranking_metric or "", value=latest["value"],
            unranked_reason=latest["unranked_reason"] or "",
        )
    else:
        ref_id = (track.reference or {}).get("measurement_id")
        reference = next((m for m in measurements if m.id == ref_id), None)
        warnings = warnings_for(sub, benchmark_hash=track.benchmark_config_hash or "",
                                reference=reference)
        verdict = None
    return AgentSubmissionOut(
        id=sub.id, track=track.slug, status=sub.status,
        queued_reason=queued.get("queued_reason", ""),
        queue_ahead=list(queued.get("queue_ahead") or []),
        failure_class=sub.failure_class or "", error=sub.error or "",
        config_hash=sub.config_hash or "", source=dict(sub.source or {}),
        warnings=warnings, verdict=verdict,
        links={
            "self": f"/api/agent/v1/submissions/{sub.id}",
            "entry": f"/baseline-hub/{sub.id}",
            "track": f"/api/agent/v1/tracks/{track.slug}",
        },
    )


@router.post(
    "/tracks/{slug}/submissions",
    response_model=AgentSubmissionOut,
    status_code=status.HTTP_201_CREATED,
)
async def submit_result(
    slug: str,
    body: AgentSubmissionIn,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Enter a TuningAgent result in a track. Refused only for what the Hub
    cannot run (another engine, an unverified image, a retired track); a
    benchmark hash the track no longer accepts is a warning, not a refusal."""
    entry = TrackEntryCreate(
        name=body.name,
        notes=body.notes or f"Found by TuningAgent, workspace {body.workspace}.",
        recipe_text=json.dumps(body.recipe),
        recipe_source=f"TuningAgent {body.workspace} {body.result_id}".strip(),
        files=body.files,
        contributor=body.contributor,
        contest_api_token=body.contest_api_token,
    )
    source = {
        "kind": TUNING_AGENT,
        "workspace": body.workspace,
        "result_id": body.result_id,
        "run_id": body.run_id,
        "benchmark_hash": body.benchmark_hash,
        "config_hash": body.config_hash,
    }
    created = await enter_track(slug, entry, principal, session, source=source)
    sub = await session.get(BaselineSubmission, created.id)
    return await _submission_out(session, sub)


@router.get("/submissions/{submission_id}", response_model=AgentSubmissionOut)
async def submission(
    submission_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    sub = await session.get(BaselineSubmission, submission_id)
    if sub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no submission {submission_id}")
    return await _submission_out(session, sub)
