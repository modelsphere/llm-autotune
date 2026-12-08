"""The agent API's view of Baseline Hub tracks: /api/agent/v1/tracks.

A track is the set of runs a report compares: every submission on it that has
a run, with the run id a comparison needs (`submission:<id>` selects it too),
and the track's benchmark frozen on its most recent measured run.
"""

from datetime import datetime
from typing import Any, Literal

from app.plugin_api import (
    SCHEMA_VERSION,
    BenchmarkLLMBenchOut,
    BenchmarkPart,
    Principal,
    ResultsHeadline,
    RunBundle,
    benchmark_part,
    get_async_session,
    get_principal,
    launch_part,
    load_run,
    results_part,
)
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub import board
from autotune_hub.agent import run_id_for_submission, track_platform
from autotune_hub.api.tracks import _rank_rules
from autotune_hub.models import BaselineMeasurement, BaselineSubmission, BaselineTrack
from autotune_hub.pair import pair_of

router = APIRouter(prefix="/agent/v1", tags=["agent"])


class TrackRunRow(BaseModel):
    run_id: int
    submission_id: int | None = None
    name: str = ""
    version: int | None = None
    status: str
    engine: str = ""
    engine_version: str = ""
    image: str = ""
    cards: int = 0
    engine_args: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""
    submitted_by: str = ""
    supersedes_submission_id: int | None = None
    headline: ResultsHeadline = Field(default_factory=ResultsHeadline)
    passed: bool | None = None
    is_reference: bool = False
    finished_at: datetime | None = None
    links: dict[str, str] = Field(default_factory=dict)


class TrackSummary(BaseModel):
    slug: str
    name: str
    status: str
    model_name: str
    served_model_name: str
    precision: str = ""
    gpu_type: str
    benchmark_slug: str = ""
    ranking_metric: str = ""
    run_count: int = 0
    measured_count: int = 0
    links: dict[str, str] = Field(default_factory=dict)


class TrackDocument(BaseModel):
    kind: Literal["track"] = "track"
    schema_version: int = SCHEMA_VERSION
    slug: str
    name: str
    status: str
    model_name: str
    served_model_name: str
    model_path: str = ""
    precision: str = ""
    gpu_type: str
    notes: str = ""
    cookbook_url: str = ""
    benchmark: BenchmarkPart
    reference_run_id: int | None = None
    # The pair a report on this track compares, by the same rule the track
    # page's catalog export uses, so the export finds the report written.
    baseline_run_id: int | None = None
    optimized_run_id: int | None = None
    pair_why: str = ""
    runs: list[TrackRunRow] = Field(default_factory=list)
    links: dict[str, str] = Field(default_factory=dict)


def _error(code: int, error: str, **extra: Any) -> HTTPException:
    return HTTPException(code, {"error": error, "reasons": [], **extra})


async def _track_or_404(session: AsyncSession, slug: str) -> BaselineTrack:
    track = (
        await session.execute(select(BaselineTrack).where(BaselineTrack.slug == slug))
    ).scalar_one_or_none()
    if track is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_track", slug=slug)
    return track


