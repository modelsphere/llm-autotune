"""model-catalog export: measured runs as `catalog.swiss/v2` variant files.

Pick the runs to publish (a campaign's baseline and its winner, or any runs
with a benchmark result), get back one variant file per run, the model's
metadata.yaml (new, or the published one with this tuning result added), the
perf report and, for runs a plugin groups into tracks, the CI routing file.
Nothing is written or pushed: `preview` returns the text, `archive` the same
files as a zip laid out as the catalog is, and publishing is a pull request
someone opens against model-catalog. The builder lives in
app/control/catalog_export; this module turns run ids into LaunchConfigs and
evidence, and reads what the catalog already publishes.
"""

from __future__ import annotations

import io
import re
import zipfile

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import plugins
from app.agent import comparison as cmp
from app.agent import export as report_export
from app.agent.loader import load_run
from app.agent.parts import benchmark_part, highest_slo_concurrency, ranking_objective_of
from app.agent.publish import publishable
from app.control.catalog_export import (
    CatalogExport,
    CatalogFile,
    CatalogOptions,
    VariantSource,
    build_catalog_entry,
    rewrite_origin_urls,
    slug,
    split_image,
)
from app.control.catalog_export.catalog_index import (
    RevisionNotConfirmed,
    confirm_revision,
    lookup,
)
from app.control.catalog_export.publish import publish
from app.control.catalog_export.validation import validation_file
from app.control.launch_config import LaunchConfig
from app.control.recipe import Recipe
from app.control.recipe.campaign import run_recipe
from app.core import platform_settings
from app.core.auth import Principal, get_principal
from app.datasets.pinning import dataset_of
from app.db.base import get_async_session
from app.db.models import (
    AgentReport,
    Campaign,
    Candidate,
    CatalogEnvCategory,
    Event,
    Machine,
    Policy,
    RecipeOutput,
    Result,
    Run,
    RunStatus,
    User,
    is_baseline_candidate,
)
from app.hardware import normalize_gpu_type
from app.objective import direction, target_metric
from app.schemas.agent import ComparisonDocument
from app.schemas.catalog_export import (
    CatalogExportOut,
    CatalogExportRequest,
    CatalogPublishOut,
    CatalogPublishRequest,
    CatalogVariantIn,
    EnvCategoryIn,
    EnvCategoryOut,
    RecipeOutputIn,
    RecipeOutputOut,
)

router = APIRouter(prefix="/catalog-export", tags=["catalog-export"])

_LOADING = {RunStatus.LAUNCHING.value, RunStatus.WAITING_READY.value}
_LOADED = {RunStatus.HEALTH_CHECK.value, RunStatus.BENCHING.value, RunStatus.SERVING.value}


async def _load_seconds(session: AsyncSession, run_id: int) -> float | None:
    """Launch to healthy for one run, from its transition events: what the
    catalog's startup budget is sized against."""
    events = (
        (
            await session.execute(
                select(Event)
                .where(Event.run_id == run_id, Event.kind == "run_transition")
                .order_by(Event.id)
            )
        )
        .scalars()
        .all()
    )
    start = next((e.ts for e in events if (e.payload or {}).get("to") in _LOADING), None)
    ready = next((e.ts for e in events if (e.payload or {}).get("to") in _LOADED), None)
    if start is None or ready is None or ready <= start:
        return None
    return (ready - start).total_seconds()


def _digest_of(snapshot: dict | None, image: str) -> str:
    """The manifest digest the run pulled, when the snapshot has one for THIS
    image's repository (`repo@sha256:...` from RepoDigests)."""
    ref = str((snapshot or {}).get("image_digest") or "")
    repo, _, digest = ref.partition("@")
    return digest if digest and repo == split_image(image)[0] else ""


