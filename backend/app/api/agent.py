"""Agent API: what an LLM reads to write a performance report.

Read models over rows the platform already keeps (see docs/api/agent-api.md),
plus one table of saved reports. Nouns and ids only; the one write is saving a
report. Everything else the agent may want is a link away.
"""

from __future__ import annotations

import base64
import binascii
import os
from collections import deque
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import plugins
from app.agent import blocks as report_blocks
from app.agent import comparison as cmp
from app.agent import export as report_export
from app.agent import markdown as md
from app.agent.loader import RunBundle, load_run
from app.agent.parts import (
    benchmark_part,
    environment_part,
    launch_part,
    links_for,
    results_part,
)
from app.core.auth import Principal, get_principal
from app.core.config import get_settings
from app.db.base import get_async_session
from app.db.models import AgentReport, Campaign, Run
from app.schemas.agent import (
    SCHEMA_VERSION,
    BenchmarkPart,
    BestOut,
    ComparisonDocument,
    EnvironmentPart,
    LaunchPart,
    ReportBlock,
    ReportCreate,
    ReportDetailOut,
    ReportOut,
    ReportTranslation,
    ResultsPart,
    RunDocument,
    RunGroup,
    ScenarioLabel,
)


def _enabled() -> None:
    """Off unless AUTOTUNE_AGENT_API_ENABLED: the report pages and their read
    models have not been proven on tuning campaigns yet."""
    if not get_settings().agent_api_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The agent API is not enabled.")


router = APIRouter(prefix="/agent/v1", tags=["agent"], dependencies=[Depends(_enabled)])

_MAX_ASSET_BYTES = 8 * 1024 * 1024  # all assets of one report, decoded


def _error(code: int, error: str, reasons: list[dict[str, Any]] | None = None, **extra: Any):
    return HTTPException(code, {"error": error, "reasons": reasons or [], **extra})


async def _bundle_or_404(session: AsyncSession, run_id: int) -> RunBundle:
    bundle = await load_run(session, run_id)
    if bundle is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_run", run_id=run_id)
    return bundle


# -- runs ------------------------------------------------------------------------