@router.get("/tracks", response_model=list[TrackSummary])
async def list_tracks(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    tracks = (await session.execute(select(BaselineTrack))).scalars().all()
    counts = dict(
        (
            await session.execute(
                select(BaselineSubmission.track_id, func.count(BaselineSubmission.id))
                .where(BaselineSubmission.track_id.is_not(None))
                .group_by(BaselineSubmission.track_id)
            )
        ).all()
    )
    measured = dict(
        (
            await session.execute(
                select(BaselineMeasurement.track_id, func.count(BaselineMeasurement.id))
                .where(BaselineMeasurement.track_id.is_not(None))
                .group_by(BaselineMeasurement.track_id)
            )
        ).all()
    )
    return [
        TrackSummary(
            slug=t.slug, name=t.name, status=t.status, model_name=t.model_name,
            served_model_name=t.served_model_name, precision=t.precision or "",
            gpu_type=t.gpu_type, benchmark_slug=t.benchmark_slug or "",
            ranking_metric=t.ranking_metric or "",
            run_count=int(counts.get(t.id, 0)), measured_count=int(measured.get(t.id, 0)),
            links={"self": f"/api/agent/v1/tracks/{t.slug}"},
        )
        for t in sorted(tracks, key=lambda t: t.name.lower())
    ]


@router.get("/tracks/{slug}", response_model=TrackDocument)
async def track_document(
    slug: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The track's benchmark (frozen on its most recent measured run) and one
    row per submission that has a run, with the run id a comparison needs."""
    track = await _track_or_404(session, slug)
    submissions = (
        await session.execute(
            select(BaselineSubmission)
            .where(BaselineSubmission.track_id == track.id)
            .order_by(BaselineSubmission.id)
        )
    ).scalars().all()
    reference_measurement = (track.reference or {}).get("measurement_id")
    reference_run_id: int | None = None
    rows: list[TrackRunRow] = []
    latest_measured: RunBundle | None = None
    for sub in submissions:
        run_id = await session.run_sync(lambda sync, sid=sub.id: run_id_for_submission(sync, sid))
        if run_id is None:
            continue
        b = await load_run(session, run_id)
        if b is None:
            continue
        launch = launch_part(b)
        results = results_part(b)
        measurement = (
            await session.execute(
                select(BaselineMeasurement)
                .where(BaselineMeasurement.run_id == run_id)
                .order_by(BaselineMeasurement.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        is_reference = bool(measurement is not None and reference_measurement == measurement.id)
        if is_reference:
            reference_run_id = run_id
        if results.status == "measured" and (
            latest_measured is None or run_id > latest_measured.run.id
        ):
            latest_measured = b
        rows.append(
            TrackRunRow(
                run_id=run_id,
                submission_id=sub.id,
                name=sub.name,
                version=sub.version,
                status=results.status,
                engine=launch.config.engine,
                engine_version=(b.run.env_snapshot or {}).get("engine_version", "")
                or (measurement.engine_version if measurement else ""),
                image=launch.config.image,
                cards=launch.cards,
                engine_args=launch.config.engine_args,
                notes=sub.notes or "",
                submitted_by=sub.created_by_name or "",
                supersedes_submission_id=sub.supersedes_id,
                headline=results.headline,
                passed=results.passed,
                is_reference=is_reference,
                finished_at=b.run.finished_at,
                links={"run": f"/api/agent/v1/runs/{run_id}"},
            )
        )
    if latest_measured is not None:
        benchmark = benchmark_part(latest_measured).model_copy(update={"run_id": None})
    else:
        benchmark = BenchmarkPart(
            llmbench=BenchmarkLLMBenchOut(
                slug=track.benchmark_slug or "", benchmark_id=track.benchmark_id,
                config_hash_recorded=track.benchmark_config_hash or "",
            ),
            platform=track_platform(track),
        )
    measurements = (
        await session.execute(
            select(BaselineMeasurement)
            .where(BaselineMeasurement.track_id == track.id)
            .order_by(BaselineMeasurement.id)
        )
    ).scalars().all()
    pair = pair_of(board.rank(list(measurements), **_rank_rules(track)),
                   track.ranking_metric or "")
    return TrackDocument(
        baseline_run_id=pair["baseline_run_id"], optimized_run_id=pair["optimized_run_id"],
        pair_why=f"baseline: {pair['baseline_why']}; optimized: {pair['optimized_why']}",
        slug=track.slug, name=track.name, status=track.status,
        model_name=track.model_name, served_model_name=track.served_model_name,
        model_path=track.model_path or "", precision=track.precision or "",
        gpu_type=track.gpu_type, notes=track.notes or "", cookbook_url=track.cookbook_url or "",
        benchmark=benchmark, reference_run_id=reference_run_id, runs=rows,
        links={
            "self": f"/api/agent/v1/tracks/{track.slug}",
            "hub": f"/api/baseline-hub/tracks/{track.slug}",
        },
    )