async def _latest_result(session: AsyncSession, run_id: int) -> Result | None:
    return (
        (
            await session.execute(
                select(Result)
                .where(Result.run_id == run_id, Result.source == "llmbench")
                .order_by(Result.id.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def _card_type(session: AsyncSession, run: Run) -> str:
    snap = run.env_snapshot or {}
    card = snap.get("card_type") or snap.get("machine_gpu_type") or ""
    if not card and run.machine_id:
        machine = await session.get(Machine, run.machine_id)
        card = machine.gpu_type if machine is not None else ""
    return normalize_gpu_type(card or "")


_RECIPE_HASH = re.compile(r"autotune\.modelsphere\.dev/recipe-hash:\s*'?(sha256:[0-9a-f]{64})")


def _launched_recipe(campaign: Campaign, candidate: Candidate, run: Run) -> Recipe | None:
    """The recipe this run launched, when it launched one: a recipe campaign's,
    or any run that went out as an LLMService. Refused (409) when it is no
    longer the recipe the run measured, so a publish is always the measured
    document."""
    launched = _RECIPE_HASH.search(run.launch_command or "")
    if not campaign.recipe and launched is None:
        return None  # a deprecated driver's run: its config is converted
    recipe = run_recipe(campaign, dict(candidate.config or {}), run.image or "")
    if launched is not None and launched.group(1) != recipe.hash():
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"run {run.id} measured recipe {launched.group(1)[:19]}..., and this campaign's recipe "
            "has changed since; publish a run of the current one",
        )
    return recipe


async def _run_of_config(session: AsyncSession, item: CatalogVariantIn) -> int:
    """The run whose measurement publishes a config: its newest feasible one
    (any newest one when none is feasible), on the given benchmark if any."""
    query = select(Result).where(
        Result.config_id == item.config_id, Result.method == "llmbench"
    )
    if item.benchmark_hash:
        query = query.where(Result.benchmark_hash == item.benchmark_hash)
    result = (
        await session.execute(query.order_by(Result.feasible.desc(), Result.id.desc()).limit(1))
    ).scalar_one_or_none()
    if result is None:
        on = f" on benchmark {item.benchmark_hash}" if item.benchmark_hash else ""
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"config {item.config_id} has no measurement{on}; nothing to publish it with",
        )
    return result.run_id


def _job_source(session, run: Run, item: CatalogVariantIn) -> tuple[VariantSource, str] | None:
    """A run a workspace job made: the job's config is the recipe it launched
    (with the served name it launched under), the workspace's target says what
    was measured. None for a run no job made."""
    from app.control.orchestrator.jobs import plan_for
    from app.db.models import Job, Workspace
    from app.workspaces import core

    job = session.get(Job, run.job_id) if run.job_id else None
    if job is None:
        return None
    config = job.config
    if config.files:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"config {config.id} mounts files into its engine ({', '.join(sorted(config.files))}); "
            "publishing a configuration with files is not supported yet",
        )
    result = session.scalars(select(Result).where(Result.run_id == run.id)
                             .order_by(Result.id.desc()).limit(1)).first()
    if result is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"run {run.id} has no benchmark result; nothing was measured")
    plan = plan_for(job)
    recipe = Recipe.model_validate(plan.recipe)
    ws = session.get(Workspace, job.workspace_id) if job.workspace_id else None
    doc = core.target_document(session, ws) if ws is not None and ws.target_id else {}
    overlay = None
    if ws is not None:
        # A workspace's job: its target says what was measured, and the
        # workspace (its start, its agent) where the config came from.
        objective = doc.get("objective") or {}
        metric = str(objective.get("metric") or "")
        value = core._reader(job, result).get(metric) if metric else None
        start = str((ws.search or {}).get("start")) == str(config.id)
        agent = ws.agent or {}
        made = {"tool": "manual"} if start else {
            "tool": "autotune", "by": job.created_by or "",
            **({"policy": f"{agent['kind']}@{agent.get('version') or '0'}".lower()}
               if agent.get("kind") else {})}
    else:
        # Any other job (a Hub entry, a one-off measurement): what the plugin
        # that started it judges it by, as for a campaign's run; the
        # comparison with the baseline fills the rest (_attach_comparison).
        from app import plugins

        overlay = plugins.run_overlay(session, run, None)
        metric = str(overlay.ranking_metric or "") if overlay is not None else ""
        objective = {**((overlay.platform.objective or {}) if overlay is not None
                        and overlay.platform is not None else {}),
                     **({"target_metric": metric} if metric else {})}
        value = overlay.ranking_value if overlay is not None else None
        if value is None:
            value = result.objective_value
        if value is None and metric:
            value = (result.metrics or {}).get(metric)
        objective = {"metric": metric, "direction": direction(objective) if objective
                     else "maximize"}
        made = _made_by_plugin(overlay) or {"tool": "manual"}
    card = normalize_gpu_type(config.gpu_type or doc.get("card_type") or "")
    source = VariantSource(
        recipe=recipe,
        config=LaunchConfig.from_recipe(recipe, model_path=job.model_path or "",
                                        served_model_name=plan.served_model_name, gpu_type=card),
        role=item.role,
        label=item.label or (f"workspace {ws.id} config {config.id}" if ws is not None
                             else f"config {config.id}"),
        nodes=item.nodes or 1,
        evidence={
            "metric": metric,
            "value": value if isinstance(value, (int, float)) else None,
            "benchmark": job.benchmark_slug,
            "dataset_build": (dataset_of(result.metrics or {}) or ("", ""))[0],
            "feasible": result.feasible,
            "direction": objective.get("direction") or "maximize",
        },
        image_digest=_digest_of(run.env_snapshot, run.image or recipe.image),
        origin={"kind": "workspace_job" if ws is not None else "job",
                "workspace_id": ws.id if ws is not None else None,
                "job_id": job.id, "run_id": run.id},
        id=item.id,
        description=item.description,
        gpu_product=list(item.gpu_product),
        image_tag=item.image_tag.strip(),
        published_as=item.published_as.strip(),
    )
    if ws is not None and made.get("tool") == "autotune":
        ui = _platform().get("platform")
        if ui:
            made["url"] = f"{ui}/workspaces/{ws.id}"
    source.made = {k: v for k, v in {**made, **_platform()}.items() if v}
    group = overlay.group if overlay is not None else None
    if group is not None and group.kind == "track" and group.slug:
        source.origin["track_slug"] = group.slug
    return source, plan.served_model_name