@router.get("/runs/{run_id}", response_model=RunDocument)
async def run_document(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Everything about one run: the five parts, unchanged, under their own keys."""
    b = await _bundle_or_404(session, run_id)
    return RunDocument(
        run_id=run_id,
        launch=launch_part(b),
        environment=environment_part(b),
        benchmark=benchmark_part(b),
        results=results_part(b),
        group=b.overlay.group if b.overlay is not None else None,
        links=links_for(run_id),
    )


@router.get("/runs/{run_id}/launch", response_model=LaunchPart)
async def run_launch(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return launch_part(await _bundle_or_404(session, run_id))


@router.get("/runs/{run_id}/environment", response_model=EnvironmentPart)
async def run_environment(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return environment_part(await _bundle_or_404(session, run_id))


@router.get("/runs/{run_id}/benchmark", response_model=BenchmarkPart)
async def run_benchmark(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return benchmark_part(await _bundle_or_404(session, run_id))


@router.get("/runs/{run_id}/results", response_model=ResultsPart)
async def run_results(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Measured, failed, running or queued — a failed run still answers, with
    its failure block, because failed attempts belong in a report."""
    b = await _bundle_or_404(session, run_id)
    part = results_part(b)
    if part.status in ("running", "queued"):
        raise _error(
            status.HTTP_409_CONFLICT, "run_not_finished",
            run_id=run_id, run_status=b.run.status, results_status=part.status,
            wait=True,
        )
    return part


@router.get("/runs/{run_id}/results/raw")
async def run_results_raw(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The LLMBench submission payload exactly as harvested."""
    b = await _bundle_or_404(session, run_id)
    if b.result is None:
        raise _error(
            status.HTTP_409_CONFLICT, "run_not_finished", run_id=run_id, run_status=b.run.status
        )
    return b.result.raw or {}


@router.get("/runs/{run_id}/log", response_class=PlainTextResponse)
async def run_log(
    run_id: int,
    tail: int = Query(default=200, ge=1, le=5000),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    run = await session.get(Run, run_id)
    if run is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_run", run_id=run_id)
    if run.log_path and os.path.exists(run.log_path):
        with open(run.log_path, encoding="utf-8", errors="replace") as f:
            return "".join(deque(f, maxlen=tail))
    if run.log_tail:  # the file is on the worker's disk; its end is in the row
        return "".join(deque(run.log_tail.splitlines(keepends=True), maxlen=tail))
    return "(no captured log for this run)"


# -- campaigns ---------------------------------------------------------------


async def _campaign_or_404(session: AsyncSession, campaign_id: int) -> Campaign:
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_campaign", campaign_id=campaign_id)
    return campaign


# -- comparison ------------------------------------------------------------------


async def _resolve(session: AsyncSession, selector: str) -> int:
    """A run id. Its own function because a comparison names runs as text in a
    query string, and a bad name should be one clear 422 rather than a parse
    error somewhere deeper. A selector that is not a number may still be one
    an enabled plugin knows (Plugin.run_selector)."""
    token = selector.strip()
    if token.isdigit():
        return int(token)
    try:
        run_id = await session.run_sync(lambda sync: plugins.resolve_run_selector(sync, token))
    except plugins.SelectorRefused as exc:
        raise _error(exc.status, exc.code, selector=selector, detail=exc.detail) from exc
    if run_id is None:
        raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "bad_selector", selector=selector)
    return run_id


async def _load_comparison(
    session: AsyncSession, baseline: str, attempts: str, *, force: bool, series_metrics: str
) -> ComparisonDocument:
    base_id = await _resolve(session, baseline)
    attempt_ids = [await _resolve(session, s) for s in attempts.split(",") if s.strip()]
    if not attempt_ids:
        raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "no_attempts")
    if base_id in attempt_ids:
        raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "baseline_is_an_attempt", run_id=base_id)
    base = await _bundle_or_404(session, base_id)
    others = [await _bundle_or_404(session, rid) for rid in attempt_ids]
    metrics = tuple(m.strip() for m in series_metrics.split(",") if m.strip())
    doc = cmp.finalized_comparison(
        base, others, series_metrics=metrics or cmp.DEFAULT_SERIES_METRICS,
    )
    if not doc.comparable and not force:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "not_comparable",
            [r.model_dump() for r in doc.reasons],
        )
    doc.snapshot_digest = cmp.comparison_digest(doc)
    return doc


@router.get("/comparison", response_model=ComparisonDocument)
async def comparison(
    baseline: str = Query(..., description="run id"),
    attempts: str = Query(
        ..., description="comma-separated run ids, in ablation order"
    ),
    format: str = Query(default="json", pattern="^(json|markdown)$"),
    force: bool = Query(default=False, description="return the document even when not comparable"),
    series_metrics: str = Query(
        default="", description="per-level metrics to chart; default set when empty"
    ),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The report's data: one baseline, the chosen attempts, nothing else.
    Submissions not named here do not appear anywhere in the document."""
    doc = await _load_comparison(
        session, baseline, attempts, force=force, series_metrics=series_metrics
    )
    if format == "markdown":
        doc.rendered = md.render(doc)
    return doc


# -- reports ------------------------------------------------------------------


def _campaign_of(doc: ComparisonDocument) -> int | None:
    """The campaign a report is filed under: the one every run in the
    comparison came from. None when they span campaigns, which is allowed —
    the filter is a convenience, not a constraint on what may be compared."""
    ids = {doc.baseline.launch.origin.campaign_id} | {
        a.launch.origin.campaign_id for a in doc.attempts
    }
    ids.discard(None)
    return next(iter(ids)) if len(ids) == 1 else None


def _group_of(r: AgentReport) -> RunGroup | None:
    raw = (r.comparison or {}).get("group")
    return RunGroup.model_validate(raw) if isinstance(raw, dict) else None


def _report_out(r: AgentReport) -> ReportOut:
    return ReportOut(
        group=_group_of(r),
        id=r.id, title=r.title, baseline_run_id=r.baseline_run_id,
        attempt_run_ids=list(r.attempt_run_ids or []), campaign_id=r.campaign_id,
        comparable=r.comparable, generator=dict(r.generator or {}),
        created_by_name=r.created_by_name or "", created_at=r.created_at,
        asset_names=[a.get("name", "") for a in (r.assets or []) if isinstance(a, dict)],
        url=f"/reports/{r.id}",
        lang=r.lang or "en",
        translation_of=r.translation_of,
        labels=list(r.labels or []),
        scenario_labels={
            k: ScenarioLabel(**v) if isinstance(v, dict) else ScenarioLabel(name=str(v))
            for k, v in (r.scenario_labels or {}).items()
        },
    )


async def _translations(session: AsyncSession, r: AgentReport) -> list[AgentReport]:
    """Every language of this report, itself included, first language first."""
    root = r.translation_of or r.id
    rows = (await session.execute(
        select(AgentReport)
        .where((AgentReport.id == root) | (AgentReport.translation_of == root))
        .order_by(AgentReport.id)
    )).scalars().all()
    return list(rows) or [r]


def _detail(r: AgentReport, translations: list[AgentReport]) -> ReportDetailOut:
    return ReportDetailOut(
        **_report_out(r).model_dump(),
        markdown=r.markdown,
        comparison=r.comparison or {},
        translations=[
            ReportTranslation(id=x.id, lang=x.lang or "en", title=x.title) for x in translations
        ],
    )


async def _current_report_input(
    session: AsyncSession, baseline: int, attempts: list[int],
) -> tuple[ComparisonDocument | None, int | None]:
    """Saved reports outlive their source runs. Only a missing run is archival."""
    try:
        doc = await _load_comparison(
            session, str(baseline), ",".join(map(str, attempts)), force=True, series_metrics="",
        )
    except HTTPException as exc:
        detail = exc.detail
        if (exc.status_code == 404 and isinstance(detail, dict)
                and detail.get("error") == "no_such_run"):
            return None, detail["run_id"]
        raise
    return doc, None


@router.get("/reports", response_model=list[ReportOut])
async def list_reports(
    campaign_id: int | None = Query(default=None),
    current_baseline: int | None = Query(default=None, ge=1),
    current_attempt: int | None = Query(default=None, ge=1),
    group: str = Query(
        default="", description="only reports whose runs belong to this group (its slug)"
    ),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    stmt = select(AgentReport).order_by(AgentReport.id.desc())
    if campaign_id is not None:
        stmt = stmt.where(AgentReport.campaign_id == campaign_id)
    if (current_baseline is None) != (current_attempt is None):
        raise _error(422, "both_comparison_runs_required")
    if current_baseline is not None:
        stmt = stmt.where(AgentReport.baseline_run_id == current_baseline)
    rows = (await session.execute(stmt)).scalars().all()
    if current_baseline is not None and current_attempt is not None:
        rows = [r for r in rows if r.comparable and r.attempt_run_ids == [current_attempt]]
        if rows:
            doc, _missing = await _current_report_input(
                session, current_baseline, [current_attempt]
            )
            if doc is None or not doc.comparable:
                return []
            rows = [
                r for r in rows if cmp.matches_snapshot(r.comparison or {}, doc.snapshot_digest)
            ]
    reports = [_report_out(r) for r in rows]
    if group:
        reports = [r for r in reports if r.group is not None and r.group.slug == group]
    return reports


@router.post("/reports", response_model=ReportDetailOut, status_code=status.HTTP_201_CREATED)
async def create_report(
    body: ReportCreate,
    dry_run: bool = Query(
        default=False, description="check the report (blocks, labels, translation) and save nothing"
    ),
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Save a report with the comparison it was written from, frozen.

    Its chart/table/command blocks must all resolve against that comparison
    (`GET /report-blocks` lists them); `dry_run=true` runs every check and
    saves nothing."""
    if body.comparable and body.comparison_reasons:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "unexpected_comparison_reasons",
            detail="comparison_reasons requires comparable=false",
        )
    total = 0
    assets: list[dict[str, Any]] = []
    names: set[str] = set()
    for asset in body.assets:
        try:
            decoded = base64.b64decode(asset.data_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise _error(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "bad_asset", name=asset.name
            ) from exc
        total += len(decoded)
        if total > _MAX_ASSET_BYTES:
            raise _error(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "assets_too_large", limit=_MAX_ASSET_BYTES
            )
        if asset.name in names:
            raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "duplicate_asset", name=asset.name)
        names.add(asset.name)
        assets.append({
            "name": asset.name, "content_type": asset.content_type,
            "data_base64": asset.data_base64,
        })
    doc = await _load_comparison(
        session,
        str(body.baseline_run_id),
        ",".join(str(i) for i in body.attempt_run_ids),
        force=True,
        series_metrics="",
    )
    if body.comparison_digest is not None and (
        body.comparison_digest != doc.snapshot_digest or body.comparable != doc.comparable
        or (body.comparison_reasons and body.comparison_reasons != doc.reasons)
    ):
        raise _error(
            status.HTTP_409_CONFLICT, "comparison_snapshot_changed",
            detail="Reload the comparison and regenerate the report from the new snapshot.",
        )
    if not doc.comparable and body.comparable:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "not_comparable",
            [r.model_dump() for r in doc.reasons],
            detail=(
                "save with comparable=false to record a report over runs the platform "
                "would not compare"
            ),
        )
    if not body.comparable and body.comparison_digest is None:
        doc.comparable = False
        doc.best = BestOut()
        for reason in body.comparison_reasons:
            if reason not in doc.reasons:
                doc.reasons.append(reason)
        doc.snapshot_digest = cmp.comparison_digest(doc)
    bad_blocks = report_blocks.problems(body.markdown, doc)
    if bad_blocks:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "bad_blocks", bad_blocks,
            detail="GET /api/agent/v1/report-blocks lists the blocks this comparison can draw",
        )
    if body.labels and len(body.labels) != 1 + len(body.attempt_run_ids):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "bad_labels",
            detail=f"labels needs {1 + len(body.attempt_run_ids)} names, baseline first",
        )
    keys = {s.key for s in doc.baseline.results.scenarios}
    unknown = sorted(set(body.scenario_labels) - keys)
    if unknown:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "bad_scenario_labels", unknown,
            detail=f"no such scenario: {', '.join(unknown)}; have {', '.join(sorted(keys))}",
        )
    translation_of = None
    if body.translation_of is not None:
        original = await session.get(AgentReport, body.translation_of)
        if original is None:
            raise _error(status.HTTP_404_NOT_FOUND, "no_such_report",
                         report_id=body.translation_of)
        if (original.baseline_run_id, list(original.attempt_run_ids or [])) != (
                body.baseline_run_id, list(body.attempt_run_ids)):
            raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "translation_runs_differ",
                         detail="a translation is written from the same runs as its original")
        translation_of = original.translation_of or original.id
        taken = {x.lang for x in await _translations(session, original)}
        if body.lang in taken:
            raise _error(status.HTTP_409_CONFLICT, "language_exists", lang=body.lang,
                         report_id=translation_of)
    if dry_run:
        return JSONResponse({"ok": True, "blocks": len(report_blocks.parse(body.markdown)),
                             "comparable": doc.comparable})
    report = AgentReport(
        title=body.title,
        lang=body.lang,
        translation_of=translation_of,
        labels=list(body.labels),
        scenario_labels={k: v.model_dump() for k, v in body.scenario_labels.items()},
        baseline_run_id=body.baseline_run_id,
        attempt_run_ids=list(body.attempt_run_ids),
        campaign_id=_campaign_of(doc),
        comparable=doc.comparable,
        markdown=body.markdown,
        comparison=doc.model_dump(mode="json"),
        assets=assets,
        generator=dict(body.generator or {}),
        created_by=principal.user.id,
        created_by_name=principal.actor,
    )
    session.add(report)
    await session.commit()
    await session.refresh(report)
    return _detail(report, await _translations(session, report))


@router.get("/reports/{report_id}", response_model=ReportDetailOut)
async def get_report(
    report_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    report = await session.get(AgentReport, report_id)
    if report is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_report", report_id=report_id)
    return _detail(report, await _translations(session, report))


@router.get("/reports/{report_id}/compatibility")
async def report_compatibility(
    report_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Explicit comparison with live rules, separate from reading the archived document."""
    report = await session.get(AgentReport, report_id)
    if report is None:
        raise _error(404, "no_such_report", report_id=report_id)
    doc, missing = await _current_report_input(
        session, report.baseline_run_id, report.attempt_run_ids,
    )
    saved = report.comparison or {}
    origin = ((saved.get("baseline") or {}).get("launch") or {}).get("origin") or {}
    before = (origin.get("extensions") or {}).get("track_evaluation") or {}
    now = (doc.baseline.launch.origin.extensions.get("track_evaluation") or {}) if doc else {}
    group = doc.group if doc else _group_of(report)
    return {
        "baseline_run_id": report.baseline_run_id,
        "attempt_run_ids": report.attempt_run_ids,
        "track_slug": group.slug if group and group.kind == "track" else None,
        "missing_run_id": missing,
        "matches": bool(report.comparable and doc and doc.comparable
                        and cmp.matches_snapshot(saved, doc.snapshot_digest)),
        "saved_revision": before.get("scoring_revision"),
        "current_revision": now.get("scoring_revision"),
        "saved_reference": before.get("reference_measurement_id"),
        "current_reference": now.get("reference_measurement_id"),
    }


@router.get("/reports/{report_id}/export.html", response_class=HTMLResponse)
async def export_report(
    report_id: int,
    download: bool = Query(default=False, description="serve as an attachment"),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The report as ONE self-contained HTML file: every language it exists
    in (with a switch), its frozen comparison, its assets inlined, and the
    renderer itself — no request leaves the page. Publishable as-is."""
    report = await session.get(AgentReport, report_id)
    if report is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_report", report_id=report_id)
    try:
        html = report_export.render_html(report, await _translations(session, report))
    except report_export.RendererMissing as exc:
        raise _error(status.HTTP_503_SERVICE_UNAVAILABLE, "renderer_not_built",
                     detail=str(exc)) from exc
    headers = {}
    if download:
        headers["Content-Disposition"] = (
            f'attachment; filename="{report_export.filename(report)}"'
        )
    return HTMLResponse(html, headers=headers)


@router.get("/reports/{report_id}/bundle.zip")
async def download_report_bundle(
    report_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The report's source as a zip — every language's markdown, the frozen
    comparison its blocks are drawn from, its assets, a manifest and a README —
    plus the renderer and the rendered page, so anyone can render it again."""
    report = await session.get(AgentReport, report_id)
    if report is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_report", report_id=report_id)
    data = report_export.render_zip(report, await _translations(session, report))
    return Response(data, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{report_export.bundle_name(report)}.zip"',
    })


@router.get("/report-blocks", response_model=list[ReportBlock])
async def list_report_blocks(
    baseline: str = Query(..., description="run id"),
    attempts: str = Query(..., description="comma-separated, in ablation order"),
    force: bool = Query(default=False),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Every chart/table/command block a report over these runs can carry,
    each with the markdown to paste."""
    doc = await _load_comparison(session, baseline, attempts, force=force, series_metrics="")
    return report_blocks.available(doc)


@router.get("/reports/{report_id}/assets/{name}")
async def get_report_asset(
    report_id: int,
    name: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    report = await session.get(AgentReport, report_id)
    if report is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_report", report_id=report_id)
    asset = next(
        (a for a in (report.assets or []) if isinstance(a, dict) and a.get("name") == name), None
    )
    if asset is None:
        raise _error(status.HTTP_404_NOT_FOUND, "no_such_asset", name=name)
    return Response(
        content=base64.b64decode(asset.get("data_base64", "")),
        media_type=asset.get("content_type") or "application/octet-stream",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/")
async def index(_: Principal = Depends(get_principal)):
    """Entry point: where everything else is."""
    return {
        "kind": "agent_api",
        "schema_version": SCHEMA_VERSION,
        "docs": "/api/docs",
        "contract": "docs/api/agent-api.md",
        # Retain v1 discovery keys for old clients. These paths are retired on
        # Workspace installations. Select reports directly by run ID.
        "legacy_links": ["campaigns", "campaign"],
        "links": {
            "campaigns": "/api/agent/v1/campaigns",
            "campaign": "/api/agent/v1/campaigns/{campaign_id}",
            "run": "/api/agent/v1/runs/{run_id}",
            "comparison": "/api/agent/v1/comparison?baseline={run}&attempts={run},{run}",
            "comparison_markdown": (
                "/api/agent/v1/comparison?baseline={run}&attempts={run}&format=markdown"
            ),
            "reports": "/api/agent/v1/reports",
            "report_blocks": "/api/agent/v1/report-blocks?baseline={run}&attempts={run}",
            "report_export": "/api/agent/v1/reports/{id}/export.html",
            "report_bundle": "/api/agent/v1/reports/{id}/bundle.zip",
        },
    }