async def _from_run(session: AsyncSession, item: CatalogVariantIn) -> tuple[VariantSource, str]:
    run = await session.get(Run, item.run_id)
    if run is not None and getattr(run, "job_id", None):
        found = await session.run_sync(lambda s: _job_source(s, s.get(Run, run.id), item))
        if found is not None:
            found[0].load_seconds = await _load_seconds(session, run.id)
            if found[0].origin.get("track_slug"):
                # A Hub entry's run: its route limit from its sweeps, as for a
                # campaign's run of a track.
                found[0].highest_slo_concurrency = highest_slo_concurrency(
                    await load_run(session, run.id))
            return found
    campaign = await session.get(Campaign, run.campaign_id) if run is not None else None
    candidate = await session.get(Candidate, run.candidate_id) if run is not None else None
    if run is None or campaign is None or candidate is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no run {item.run_id} on record")
    if run.files:
        # The catalog has no place for files mounted into the engine yet, and a
        # variant without them is not the configuration that was measured.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"run {run.id} mounted files into its engine ({', '.join(sorted(run.files))}); "
            "publishing a configuration with files is not supported yet",
        )
    result = await _latest_result(session, run.id)
    if result is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"run {run.id} has no benchmark result; nothing was measured"
        )
    metric = target_metric(campaign.objective or {})
    value = result.objective_value
    if value is None:
        value = (result.metrics or {}).get(metric)
    recipe = _launched_recipe(campaign, candidate, run)
    source = VariantSource(
        recipe=recipe,
        config=LaunchConfig.from_campaign(
            campaign, dict(candidate.config or {}), gpu_type=await _card_type(session, run)
        ).model_copy(update={"image": run.image} if run.image else {}),
        role=item.role,
        label=item.label or f"{campaign.name} run {run.id}",
        nodes=item.nodes or 1,
        evidence={
            "metric": metric,
            "value": value,
            "benchmark": campaign.benchmark_slug,
            # How this result is comparable to others: the replayed build.
            "dataset_build": (dataset_of(result.metrics or {}) or ("", ""))[0],
            "feasible": result.feasible,
            "direction": direction(campaign.objective or {}),
        },
        load_seconds=await _load_seconds(session, run.id),
        image_digest=_digest_of(run.env_snapshot, run.image or campaign.image),
        origin={"kind": "campaign_run", "campaign_id": campaign.id, "run_id": run.id},
        id=item.id,
        description=item.description,
        gpu_product=list(item.gpu_product),
        image_tag=item.image_tag.strip(),
        published_as=item.published_as.strip(),
    )
    # Reuse the existing plugin overlay: the public platform never imports hub tables.
    bundle = await load_run(session, run.id)
    group = bundle.overlay.group if bundle and bundle.overlay else None
    if group is not None and group.kind == "track" and group.slug:
        source.origin["track_slug"] = group.slug
        source.highest_slo_concurrency = highest_slo_concurrency(bundle)
    source.made = await _made(session, campaign, candidate, bundle.overlay if bundle else None)
    source.made.update(_platform())
    return source, campaign.served_model_name


def _made_by_plugin(overlay) -> dict:
    """Where a run's config came from, as the plugin that launched it says
    (its overlay's catalog_tool, submitted_by and page_path); {} when none did."""
    from app.core.config import get_settings

    extra = dict(overlay.origin or {}) if overlay is not None else {}
    if not extra.get("catalog_tool"):
        return {}
    ui = get_settings().public_ui_url.rstrip("/")
    made = {"tool": str(extra["catalog_tool"]), "by": str(extra.get("submitted_by") or "")}
    if ui and extra.get("page_path"):
        made["url"] = ui + "/" + str(extra["page_path"]).lstrip("/")
    return {k: v for k, v in made.items() if v}


_POLICY_REF = re.compile(r"[a-z0-9][a-z0-9._-]*@[0-9A-Za-z][0-9A-Za-z._+-]*")


def _platform() -> dict:
    """This install's public address, which the catalog's origins name as the
    platform their run ids belong to; {} when none is set."""
    from app.core.config import get_settings

    ui = get_settings().public_ui_url.rstrip("/")
    return {"platform": ui} if ui else {}


async def _made(session: AsyncSession, campaign: Campaign, candidate: Candidate, overlay) -> dict:
    """Where a run's config came from, for the catalog's origins. A plugin that
    launched the run says so (its overlay's catalog_tool, submitted_by and
    page_path); otherwise production is the recipe as people wrote it, and any
    other config was found by the campaign."""
    from app.core.config import get_settings

    ui = get_settings().public_ui_url.rstrip("/")
    by_plugin = _made_by_plugin(overlay)
    if by_plugin:
        return by_plugin
    if is_baseline_candidate(candidate) or not candidate.config:
        return {"tool": "manual"}
    owner = await session.get(User, campaign.owner_id) if campaign.owner_id else None
    made = {"tool": "autotune", "by": owner.username if owner is not None else ""}
    if ui:
        made["url"] = f"{ui}/campaigns/{campaign.id}"
    policy = await session.get(Policy, campaign.policy_id) if campaign.policy_id else None
    if policy is not None:
        tag = policy.image.rsplit(":", 1)[1] if ":" in policy.image.rsplit("/", 1)[-1] else ""
        ref = f"{policy.name.strip().lower()}@{(policy.version or tag).strip()}"
        if _POLICY_REF.fullmatch(ref):
            made["policy"] = ref
    return {k: v for k, v in made.items() if v}


# Quality run fields that are timings or token counts, not scores.
_QUALITY_NOT_SCORES = {
    "elapsed_s",
    "gen_tokens",
    "output_tps",
    "service_tps",
    "tpot_mean_ms",
    "ttft_mean_ms",
    "score",
}
_QUALITY_NAMES = {"gpqa_diamond": "GPQA Diamond"}


def _mark_incomparable(src: VariantSource, reasons: list[str]) -> None:
    previous = src.evidence.get("not_comparable") or []
    src.evidence = {
        **src.evidence,
        "not_comparable": list(dict.fromkeys([*previous, *reasons])),
        "scenarios": [],
        "quality": [],
    }


async def _attach_comparison(
    session: AsyncSession, sources: list[VariantSource],
) -> ComparisonDocument | None:
    """Populate export evidence from the finalized comparison for these runs."""
    base = next((s for s in sources if s.role == "baseline"), None)
    tuned = [src for src in sources if src.role == "optimized"]
    if base is None or not tuned:
        return None
    if any(s.origin.get("kind") == "workspace_job" for s in sources):
        # A workspace's jobs carry the target's objective, measured on one
        # benchmark: that is the comparison, not a campaign's throughput sweep.
        return None
    base_bundle = await load_run(session, int(base.origin["run_id"]))
    attempts = []
    for src in tuned:
        bundle = await load_run(session, int(src.origin["run_id"]))
        if bundle is not None:
            attempts.append(bundle)
    if base_bundle is None or len(attempts) != len(tuned):
        for src in tuned:
            _mark_incomparable(src, ["comparison results are unavailable"])
        return None
    comparison = cmp.finalized_comparison(base_bundle, attempts)
    for src, bundle, run in zip(
        [base, *tuned], [base_bundle, *attempts], [comparison.baseline, *comparison.attempts],
        strict=True,
    ):
        headline = run.results.headline
        src.evidence = {
            **src.evidence,
            "metric": headline.ranking_metric,
            "value": headline.ranking_value,
            "benchmark": benchmark_part(bundle).llmbench.slug,
            "direction": direction(ranking_objective_of(bundle)),
            "feasible": run.results.feasible,
        }
    if not comparison.comparable:
        reasons = [reason.detail or reason.code for reason in comparison.reasons]
        for src in tuned:
            _mark_incomparable(src, reasons or ["comparison rejected"])
        return comparison
    labels = {s.key: s.label or s.key for s in comparison.baseline.results.scenarios}
    for src, row in zip(tuned, comparison.attempts, strict=True):
        attempt = row.model_dump()
        scenarios = []
        for sc in attempt["deltas"]["scenarios"]:
            change = ((sc.get("best_level") or {}).get("total_tps_per_machine")) or {}
            if change.get("pct") is not None:
                scenarios.append(
                    {
                        "key": sc["key"],
                        "label": labels.get(sc["key"], sc["key"]),
                        "pct": float(change["pct"]),
                    }
                )
        quality = []
        for key, change in (attempt["deltas"].get("quality") or {}).items():
            short = key.split(".", 1)[-1]
            if short in _QUALITY_NOT_SCORES or not change:
                continue
            b, a = change.get("baseline"), change.get("attempt")
            if (
                isinstance(b, (int, float))
                and isinstance(a, (int, float))
                and 0 <= b <= 1
                and 0 <= a <= 1
            ):
                quality.append(
                    {
                        "name": _QUALITY_NAMES.get(short, short),
                        "baseline": float(b),
                        "attempt": float(a),
                    }
                )
        src.evidence = {
            **(src.evidence or {}),
            "scenarios": scenarios,
            "quality": quality,
        }
    return comparison


def _public(report: AgentReport) -> AgentReport:
    """A copy of a saved report whose embedded comparison says nothing about
    this site, for a file published outside the platform."""
    return AgentReport(
        id=report.id,
        title=report.title,
        lang=report.lang,
        markdown=report.markdown,
        comparison=publishable(report.comparison or {}),
        labels=list(report.labels or []),
        scenario_labels=dict(report.scenario_labels or {}),
        assets=list(report.assets or []),
    )


def _matches_snapshot(report: AgentReport, digest: str | None) -> bool:
    if digest is None:
        return False
    # The frozen copy is re-hashed rather than trusting the digest stored with
    # it: that one was taken before Postgres stored the document, and JSONB
    # does not keep every float as written (no negative zero).
    frozen = report.comparison or {}
    try:
        comparison = ComparisonDocument.model_validate(frozen)
    except ValidationError:
        return False
    return cmp.comparison_digest(comparison) == digest


async def _report_for(
    session: AsyncSession, report_id: int, sources: list[VariantSource], name: str,
    digest: str | None,
) -> tuple[str, str, list[str]]:
    """The saved report's self-contained HTML, and where it goes in the
    catalog: refused unless it compares exactly the runs being exported."""
    report = await session.get(AgentReport, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no report {report_id}")
    frozen = report.comparison or {}
    got = {int((frozen.get("baseline") or {}).get("run_id") or 0)} | {
        int(a.get("run_id") or 0) for a in frozen.get("attempts") or []
    }
    want = {int(s.origin["run_id"]) for s in sources}
    errors = []
    if got != want:
        errors.append(
            f"report {report_id} compares runs {sorted(got)}, the entry is from runs {sorted(want)}"
        )
    report_runs = {report.baseline_run_id, *(report.attempt_run_ids or [])}
    if report_runs == want and (report.comparable is False or frozen.get("comparable") is False):
        reasons = [str(r.get("detail") or r.get("code") or "incomparable")
                   for r in frozen.get("reasons") or []]
        for src in sources:
            if src.role == "optimized":
                _mark_incomparable(src, reasons or ["saved report is diagnostic"])
    if not errors and not _matches_snapshot(report, digest):
        errors.append(f"report {report_id} was generated from a different comparison snapshot")
    if errors:
        return "", "", errors
    root = report.translation_of or report.id
    rows = (
        (
            await session.execute(
                select(AgentReport)
                .where((AgentReport.id == root) | (AgentReport.translation_of == root))
                .order_by(AgentReport.id)
            )
        )
        .scalars()
        .all()
    )
    try:
        public = [_public(r) for r in rows if _matches_snapshot(r, digest)]
        if not public:
            public = [_public(report)]
        first = next((r for r in public if r.id == report.id), public[0])
        html = report_export.render_html(first, public)
    except report_export.RendererMissing as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    card = next((s.config.gpu_type for s in sources if s.config.gpu_type), "").lower() or "gpu"
    return f"models/{name}/{name}-{card}-report.html", html, errors


async def _saved_report(
    session: AsyncSession, sources: list[VariantSource], name: str, digest: str | None,
) -> tuple[str, str, str]:
    """The report a tuning result ships with, when the caller named none: the
    newest saved report comparing exactly these runs. Returns its path, HTML
    and where it came from; empty when no saved report compares them."""
    base = next((s for s in sources if s.role == "baseline"), None)
    tuned = [s for s in sources if s.role == "optimized"]
    if base is None or not tuned:
        return "", "", ""
    base_id = int(base.origin["run_id"])
    tuned_ids = [int(s.origin["run_id"]) for s in tuned]
    saved = (
        (
            await session.execute(
                select(AgentReport)
                .where(AgentReport.baseline_run_id == base_id, AgentReport.translation_of.is_(None))
                .order_by(AgentReport.id.desc())
            )
        )
        .scalars()
        .all()
    )
    match = next(
        (r for r in saved if sorted(int(i) for i in r.attempt_run_ids or []) == sorted(tuned_ids)
         and _matches_snapshot(r, digest)),
        None,
    )
    if match is not None:
        path, html, _ = await _report_for(session, match.id, sources, name, digest)
        return path, html, f"saved:{match.id}"
    return "", "", ""


async def _export(
    body: CatalogExportRequest, session: AsyncSession, *, with_report: bool = True,
    index_url: str | None = None,
) -> CatalogExport:
    """The export. Without a report (with_report=False, as publishing has it:
    the catalog server takes no report) no tuning entry is recorded.
    `index_url`: the catalog to compare with, when not the install's (a pull
    request compares with the repository it goes to)."""
    sources: list[VariantSource] = []
    model_names: list[str] = []
    for item in body.variants:
        if item.config_id is not None:
            item.run_id = await _run_of_config(session, item)
        source, model_name = await _from_run(session, item)
        sources.append(source)
        model_names.append(model_name)
    comparison = await _attach_comparison(session, sources)
    digest = cmp.comparison_digest(comparison) if comparison is not None else None
    resolved = await platform_settings.resolve(session)
    rewritten = rewrite_origin_urls(sources, resolved.catalog_url_rewrites)

    name = body.name.strip() or slug(next((n for n in model_names if n), ""))
    existing, note = (
        await lookup(index_url or resolved.catalog_index_url, name, body.hf.strip())
        if body.use_catalog
        else (None, "")
    )
    name = existing.name if existing is not None else name
    report_path = report_html = report_source = ""
    report_errors: list[str] = []
    if with_report and body.report_id is not None:
        report_path, report_html, report_errors = await _report_for(
            session, body.report_id, sources, name, digest,
        )
        report_source = f"saved:{body.report_id}"
    elif with_report:
        report_path, report_html, report_source = await _saved_report(
            session, sources, name, digest,
        )
    opts = CatalogOptions(
        name=name,
        served_name=body.served_name.strip(),
        chart_version=body.chart_version.strip(),
        default_variant=body.default_variant.strip(),
        include_env=body.include_env,
        include_volumes=body.include_volumes,
        startup_minutes=body.startup_minutes,
        existing=existing,
        report_file=report_path.rsplit("/", 1)[-1],
        hf=body.hf.strip(),
        hf_revision=body.hf_revision.strip(),
        display_name=body.display_name.strip(),
        description=body.description.strip(),
        family=body.family.strip(),
        tags=list(body.tags),
        license=body.license.strip(),
        homepage=body.homepage.strip(),
        model_label=next((n for n in model_names if n), ""),
        gpu_product=[p.strip() for p in body.gpu_product if p.strip()],
        # What people settled for names the rules do not know, then this
        # export's own calls.
        env_categories={
            **{
                row.name: row.category
                for row in (await session.execute(select(CatalogEnvCategory))).scalars()
            },
            **body.env_categories,
        },
    )
    try:
        export = build_catalog_entry(sources, opts)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if note:
        export.catalog = "unreachable"
        export.details.insert(0, note)
    export.details += rewritten
    export.errors += report_errors
    # The rules an enabled plugin keeps on what the catalog may carry.
    written = [v.document for v in export.variants if v.status != "unchanged"]
    if written:
        found = await session.run_sync(lambda sync: plugins.check_catalog_export(sync, written))
        export.errors += found.errors
        export.warnings += found.warnings
    if report_html:
        export.files.append(CatalogFile(report_path, "report", report_html))
        export.report_source = report_source
    sidecar = validation_file(export, sources)
    if sidecar is not None:
        export.files.append(sidecar)
    return export


def _out(export: CatalogExport, resolved: platform_settings.Resolved) -> CatalogExportOut:
    meta = export.metadata or {}
    return CatalogExportOut(
        **export.payload(),
        hf=(meta.get("source") or {}).get("hf", ""),
        display_name=meta.get("displayName", ""),
        description=meta.get("description", ""),
        family=meta.get("family", ""),
        tags=list(meta.get("tags") or []),
        catalog_writable=resolved.catalog_writable,
        catalog_url=resolved.catalog_url,
    )


@router.post("/preview", response_model=CatalogExportOut)
async def preview_catalog_export(
    body: CatalogExportRequest,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The catalog files for the given runs, validated against the catalog's
    schemas and rules. Nothing is saved."""
    export = await _export(body, session)
    return _out(export, await platform_settings.resolve(session))


@router.post("/publish", response_model=CatalogPublishOut)
async def publish_catalog_export(
    body: CatalogPublishRequest,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Write the export to the catalog server set in Settings, through its
    write API: a dry run of every write by default (dry_run=true), the commits
    with dry_run=false. Without a report: the server takes none, so no tuning
    entry is recorded; download the zip to ship one."""
    resolved = await platform_settings.resolve(session)
    if not resolved.catalog_writable:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "no catalog server to publish to: set its address and write key in Settings",
        )
    export = await _export(body, session, with_report=False)
    out = _out(export, resolved)
    if not export.valid:
        return CatalogPublishOut(url=resolved.catalog_url, dry_run=body.dry_run, ok=False,
                                 message="; ".join(export.errors), export=out)
    result = await publish(
        export, resolved.catalog_url, resolved.catalog_token, dry_run=body.dry_run,
        message=body.message.strip(), transport=_publish_transport(),
    )
    if not body.dry_run:
        session.add(
            Event(
                actor=principal.actor,
                kind="catalog_published",
                payload={
                    "model": export.name,
                    "catalog": resolved.catalog_url,
                    "ok": result.ok,
                    "runs": [v.run_id for v in body.variants],
                    "writes": [
                        {"path": w.path, "status": w.status, "commit": w.commit}
                        for w in result.writes
                    ],
                },
            )
        )
        await session.commit()
    return CatalogPublishOut(**result.payload(), export=out)


def _publish_transport():
    """Tests swap in a mock catalog server here."""
    return None


def recipe_output_out(row: RecipeOutput) -> RecipeOutputOut:
    return RecipeOutputOut(
        campaign_id=row.campaign_id, job_id=row.job_id, run_id=row.run_id,
        candidate_id=row.candidate_id,
        catalog=row.catalog, catalog_url=row.catalog_url, model=row.model,
        variant=row.variant, version=row.version, digest=row.digest,
        created_by=row.created_by, created_at=row.created_at,
    )


async def _existing_output(
    session: AsyncSession, catalog_url: str, body: RecipeOutputIn
) -> RecipeOutput | None:
    return (
        await session.execute(
            select(RecipeOutput).where(
                RecipeOutput.catalog_url == catalog_url,
                RecipeOutput.run_id == body.run_id,
                RecipeOutput.model == body.model,
                RecipeOutput.variant == body.variant,
                RecipeOutput.version == body.version,
                RecipeOutput.digest == body.digest,
            )
        )
    ).scalar_one_or_none()


@router.post("/recipe-outputs", response_model=RecipeOutputOut)
async def register_recipe_output(
    body: RecipeOutputIn,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Record that a recipe saved to the model catalog came from a measured
    run (a campaign's or a job's), at the exact revision the catalog confirms: `version`
    at `digest` (sha256 of the variant file's bytes), now or earlier in the
    variant's history. The catalog is the one set in Settings. Registering
    the same revision again returns the record already kept."""
    campaign = None
    if body.campaign_id is not None:
        campaign = await session.get(Campaign, body.campaign_id)
        if campaign is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no campaign {body.campaign_id}")
    run = await session.get(Run, body.run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no run {body.run_id}")
    if campaign is not None and run.campaign_id != campaign.id:
        whose = (f"campaign {run.campaign_id}" if run.campaign_id
                 else f"job {run.job_id}, not a campaign")
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"run {run.id} belongs to {whose}, not campaign {campaign.id}",
        )
    if run.files:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"run {run.id} mounted files into its engine; its configuration cannot be a "
            "catalog recipe yet",
        )
    if await _latest_result(session, run.id) is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"run {run.id} has no benchmark result; nothing was measured"
        )
    resolved = await platform_settings.resolve(session)
    if not resolved.catalog_index_url:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "no model catalog to confirm the revision with: set the catalog server in Settings",
        )
    try:
        catalog_url = await confirm_revision(
            resolved.catalog_index_url, body.model, body.variant, body.version, body.digest,
            transport=_publish_transport(),
        )
    except RevisionNotConfirmed as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"could not read the model catalog to confirm the revision ({exc}); retry",
        ) from exc
    existing = await _existing_output(session, catalog_url, body)
    if existing is not None:
        return recipe_output_out(existing)
    row = RecipeOutput(
        campaign_id=run.campaign_id, job_id=run.job_id, run_id=run.id,
        candidate_id=run.candidate_id,
        catalog=body.catalog, catalog_url=catalog_url, model=body.model,
        variant=body.variant, version=body.version, digest=body.digest,
        created_by=principal.actor,
    )
    session.add(row)
    output = {
        "catalog": body.catalog, "catalog_url": catalog_url, "model": body.model,
        "variant": body.variant, "version": body.version, "digest": body.digest,
        "campaign_id": run.campaign_id, "job_id": run.job_id, "run_id": run.id,
        "candidate_id": run.candidate_id,
    }
    session.add(
        Event(
            actor=principal.actor,
            campaign_id=run.campaign_id,
            job_id=run.job_id,
            run_id=run.id,
            kind="catalog_published",
            payload={"model": body.model, "catalog": catalog_url, "ok": True,
                     "runs": [run.id], "writes": [], "recipe_output": output},
        )
    )
    try:
        await session.commit()
    except IntegrityError:
        # Registered at the same moment by another request: that one is kept.
        await session.rollback()
        existing = await _existing_output(session, catalog_url, body)
        if existing is None:
            raise
        return recipe_output_out(existing)
    await session.refresh(row)
    return recipe_output_out(row)


@router.post("/archive")
async def archive_catalog_export(
    body: CatalogExportRequest,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The same files as a zip, laid out as the catalog is: unpack it at the
    root of a model-catalog checkout. Refused while the export has errors."""
    export = await _export(body, session)
    if not export.valid:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(export.errors))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in export.files:
            zf.writestr(f.path, f.text)
    return Response(
        buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{export.name}-catalog.zip"'},
    )


@router.get("/env-categories", response_model=list[EnvCategoryOut])
async def list_env_categories(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Env vars people settled for every export: part of the recipe, or a
    site's setup."""
    rows = (
        (await session.execute(select(CatalogEnvCategory).order_by(CatalogEnvCategory.name)))
        .scalars()
        .all()
    )
    users = {u.id: u.username for u in (await session.execute(select(User))).scalars()}
    return [
        EnvCategoryOut(name=r.name, category=r.category, set_by=users.get(r.set_by_id, ""))
        for r in rows
    ]


@router.put("/env-categories/{name}", response_model=EnvCategoryOut)
async def set_env_category(
    name: str,
    body: EnvCategoryIn,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Settle what an env var is, for every later export."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"{name!r} is not an env var name"
        )
    row = await session.get(CatalogEnvCategory, name)
    if row is None:
        row = CatalogEnvCategory(name=name)
        session.add(row)
    row.category = body.category
    row.set_by_id = principal.user.id
    session.add(
        Event(
            actor=principal.actor,
            kind="catalog_env_category_set",
            payload={"name": name, "category": body.category},
        )
    )
    await session.commit()
    return EnvCategoryOut(name=name, category=body.category, set_by=principal.user.username)


@router.delete("/env-categories/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def clear_env_category(
    name: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Back to the rules for this name."""
    row = await session.get(CatalogEnvCategory, name)
    if row is not None:
        await session.delete(row)
        await session.commit()
