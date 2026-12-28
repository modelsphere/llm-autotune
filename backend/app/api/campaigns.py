import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app import plugins
from app.campaign_rules import ALLOWED_ENGINES, campaign_errors, read_recipe
from app.campaign_spec import SPEC_KEYS, DraftRequest, draft_campaign, spec_of
from app.control import managed
from app.control.baseline import resolve_baseline
from app.control.launch import MachineInfo, get_driver
from app.control.launch import preflight as pf
from app.control.orchestrator import lifecycle, policy_lifecycle, queue_tickets, timing
from app.control.orchestrator import schedule as sched
from app.control.recipe.campaign import config_cards
from app.control.search.parity import missing_flags
from app.control.search.space import candidate_count, space_errors, swept_keys
from app.control.search.validation import cards_used
from app.core.auth import get_current_user
from app.core.config import get_settings
from app.datasets.profiles import DatasetProfileClient, DatasetProfileError
from app.db.base import get_async_session
from app.db.models import (
    TERMINAL_RUN_STATES,
    TERMINAL_SESSION_STATES,
    Campaign,
    CampaignOwner,
    CampaignStatus,
    Candidate,
    EngineVocabulary,
    Event,
    Machine,
    MachineGroup,
    MachineGroupMember,
    ModelConfig,
    Policy,
    PolicyContender,
    PolicySession,
    PolicySessionStatus,
    PolicyState,
    QueueTicket,
    RecipeOutput,
    Result,
    Run,
    User,
    is_baseline_candidate,
    is_in_place_baseline,
)
from app.evaluation.benchmark_spec import (
    BFCL_DEFAULT_TARGET,
    BFCL_MODULE,
    BenchmarkSpec,
    ensure_spec,
)
from app.evaluation.benchmarks import BenchmarkRefused
from app.evaluation.llmbench import LLMBenchClient
from app.evaluation.ranking import leaderboard_entries
from app.metrics_catalog import DEFAULT_VERIFY_TARGET_METRIC
from app.objective import redlines, target_metric
from app.reporting import render_campaign_report
from app.reporting.activity import render_activity
from app.schemas.catalog_export import RecipeOutputOut
from app.schemas.core import (
    CampaignCreate,
    CampaignOut,
    CampaignScheduleUpdate,
    CampaignStatusUpdate,
    CandidateOut,
    LeaderboardEntry,
    MachineWarningOut,
    ManagedByOut,
    QueueOut,
    RunOut,
    served_name_for,
)
from app.staging import SCREEN, VERIFY

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/campaigns", tags=["campaigns"])

_TERMINAL_RUN_VALUES = [s.value for s in TERMINAL_RUN_STATES]


@router.get("/dataset-profiles", summary="Replay collection profiles on LLMBench")
async def dataset_profiles(_: User = Depends(get_current_user)):
    """What a campaign may pin, with what each profile currently holds.

    Proxied rather than mirrored: the profiles live on LLMBench, and a copy
    here would be one more thing to be wrong. `managed` marks the ones nothing
    rebuilds on a schedule — the only kind a campaign can hold for its whole
    life, because any other will roll underneath it.
    """
    def _read() -> list[dict]:
        return DatasetProfileClient().list_profiles()

    try:
        profiles = await anyio.to_thread.run_sync(_read)
    except DatasetProfileError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"could not reach the benchmark platform: {exc}"
        ) from exc

    out = []
    for profile in profiles:
        current = profile.get("current") or {}
        out.append(
            {
                "name": profile.get("name", ""),
                "display_name": profile.get("display_name", ""),
                "managed": not (profile.get("schedule_interval_hours") or 0),
                # How often LLMBench resamples it on its own; 0 = only on request.
                "schedule_hours": profile.get("schedule_interval_hours") or 0,
                "enabled": bool(profile.get("enabled", True)),
                "build_id": current.get("build_id", ""),
                "records": current.get("records"),
                "built_at": current.get("built_at", ""),
                "window_start": current.get("window_start", ""),
                "window_end": current.get("window_end", ""),
                # A timed profile keeps every request of one stretch, in order,
                # for a replay on its recorded timing (1x load).
                "layout": profile.get("layout") or "sampled",
                # How busy the backend is, read from its logs: what decides
                # whether a 1x latency test fits (idle) or not yet (busy).
                "load": current.get("load"),
                "timed": current.get("timed"),
            }
        )
    return out


@router.get("/benchmarks", summary="Benchmarks on LLMBench a campaign can submit to")
async def benchmarks(_: User = Depends(get_current_user)):
    """For the campaign form's pickers: each benchmark's slug, the modules it
    runs (as the instance keys an objective names), and the rolling dataset it
    replays, if any. Proxied like /dataset-profiles — LLMBench is the source."""
    def _read() -> list[dict]:
        client = LLMBenchClient()
        modules = client.modules_by_benchmark()
        wired = client.dataset_profiles_by_benchmark()
        return [
            {"slug": b["slug"], "name": b.get("name") or b["slug"],
             "modules": modules.get(b["slug"], []), "replays_profile": wired.get(b["slug"], "")}
            for b in client.list_benchmarks()
        ]

    try:
        return await anyio.to_thread.run_sync(_read)
    except Exception as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"could not reach the benchmark platform: {exc}"
        ) from exc


class DraftIn(BaseModel):
    """What to start from. Everything else is derived — see app/campaign_spec.py."""

    baseline_id: int | None = None
    served_model_name: str = ""
    engine: str = ""
    machine_names: list[str] = Field(default_factory=list)
    node_group: str = ""
    benchmark_slug: str = ""
    verify_benchmark_slug: str = ""
    policy_id: int | None = None
    daily_start: str = ""
    daily_end: str = ""
    schedule_timezone: str = ""
    name: str = ""


class DraftOut(BaseModel):
    campaign: dict[str, Any]
    provenance: dict[str, str]
    warnings: list[str]


class RecipeReadIn(BaseModel):
    # A model-catalog variant or an LLMService (YAML), a recipe, or a command line.
    text: str


@router.post("/recipe", summary="Read a recipe from a variant, an LLMService or a command line")
async def read_recipe_text(body: RecipeReadIn, _: User = Depends(get_current_user)):
    """What a campaign started from this text would launch: the recipe, as
    YAML too, what the reading noticed, what would refuse it, and the pods it
    makes. Never saves anything."""
    import yaml as _yaml

    from app.control.recipe import importer
    from app.control.recipe import shape as recipe_shape
    from app.control.recipe.check import recipe_problems, recipe_warnings
    from app.control.recipe.render import chart_commands

    try:
        imported = importer.parse(body.text)
    except importer.NotARecipe as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    recipe = imported.recipe
    return {
        "source": imported.source,
        "recipe": recipe.model_dump(),
        "yaml": _yaml.safe_dump(recipe.model_dump(), sort_keys=False, width=1000),
        "engine": recipe.engine,
        "image": recipe.image,
        "served_model_name": recipe.served_name,
        "notes": imported.notes,
        "problems": recipe_problems(recipe),
        "warnings": recipe_warnings(recipe),
        "shape": recipe_shape(recipe).payload(),
        "commands": chart_commands(recipe),
    }


@router.post(
    "/draft", response_model=DraftOut, summary="Draft a campaign from what the platform knows"
)
async def draft(
    body: DraftIn,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """A complete campaign body built from a baseline, the fleet, LLMBench and
    the metrics catalog, with where each value came from. Nothing is saved:
    review it, preflight it, then POST it to /api/campaigns."""
    wiring: dict[str, str] | None = None
    if body.verify_benchmark_slug:
        try:
            wiring = await anyio.to_thread.run_sync(
                lambda: LLMBenchClient().dataset_profiles_by_benchmark()
            )
        except Exception as exc:  # a fact about LLMBench now, not about the draft
            logger.info("draft could not read benchmark datasets: %s", exc)
    request = DraftRequest(**body.model_dump())
    try:
        result = await session.run_sync(
            lambda s: draft_campaign(s, request, dataset_wiring=wiring)
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    return DraftOut(campaign=result.campaign, provenance=result.provenance,
                    warnings=result.warnings)


@router.get("", response_model=list[CampaignOut])
async def list_campaigns(
    managed: Literal["exclude", "include", "only"] = Query(
        "exclude",
        description="Campaigns plugins run for something of their own: left out "
        "(the default), listed too, or listed alone.",
    ),
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    query = select(Campaign).order_by(Campaign.id.desc())
    owned = select(CampaignOwner.campaign_id)
    if managed == "exclude":
        query = query.where(Campaign.id.not_in(owned))
    elif managed == "only":
        query = query.where(Campaign.id.in_(owned))
    campaigns = (await session.execute(query)).scalars().all()
    extensions = await _extensions_of(session, campaigns)
    managers = await _managers_of(session, campaigns)
    owners = await _usernames(session)
    out = []
    for campaign in campaigns:
        row = CampaignOut.model_validate(campaign)
        row.extensions = extensions[campaign.id]
        row.owner_name = owners.get(campaign.owner_id, "")
        row.managed_by = managers.get(campaign.id)
        out.append(row)
    return out


@router.post("", response_model=CampaignOut)
async def create_campaign(
    body: CampaignCreate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await _create(session, user, body)
    return await _campaign_out(session, campaign)


def _spec(body, field: str) -> BenchmarkSpec | None:
    raw = getattr(body, field)
    if raw is None:
        return None
    try:
        spec = BenchmarkSpec.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"{field}: {exc.errors()}"
        ) from exc

    objective_field = "verify_objective" if field == "verify_benchmark_spec" else "objective"
    objective = getattr(body, objective_field) or {}
    target = objective.get("target_metric") or ""
    spec.require_ranking_metric(target)
    if spec.kind == "bfcl" and not target:
        setattr(body, objective_field, {"direction": "maximize", **objective,
                                        "target_metric": BFCL_DEFAULT_TARGET})
    return spec


async def _resolve_benchmark_specs(body: CampaignCreate) -> None:
    """Turn each described workload into its benchmark on LLMBench, so the
    rest of creation — and every run after it — sees an ordinary slug. A
    replay of a rolling profile also pins that profile, unless one is set."""
    existing: dict[str, bool] = {}
    for spec_field, slug_field, objective_field in (
        ("benchmark_spec", "benchmark_slug", "objective"),
        ("verify_benchmark_spec", "verify_benchmark_slug", "verify_objective"),
    ):
        spec = _spec(body, spec_field)
        if spec is None:
            slug = getattr(body, slug_field)
            objective = getattr(body, objective_field) or {}
            if slug and not objective.get("target_metric"):
                if slug not in existing:
                    existing[slug] = await anyio.to_thread.run_sync(
                        _existing_bfcl_benchmark, slug,
                    )
                if existing[slug]:
                    setattr(body, objective_field, {
                        "direction": "maximize", **objective, "target_metric": BFCL_DEFAULT_TARGET,
                    })
            continue
        try:
            ensured = await anyio.to_thread.run_sync(lambda spec=spec: ensure_spec(spec))
        except BenchmarkRefused as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"could not create the benchmark on LLMBench: {exc}",
            ) from exc
        setattr(body, slug_field, ensured.slug)
        if spec.kind == "replay" and spec.dataset_profile.strip() and not body.dataset_profile:
            body.dataset_profile = spec.dataset_profile.strip()
        if spec.kind == "replay" and spec.dataset_frozen.strip():
            body.dataset_frozen = spec.dataset_frozen.strip()


def _existing_bfcl_benchmark(slug: str) -> bool:
    if slug.startswith("autotune-bfcl-"):
        return True
    if not get_settings().llmbench_base_url:
        return False
    try:
        benchmark = LLMBenchClient(max_attempts=1).get_benchmark(slug)
    except (httpx.HTTPError, ValueError, KeyError):
        logger.info("could not inspect existing benchmark %s", slug)
        return False
    modules = (benchmark or {}).get("modules") or []
    return [module.get("module_name") for module in modules] == [BFCL_MODULE]


async def _benchmark_estimates(body: CampaignCreate) -> dict[str, float | None]:
    """How long each stage's benchmark should take, from its own parameters on
    LLMBench — what the window is planned from until runs are measured. Empty
    when LLMBench is not configured or cannot say; it never fails a creation."""
    if not get_settings().llmbench_base_url:
        return {}
    slugs = {SCREEN: body.benchmark_slug or get_settings().llmbench_benchmark_slug,
             VERIFY: body.verify_benchmark_slug}

    def _read() -> dict[str, float | None]:
        client = LLMBenchClient(max_attempts=1)
        out: dict[str, float | None] = {}
        for stage, slug in slugs.items():
            if slug:
                found = client.get_benchmark(slug)
                out[stage] = timing.estimate_benchmark_minutes(found) if found else None
        return out

    try:
        return await anyio.to_thread.run_sync(_read)
    except Exception:
        return {}


def _read_recipe(body: CampaignCreate) -> None:
    problem = read_recipe(body)
    if problem:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, problem)


async def _create(session: AsyncSession, user: User, body: CampaignCreate) -> Campaign:
    """Validate and save a campaign. The one path every way of making one takes
    — the form, an imported spec, a clone, a posted draft — so a rule added here
    holds for all of them."""
    _read_recipe(body)
    # The cheap refusal first, before a workload is created on LLMBench.
    if body.engine not in ALLOWED_ENGINES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "engine must be sglang|vllm")
    await _resolve_benchmark_specs(body)
    errors = await session.run_sync(lambda sync: campaign_errors(sync, body))
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, errors[0])
    campaign = Campaign(owner_id=user.id, **body.model_dump(
        exclude={"extensions", "benchmark_spec", "verify_benchmark_spec", "recipe_text"}))
    timing.set_priors(campaign, await _benchmark_estimates(body))
    # A campaign that carries a clock starts under it, not in draft: leaving it
    # DRAFT would mean someone still has to press Start, which is exactly the
    # 23:00 keyboard visit the schedule exists to remove.
    if sched.from_campaign(campaign) is not None:
        campaign.status = CampaignStatus.SCHEDULED.value
    session.add(campaign)
    await session.flush()
    # Plugins keep their part in their own tables, in this same transaction:
    # a plugin that refuses what it was given refuses the campaign.
    try:
        await session.run_sync(
            lambda sync: plugins.create_campaign_extensions(sync, campaign, body.extensions)
        )
    except plugins.ExtensionRefused as exc:
        await session.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    session.add(
        Event(
            actor=user.username,
            kind="campaign_created",
            campaign_id=campaign.id,
            payload={"name": campaign.name},
        )
    )
    await session.commit()
    await session.refresh(campaign)
    return campaign


@router.get("/{campaign_id}", response_model=CampaignOut)
async def get_campaign(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    return await _campaign_out(session, campaign)


@router.get("/{campaign_id}/recipe-outputs", response_model=list[RecipeOutputOut])
async def campaign_recipe_outputs(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Recipes saved to a model catalog from this campaign's runs, each at the
    revision that was confirmed when it was registered, oldest first."""
    from app.api.catalog_export import recipe_output_out

    if await session.get(Campaign, campaign_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    rows = (
        await session.execute(
            select(RecipeOutput)
            .where(RecipeOutput.campaign_id == campaign_id)
            .order_by(RecipeOutput.id)
        )
    ).scalars()
    return [recipe_output_out(row) for row in rows]


_LIVE_CAMPAIGN_STATES = (
    CampaignStatus.DRAFT.value,
    CampaignStatus.SCHEDULED.value,
    CampaignStatus.ACTIVE.value,
    CampaignStatus.PAUSED.value,
)


@router.get("/{campaign_id}/spec", summary="The body that would create this campaign again")
async def campaign_spec(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "campaign not found")
    return spec_of(campaign, (await _extensions_of(session, [campaign]))[campaign.id])


class CloneIn(BaseModel):
    name: str
    # Any spec field to change on the copy, e.g. {"search_space": {...}}.
    overrides: dict[str, Any] = Field(default_factory=dict)


@router.post("/{campaign_id}/clone", response_model=CampaignOut)
async def clone_campaign(
    campaign_id: int,
    body: CloneIn,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """A new campaign from this one's definition — never its results, window or
    status — with any fields overridden. Validated exactly like a new one."""
    source = await session.get(Campaign, campaign_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "campaign not found")
    unknown = sorted(set(body.overrides) - set(SPEC_KEYS))
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"not campaign fields: {', '.join(unknown)} (see GET /campaigns/{campaign_id}/spec)",
        )
    try:
        new = CampaignCreate.model_validate(
            {
                **spec_of(source, (await _extensions_of(session, [source]))[source.id]),
                **body.overrides,
                "name": body.name,
            }
        )
    except ValidationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    campaign = await _create(session, user, new)
    return await _campaign_out(session, campaign)


async def _extensions_of(
    session: AsyncSession, campaigns
) -> dict[int, dict[str, dict[str, Any]]]:
    """What enabled plugins keep about these campaigns, by campaign id."""
    return await session.run_sync(
        lambda sync: plugins.read_campaign_extensions(sync, list(campaigns))
    )


async def _managers_of(session: AsyncSession, campaigns) -> dict[int, ManagedByOut]:
    """Which plugin runs each of these campaigns, for the ones a plugin runs."""
    found = await session.run_sync(
        lambda sync: managed.owners_of(sync, [c.id for c in campaigns])
    )
    return {
        cid: ManagedByOut(plugin=o.plugin, label=o.label, link=o.link) for cid, o in found.items()
    }


async def _usernames(session: AsyncSession) -> dict[int, str]:
    return dict((await session.execute(select(User.id, User.username))).all())


async def _campaign_out(session: AsyncSession, campaign: Campaign) -> CampaignOut:
    """CampaignOut plus the row-only lease findings about its pinned machines
    (only while the campaign can still run — a finished one's pool is
    history), and what plugins keep about it."""
    out = CampaignOut.model_validate(campaign)
    owner = await session.get(User, campaign.owner_id)
    out.owner_name = owner.username if owner is not None else ""
    out.learned_timing = timing.summary(campaign)
    out.extensions = (await _extensions_of(session, [campaign]))[campaign.id]
    out.managed_by = (await _managers_of(session, [campaign])).get(campaign.id)
    if campaign.status in _LIVE_CAMPAIGN_STATES:
        machines = (await session.execute(select(Machine))).scalars().all()
        out.machine_warnings = [
            MachineWarningOut(**w)
            for w in lifecycle.machine_warnings(
                machines, campaign.machine_names or [],
                finish_by=lifecycle.as_utc(campaign.window_end),
            )
        ]
        out.queue = await _queue_of(session, campaign)
    return out


async def _queue_of(session: AsyncSession, campaign: Campaign) -> QueueOut | None:
    """Its ticket in the machine queue, while a recent pass saw it waiting."""
    cutoff = lifecycle.now() - queue_tickets.FRESH
    tickets = (
        await session.execute(
            select(QueueTicket).where(QueueTicket.campaign_id == campaign.id)
        )
    ).scalars().all()
    fresh = [
        t for t in tickets
        if t.position > 0 and (lifecycle.as_utc(t.seen_at) or cutoff) >= cutoff
    ]
    ticket = min(fresh, key=lambda t: t.position, default=None)
    if ticket is None:
        return None
    return QueueOut(
        position=ticket.position, waiting_for=ticket.waiting_for, reason=ticket.reason,
        since=ticket.issued_at,
    )


@router.put("/{campaign_id}/status", response_model=CampaignOut)
async def set_campaign_status(
    campaign_id: int,
    body: CampaignStatusUpdate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    allowed = (
        CampaignStatus.ACTIVE.value,
        CampaignStatus.PAUSED.value,
        CampaignStatus.SCHEDULED.value,
        CampaignStatus.DONE.value,
    )
    if body.status not in allowed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"status must be one of {list(allowed)}"
        )
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    if body.status == CampaignStatus.DONE.value:
        # Closing a campaign by hand: its results stay, configs not measured yet
        # are never run, and its machines are free again. Only once nothing of
        # it is running.
        live = (await session.execute(
            select(func.count(Run.id)).where(
                Run.campaign_id == campaign_id,
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            ))).scalar_one()
        live += (await session.execute(
            select(func.count(PolicySession.id)).where(
                PolicySession.campaign_id == campaign_id,
                PolicySession.status.not_in([s.value for s in TERMINAL_SESSION_STATES]),
            ))).scalar_one()
        if campaign.status == CampaignStatus.ACTIVE.value or live:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "it is still running: pause or stop it first, then mark it done",
            )
    if body.status == CampaignStatus.SCHEDULED.value and not sched.from_campaign(campaign):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "this campaign has no nightly schedule to hand control back to",
        )
    if (
        body.status == CampaignStatus.ACTIVE.value
        and campaign.policy_id
        and campaign.window_end is None
        and not sched.from_campaign(campaign)
    ):
        # A policy session's deadlines are computed from the window; with no
        # window there is no search_deadline, no validation reserve, and no
        # hard cutoff — a container that would run until someone remembers it.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "a policy campaign needs a window: set a schedule, a one-off "
            "window_start/window_end, or use Force start (which writes one)",
        )
    campaign.status = body.status
    session.add(
        Event(
            actor=user.username,
            kind="campaign_status_changed",
            campaign_id=campaign.id,
            payload={"status": body.status},
        )
    )
    await session.commit()
    await session.refresh(campaign)
    return await _campaign_out(session, campaign)


@router.delete("/{campaign_id}")
async def delete_campaign(
    campaign_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Delete a campaign that never ran: a draft, or one still waiting for its
    first window. One with runs keeps its results and cannot be deleted."""
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    if campaign.owner_id != user.id and user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only its owner or an admin can delete it")
    ran = (await session.execute(
        select(func.count(Run.id)).where(Run.campaign_id == campaign_id))).scalar_one()
    sessions = (await session.execute(
        select(func.count(PolicySession.id)).where(PolicySession.campaign_id == campaign_id)
    )).scalar_one()
    if ran or sessions:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{campaign.name} has run ({ran} run(s)); a campaign with results is kept",
        )
    await session.execute(sa_delete(PolicyState).where(PolicyState.campaign_id == campaign_id))
    await session.execute(sa_delete(Candidate).where(Candidate.campaign_id == campaign_id))
    await session.execute(sa_delete(CampaignOwner).where(CampaignOwner.campaign_id == campaign_id))
    await session.execute(
        sa_update(Event).where(Event.campaign_id == campaign_id).values(campaign_id=None))
    await session.delete(campaign)
    session.add(Event(actor=user.username, kind="campaign_deleted",
                      payload={"campaign_id": campaign_id, "name": campaign.name}))
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{campaign.name} is still referred to elsewhere: {str(exc.orig)[:200]}",
        ) from exc
    return {"deleted": campaign_id}


class PreflightRequest(BaseModel):
    """A campaign as it stands, saved or not.

    Takes a draft rather than an id so the wizard can check before anything is
    written — the whole value is finding these out before a night is committed
    to them, not after.
    """

    engine: str = "sglang"
    image: str = ""
    model_path: str = ""
    served_model_name: str = ""
    machine_names: list[str] = Field(default_factory=list)
    # A node group each run would deploy across, by name. Declared here so the
    # wizard can check the pin before anything is written — the machines it
    # resolves to are the ones probed below.
    node_group: str = ""
    service_port: int = 28200
    extra_volumes: dict[str, str] = Field(default_factory=dict)
    search_space: dict = Field(default_factory=dict)
    # The campaign's recipe, when it has one: cards are counted on it.
    recipe: dict = Field(default_factory=dict)
    # The two benchmarks and the two objectives, so the check can say whether
    # each one can actually report what its objective ranks on.
    benchmark_slug: str = ""
    objective: dict = Field(default_factory=dict)
    verify_benchmark_slug: str = ""
    verify_objective: dict = Field(default_factory=dict)
    dataset_profile: str = ""
    # Workloads not yet created on LLMBench; checked as the benchmark they
    # will become (see _with_specs).
    benchmark_spec: dict | None = None
    verify_benchmark_spec: dict | None = None
    # The search policy, whose image must reach the machine too.
    policy_id: int | None = None
    policy_image: str = ""


def _with_specs(
    body: PreflightRequest,
    catalog: dict[str, list[str]] | None,
    wired: dict[str, str] | None = None,
) -> None:
    """Check a described workload as the benchmark it will be: its slug, the
    module it runs, and the profile it replays. Nothing is created here — that
    waits for the campaign itself."""
    for spec_field, slug_field in (("benchmark_spec", "benchmark_slug"),
                                   ("verify_benchmark_spec", "verify_benchmark_slug")):
        spec = _spec(body, spec_field)
        if spec is None:
            continue
        setattr(body, slug_field, spec.slug)
        if catalog is not None:
            catalog.setdefault(spec.slug, spec.modules)
        if wired is not None:
            replays = spec.dataset_profile.strip() if spec.kind == "replay" else ""
            wired.setdefault(spec.slug, replays)
        if spec.kind == "replay" and spec.dataset_profile.strip() and not body.dataset_profile:
            body.dataset_profile = spec.dataset_profile.strip()


def _benchmark_checks(
    body: PreflightRequest, catalog: dict[str, list[str]] | None, client: LLMBenchClient
) -> list:
    _with_specs(body, catalog)
    checks = [
        pf.benchmark_check(
            "benchmark", "Benchmark", body.benchmark_slug, catalog,
            target_metric(body.objective),
            [r.get("metric", "") for r in redlines(body.objective)],
        )
    ]
    stages = (body.benchmark_slug, body.verify_benchmark_slug)
    if catalog and any("bfcl_v4" in catalog.get(slug, []) for slug in stages):
        try:
            client.module_defaults("bfcl_v4")
        except httpx.HTTPError as exc:
            missing = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404
            checks.append(pf.Check(
                "bfcl_module", "BFCL V4 module", pf.FAIL if missing else pf.SKIP,
                "Deploy LLMBench with the bfcl_v4 module before running this benchmark."
                if missing else "Could not check the BFCL module on LLMBench.",
            ))
    if body.verify_benchmark_slug:
        checks.append(
            pf.benchmark_check(
                "verify_benchmark", "Replay benchmark", body.verify_benchmark_slug, catalog,
                target_metric(
                    body.verify_objective or {"target_metric": DEFAULT_VERIFY_TARGET_METRIC}
                ),
            )
        )
        wired, profiles = pf.dataset_wiring(client)
        _with_specs(body, None, wired)
        checks.append(
            pf.dataset_check(
                body.dataset_profile.strip(), body.verify_benchmark_slug, wired, profiles
            )
        )
    return checks


def _run_preflight(
    body: PreflightRequest, machines: list[Machine], production: dict[str, dict | None]
) -> list[dict]:
    """The machine-side probes, once per candidate machine.

    Runs in a worker thread: it is ssh, and a form that blocks the event loop
    for two seconds per machine is a form nobody waits for.
    """
    widest = pf.widest_candidate(body.search_space, body.recipe)
    space_check = pf.space_check(
        candidate_count(body.search_space or {}), space_errors(body.search_space or {})
    )
    # One catalog read for the whole campaign, not one per machine or per
    # question: the client memoizes it, and both checks share this client.
    llmbench = LLMBenchClient()
    benchmark_checks = _benchmark_checks(body, pf.benchmark_catalog(llmbench), llmbench)
    # A declared node group is a fact about the deployment, worth one line so the
    # author sees the shape they are about to save (and that the Machines list is
    # no longer the pin). Its existence was checked when the campaign was built;
    # the async handler resolves it again so a group deleted since is a note.
    multi_node_check = (
        [
            pf.Check(
                "multi_node", "Multi-node deployment", pf.PASS,
                f"each run deploys across node group {body.node_group!r} "
                "(the Machines list is ignored)",
            )
        ]
        if body.node_group
        else []
    )

    out: list[dict] = []
    for machine in machines:
        info = MachineInfo.of(machine)
        # Each machine is probed through its own substrate. The ssh probe reaches
        # into `driver._ssh`, which only the ssh_docker driver has; a k8s machine
        # is scheduled by the cluster, so its readiness is a cluster-side concern
        # this form cannot answer from here. Say so rather than crash or pretend.
        driver = get_driver(machine.driver or "ssh_docker", cluster_id=machine.cluster_id)
        policy_images = [body.policy_image] if body.policy_image else []
        if hasattr(driver, "_ssh"):
            checks = pf.inspect(
                driver, info,
                image=body.image, model_path=body.model_path,
                volumes=body.extra_volumes, port=body.service_port,
                widest_candidate_cards=widest, policy_images=policy_images,
            )
        elif hasattr(driver, "preflight"):
            # A cluster machine answers through the cluster: a probe pod on its
            # node pulls the images and mounts the model the way a run does.
            checks = driver.preflight(
                info, image=body.image, model_path=body.model_path,
                policy_images=policy_images, widest_candidate_cards=widest,
            )
        else:
            checks = [pf.Check(
                "substrate", "Deployment substrate", pf.SKIP,
                f"{machine.name} runs on the {driver.name} substrate, which has no preflight",
            )]
        # Parity is not a machine probe but it is the same kind of finding —
        # cheap to learn, expensive to discover at 3am — so it belongs in the
        # same list rather than in a banner people close.
        base = (body.search_space or {}).get("base") or {}
        config = {**base, **dict.fromkeys(swept_keys(body.search_space or {}))}
        args = production.get(machine.gpu_type or "")
        checks.append(pf.parity_check(missing_flags(config, args), args is not None))
        checks.append(space_check)
        checks.extend(benchmark_checks)
        checks.extend(multi_node_check)
        out.append(pf.summarize(machine.name, checks))
    return out


@router.post(
    "/preflight",
    summary="Check a campaign before committing a night to it",
    description="Cheap checks for expensive failures: is the machine reachable, is the "
    "image there, does the model path exist, is the port free and actually routable, do "
    "the bind mounts exist, does the widest candidate fit, and does the config match the "
    "production service it will be compared against. Takes a draft, so the wizard can ask "
    "before saving anything.",
)
async def preflight(
    body: PreflightRequest,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    machines = (await session.execute(select(Machine).order_by(Machine.id))).scalars().all()
    # A declared node group IS the pin, exactly as it is for the campaign the
    # wizard is about to save. Without this the group's machines would fall
    # through to "any machine" and the preflight would probe the whole fleet.
    allowed: list[str] = []
    group = (
        await session.execute(
            select(MachineGroup).where(MachineGroup.name == body.node_group)
        )
    ).scalar_one_or_none() if body.node_group else None
    if body.node_group and group is None:
        return {
            "machines": [],
            "ok": False,
            "note": f"no node group named {body.node_group!r} — it may have been dissolved",
        }
    if group is not None:
        members = (
            await session.execute(
                select(Machine)
                .join(MachineGroupMember, MachineGroupMember.machine_id == Machine.id)
                .where(MachineGroupMember.group_id == group.id)
            )
        ).scalars().all()
        allowed = [machine.name for machine in members]
        names = set(allowed)
        candidates = [machine for machine in machines if machine.name in names]
    else:
        allowed = body.machine_names or []
        candidates = [m for m in machines if not allowed or m.name in allowed]
    if not candidates:
        return {
            "machines": [],
            "ok": False,
            "note": (
                f"pinned to {', '.join(allowed)}, which is not registered"
                if allowed else "no machines are registered"
            ),
        }
    # Production's recorded config per card type, read here on the request's
    # session so the probes in the worker thread need no database of their own.
    served = body.served_model_name or served_name_for(body.model_path)
    production: dict[str, dict | None] = {}
    for card_type in {m.gpu_type or "" for m in candidates}:
        row = await session.run_sync(
            lambda db, card_type=card_type: resolve_baseline(db, served, body.engine, card_type)
        )
        production[card_type] = dict(row.engine_args or {}) if row is not None else None
    if body.policy_id is not None and not body.policy_image:
        policy = await session.get(Policy, body.policy_id)
        body.policy_image = policy.image if policy is not None else ""
    results = await anyio.to_thread.run_sync(_run_preflight, body, candidates, production)
    return {"machines": results, "ok": all(r["ok"] for r in results), "note": ""}


@router.get(
    "/{campaign_id}/preflight",
    summary="Check a saved campaign against its machines",
    description="The same checks as `POST /campaigns/preflight`, for a campaign that "
    "already exists — worth re-running before a start, since the machine may have "
    "changed since it was created.",
)
async def campaign_preflight(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    body = PreflightRequest(
        engine=campaign.engine,
        image=campaign.image,
        model_path=campaign.model_path,
        served_model_name=campaign.served_model_name,
        machine_names=campaign.machine_names or [],
        node_group=campaign.node_group or "",
        service_port=campaign.service_port,
        extra_volumes=campaign.extra_volumes or {},
        search_space=campaign.search_space or {},
        benchmark_slug=campaign.benchmark_slug or "",
        objective=campaign.objective or {},
        verify_benchmark_slug=campaign.verify_benchmark_slug or "",
        verify_objective=campaign.verify_objective or {},
        dataset_profile=campaign.dataset_profile or "",
        policy_id=campaign.policy_id,
    )
    return await preflight(body, _, session)


@router.post(
    "/{campaign_id}/engine-vocabulary",
    summary="Read the engine image's flags and environment variables now",
    description="Runs the vocabulary probe in the campaign's image on its first machine "
    "(a throwaway container, no cards) and stores what it read. A policy session reads "
    "it by itself when the image has none; this re-reads on demand, e.g. after the "
    "image's tag moved. Takes a minute or more: the engine is imported.",
)
async def read_engine_vocabulary(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    from app.control.engines import model_facts, vocabulary_store
    from app.control.launch.base import LaunchDeferred

    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    names = list(campaign.machine_names or [])
    machine = (
        await session.execute(select(Machine).where(Machine.name.in_(names)))
    ).scalars().first() if names else None
    if machine is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "the campaign names no machine to read on")
    info = MachineInfo.of(machine)
    driver = get_driver(machine.driver or "ssh_docker", cluster_id=machine.cluster_id)
    try:
        fields = await anyio.to_thread.run_sync(
            vocabulary_store.read_image, driver, info, campaign.engine, campaign.image
        )
        model = (
            await anyio.to_thread.run_sync(
                model_facts.read_model, driver, info, campaign.image, campaign.model_path,
                get_settings().engine_vocab_timeout_seconds,
            )
            if campaign.model_path else None
        )
    except LaunchDeferred as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    row = EngineVocabulary(**fields)
    session.add(row)
    if model is not None:
        session.add(ModelConfig(**model))
    await session.commit()
    kinds = [e.get("kind") for e in fields["entries"]]
    return {
        "id": row.id, "status": row.status, "engine_version": row.engine_version,
        "image_digest": row.image_digest, "flags": kinds.count("flag"),
        "env": kinds.count("env"), "notes": row.notes,
        "model": {"status": model["status"], "facts": model["facts"], "notes": model["notes"]}
        if model is not None else None,
    }


@router.get(
    "/{campaign_id}/schedule",
    summary="When this campaign is awake",
    description="The nightly window as declared, plus the occurrence running now and "
    "the next one due — so a reader never has to do the midnight arithmetic themselves.",
)
async def get_schedule(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    schedule = sched.from_campaign(campaign)
    moment = sched.now_utc()
    current = sched.current_window(moment, schedule)
    upcoming = sched.next_window(moment, schedule)
    return {
        "daily_start": campaign.daily_start,
        "daily_end": campaign.daily_end,
        "timezone": campaign.schedule_timezone or sched.DEFAULT_TIMEZONE,
        "schedule_until": campaign.schedule_until,
        "summary": sched.describe(schedule),
        "overnight": bool(schedule and schedule.crosses_midnight),
        "window_start": campaign.window_start,
        "window_end": campaign.window_end,
        "current_window": (
            {"start": current[0], "end": current[1]} if current else None
        ),
        "next_window": (
            {"start": upcoming[0], "end": upcoming[1]} if upcoming else None
        ),
        "finished": sched.is_finished(moment, schedule) if schedule else False,
    }


@router.put(
    "/{campaign_id}/schedule",
    response_model=CampaignOut,
    summary="Set or clear the nightly window",
    description="Takes effect on the next worker tick, tonight included. Clearing both "
    "times removes the schedule and leaves the campaign under manual control.",
)
async def set_schedule(
    campaign_id: int,
    body: CampaignScheduleUpdate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    errors = sched.errors(body.daily_start, body.daily_end, body.schedule_timezone)
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(errors))

    campaign.daily_start = body.daily_start or ""
    campaign.daily_end = body.daily_end or ""
    campaign.schedule_timezone = body.schedule_timezone or ""
    campaign.schedule_until = body.schedule_until
    if body.window_start is not None or body.window_end is not None:
        campaign.window_start = body.window_start
        campaign.window_end = body.window_end

    schedule = sched.from_campaign(campaign)
    if schedule is not None and campaign.status == CampaignStatus.DRAFT.value:
        # Giving a draft a clock is how you start it; requiring a separate
        # Start press afterwards is the manual step this replaces.
        campaign.status = CampaignStatus.SCHEDULED.value
    elif schedule is None and campaign.status == CampaignStatus.SCHEDULED.value:
        # Nothing left to wake it. Pause rather than draft: it may already have
        # candidates and results, which a draft never does.
        campaign.status = CampaignStatus.PAUSED.value

    session.add(
        Event(
            actor=user.username,
            kind="campaign_schedule_changed",
            campaign_id=campaign.id,
            payload={"summary": sched.describe(schedule), "status": campaign.status},
        )
    )
    await session.commit()
    await session.refresh(campaign)
    return await _campaign_out(session, campaign)


# What "until it is done or stopped" means in a window: far beyond any search,
# and still an end, since the loop's deadlines all read the window.
_FORCE_START_MAX_HOURS = 720


class ForceStartRequest(BaseModel):
    hours: int | None = Field(
        None, ge=1, le=_FORCE_START_MAX_HOURS,
        description="How long to run outside the schedule. Empty: until the search "
        "is done or someone stops it.",
    )


def _require_search_time(campaign: Campaign, hours: int) -> None:
    """409 when a policy night of `hours` would have no time to search.

    The end of the window is held back to validate the contenders; a window
    no longer than that, plus one launch, finalizes the policy the moment it
    starts, and the campaign ends "done" with nothing run. Before any run has
    come up, each launch is budgeted the whole model load limit, which is
    what makes the hold-back long.
    """
    reserve = policy_lifecycle.reserve_minutes(campaign, None)
    per_launch = policy_lifecycle.contender_minutes(campaign)
    if hours * 60 >= reserve + per_launch:
        return
    _, startup = policy_lifecycle.contender_parts(campaign)
    knobs = policy_lifecycle.settings_of(campaign)
    if knobs.validation_reserve_minutes is not None:
        made_of = "policy_settings.validation_reserve_minutes"
    else:
        made_of = (
            f"{policy_lifecycle.validation_rounds(campaign, None)} validation launch(es) "
            f"of about {per_launch} min, {startup} min of each loading the model"
        )
        if knobs.model_startup_minutes is None and timing.startup_minutes(campaign) is None:
            made_of += " (the model load limit, until a run of this campaign has come up)"
    need = -(-(reserve + per_launch) // 60)
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        f"a {hours} h window leaves no time to search: its last {reserve} min are held "
        f"back for validation ({made_of}). Start it for at least {need} h, or set "
        "policy_settings.model_startup_minutes or validation_reserve_minutes to what "
        "this model needs.",
    )


@router.post(
    "/{campaign_id}/force-start",
    response_model=CampaignOut,
    summary="Run now, ignoring the schedule",
    description="Starts a campaign outside its nightly window and holds it open for "
    "`hours`, or until it is done or stopped. Without this, setting a scheduled "
    "campaign to active is undone on the next tick — the clock would put it straight "
    "back to sleep.",
)
async def force_start(
    campaign_id: int,
    body: ForceStartRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")

    now = datetime.now(UTC)
    until = now + timedelta(hours=body.hours or _FORCE_START_MAX_HOURS)
    if campaign.policy_id:
        _require_search_time(campaign, body.hours or _FORCE_START_MAX_HOURS)
    campaign.status = CampaignStatus.ACTIVE.value
    campaign.override_until = until
    # The window the rest of the loop reads. Writing it here is what makes the
    # override real: `_window_allows_new_run` and the hard cutoff both work off
    # these two fields and know nothing about overrides.
    campaign.window_start = now
    campaign.window_end = until
    session.add(
        Event(
            actor=user.username,
            kind="campaign_force_started",
            campaign_id=campaign.id,
            payload={"until": until.isoformat(), "hours": body.hours},
        )
    )
    await session.commit()
    await session.refresh(campaign)
    return await _campaign_out(session, campaign)


class ValidateRequest(BaseModel):
    configs: list[dict[str, Any]] = Field(
        min_length=1, max_length=10,
        description="The configs to validate, best first: each as the campaign's "
        "candidates write it (what differs from production).",
    )
    machine: str = Field(description="The leased machine to measure them on.")
    hours: int = Field(8, ge=1, le=_FORCE_START_MAX_HOURS,
                       description="How long the validation may take.")
    benchmark_slug: str = Field(
        "", description="The benchmark to validate with, e.g. one that adds a quality "
        "suite to the campaign's workload. Empty: the campaign's validation benchmark.")
    quality_tasks: list[str] = Field(default_factory=lambda: ["gpqa_diamond"])
    quality_metrics: list[str] | None = Field(
        None, description="Explicit accuracy references, e.g. bfcl_v4/accuracy[overall].")
    quality_max_drop: float | None = Field(
        None, ge=0, le=100,
        description="Points a config may score below production on each quality task. "
        "Empty: no quality floor.")


@router.post(
    "/{campaign_id}/validate",
    response_model=CampaignOut,
    summary="Validate chosen configs now",
    description="Measures the given configs, and production next to them, the way a "
    "policy session's contenders are validated at the end of a night: launched by the "
    "platform from their spec, on the given machine, with the validation benchmark. "
    "Their results land in this campaign. For a policy campaign whose session ended "
    "before its contenders were validated, or whose contenders were not the ones worth "
    "keeping. No search runs.",
)
async def validate_configs(
    campaign_id: int,
    body: ValidateRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    from app import quality
    from app.control.search import CandidateConfig
    from app.measures.refs import RefError, parse

    if body.quality_metrics is not None:
        try:
            if not body.quality_metrics:
                raise ValueError("quality_metrics must not be empty")
            for metric in body.quality_metrics:
                ref = parse(metric)
                if ref.measure != "accuracy" or not ref.scenario:
                    raise ValueError("quality_metrics must name a module's accuracy measure")
        except (ValueError, RefError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    if campaign.owner_id != user.id and user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "not your campaign")
    if not campaign.policy_id:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "validation runs in a policy session; this campaign has no policy")
    live = (await session.execute(select(PolicySession.id).where(
        PolicySession.campaign_id == campaign.id,
        PolicySession.status.not_in([s.value for s in TERMINAL_SESSION_STATES]),
    ))).first()
    if live is not None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"policy session {live[0]} is still live; stop it first")
    machine = (await session.execute(
        select(Machine).where(Machine.name == body.machine))).scalars().first()
    if machine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no machine {body.machine}")
    if machine.lease_state != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, f"{body.machine} is not leased")

    if body.benchmark_slug.strip():
        campaign.verify_benchmark_slug = body.benchmark_slug.strip()
        campaign.verify_top_k = max(campaign.verify_top_k or 0, len(body.configs))
    if body.quality_max_drop is not None:
        base = dict(campaign.verify_objective or campaign.objective or {})
        # Replace the quality floors; keep every other redline (a latency
        # guardrail relative to production included).
        kept = [r for r in base.get("redlines") or []
                if not (r.get("relative_to") and "factor" not in r)]
        base["redlines"] = kept + quality.quality_floor(
            body.quality_tasks, body.quality_max_drop / 100, metrics=body.quality_metrics)
        campaign.verify_objective = base

    # The campaign's node pin names the nodes it searched on, and a run's pod
    # follows it over the machine's own selector: kept, these would run on
    # the old node, not on the machine asked for. The machine places them.
    unpinned = list(campaign.node_names or [])
    campaign.node_names = []

    now = datetime.now(UTC)
    until = now + timedelta(hours=body.hours)
    campaign.status = CampaignStatus.ACTIVE.value
    campaign.override_until = until
    campaign.window_start = now
    campaign.window_end = until
    # A session of this window, already VALIDATING: the worker opens no search
    # session for the window, and validates these as it would a night's
    # contenders, production first.
    policy_session = PolicySession(
        campaign_id=campaign.id,
        policy_id=campaign.policy_id,
        machine_id=machine.id,
        window_start=now,
        status=PolicySessionStatus.VALIDATING.value,
        gpu_indices=list(range(machine.gpu_count or 0)),
        ports=[],
        started_at=now,
    )
    session.add(policy_session)
    await session.flush()
    for rank, config in enumerate(body.configs, start=1):
        session.add(PolicyContender(
            session_id=policy_session.id,
            campaign_id=campaign.id,
            rank=rank,
            launch_spec={"engine_args": dict(config)},
            config_hash=CandidateConfig(engine_args=dict(config)).hash,
            evidence={"source": "operator", "by": user.username},
        ))
    session.add(Event(
        actor=user.username, kind="campaign_validation_started", campaign_id=campaign.id,
        payload={"session_id": policy_session.id, "configs": len(body.configs),
                 "machine": machine.name, "until": until.isoformat(),
                 "benchmark": campaign.verify_benchmark_slug,
                 "quality_max_drop": body.quality_max_drop, "unpinned_nodes": unpinned},
    ))
    await session.commit()
    await session.refresh(campaign)
    return await _campaign_out(session, campaign)


@router.post(
    "/{campaign_id}/force-stop",
    response_model=CampaignOut,
    summary="Stop now, including runs in flight",
    description="Pauses the campaign and kills its live runs on the next worker tick, "
    "losing their measurements. Plain Pause is gentler: it stops new runs and lets the "
    "current ones finish.",
)
async def force_stop(
    campaign_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")

    if campaign.policy_id:
        live = (
            await session.execute(
                select(PolicySession).where(
                    PolicySession.campaign_id == campaign_id,
                    PolicySession.status.not_in(
                        [s.value for s in TERMINAL_SESSION_STATES]
                    ),
                )
            )
        ).scalars().first()
        # A policy that is searching is told to finalize: it stops exploring and
        # its finalists are still measured inside what remains of the window,
        # and the session ends the campaign. Pausing instead would freeze the
        # container mid-night. A policy that never started (still pending, or
        # launched with no heartbeat yet: say its pod cannot be scheduled) has
        # nothing to measure, and one already finalizing was asked once: both
        # are aborted, and the campaign pauses so no new session starts.
        searching = live is not None and live.first_heartbeat_at is not None and (
            live.status == PolicySessionStatus.SEARCHING.value
            and live.finalize_requested_at is None
        )
        if searching:
            live.finalize_requested_at = datetime.now(UTC)
            session.add(
                Event(
                    actor=user.username, kind="policy_session_finalize_requested",
                    campaign_id=campaign_id,
                    payload={"session_id": live.id, "reason": "force stop"},
                )
            )
            await session.commit()
            await session.refresh(campaign)
            return await _campaign_out(session, campaign)
        if live is not None and live.abort_requested_at is None:
            live.abort_requested_at = datetime.now(UTC)
            session.add(
                Event(
                    actor=user.username, kind="policy_session_abort_requested",
                    campaign_id=campaign_id,
                    payload={"session_id": live.id, "reason": "force stop"},
                )
            )
        # Then the classic pause.

    if campaign.status == CampaignStatus.DONE.value:
        # Already over — the session it was waiting on may have ended it a
        # moment ago. Stop still ends whatever is left running; it never
        # reopens a finished campaign as paused.
        pass
    elif campaign.policy_id and sched.from_campaign(campaign) is None:
        # A one-off policy night has nothing to resume into: its window has one
        # session, and that session is being ended. It is done, as the end of
        # its session would make it anyway.
        campaign.status = CampaignStatus.DONE.value
        session.add(Event(actor=user.username, kind="campaign_done", campaign_id=campaign_id))
    else:
        campaign.status = CampaignStatus.PAUSED.value
    # Cleared, or the next tick would read the override and wake it again.
    campaign.override_until = None

    runs = (
        (
            await session.execute(
                select(Run).where(
                    Run.campaign_id == campaign_id,
                    Run.status.not_in(list(_TERMINAL_RUN_VALUES)),
                )
            )
        )
        .scalars()
        .all()
    )
    for run in runs:
        # The same request path the Stop button uses: the API never touches a
        # machine, so the teardown happens where every other teardown happens.
        session.add(
            Event(actor=user.username, kind="stop_requested", run_id=run.id,
                  campaign_id=campaign_id, payload={"reason": "force stop"})
        )
    session.add(
        Event(actor=user.username, kind="campaign_force_stopped",
              campaign_id=campaign_id, payload={"runs_stopped": len(runs)})
    )
    await session.commit()
    await session.refresh(campaign)
    return await _campaign_out(session, campaign)


@router.post("/{campaign_id}/retry-failed")
async def retry_failed(
    campaign_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Re-queue candidates whose runs all failed (e.g. after a platform fix).
    Candidates with a successful or still-live run are left alone."""
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")

    candidates = (
        (await session.execute(select(Candidate).where(Candidate.campaign_id == campaign_id)))
        .scalars()
        .all()
    )
    runs = (
        (await session.execute(select(Run).where(Run.campaign_id == campaign_id))).scalars().all()
    )
    runs_by_candidate: dict[int, list[Run]] = {}
    for run in runs:
        runs_by_candidate.setdefault(run.candidate_id, []).append(run)

    retried = 0
    for candidate in candidates:
        if candidate.status != "exhausted":
            continue
        if is_baseline_candidate(candidate):
            # A canary is not a candidate. Re-queuing one puts production's
            # config into the experiment queue, where the scheduler would
            # relaunch it on our GPUs. Retrying the canary is what restarting
            # the campaign does.
            continue
        candidate_runs = runs_by_candidate.get(candidate.id, [])
        if any(r.status == "succeeded" for r in candidate_runs):
            continue
        if any(r.status not in ("succeeded", "failed", "killed") for r in candidate_runs):
            continue  # still live
        candidate.status = "valid"
        retried += 1

    if retried and campaign.status == CampaignStatus.DONE.value:
        campaign.status = CampaignStatus.ACTIVE.value
    session.add(
        Event(
            actor=user.username,
            kind="candidates_retried",
            campaign_id=campaign_id,
            payload={"count": retried},
        )
    )
    await session.commit()
    return {"retried": retried}


@router.get("/{campaign_id}/candidates", response_model=list[CandidateOut])
async def list_candidates(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    campaign = await session.get(Campaign, campaign_id)
    candidates = (
        (
            await session.execute(
                select(Candidate).where(Candidate.campaign_id == campaign_id).order_by(Candidate.id)
            )
        )
        .scalars()
        .all()
    )
    # cards_used is the scheduler's own function: what the packing policy reads
    # is what the UI shows, rather than a second tp×dp×pp implementation.
    return [
        CandidateOut.model_validate(c).model_copy(
            update={"cards": 0 if is_in_place_baseline(c) else (
                        config_cards(campaign, c.config) if campaign else cards_used(c.config)),
                    "is_baseline": is_baseline_candidate(c)}
        )
        for c in candidates
    ]


@router.get("/{campaign_id}/runs", response_model=list[RunOut])
async def list_campaign_runs(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    return (
        (
            await session.execute(
                select(Run)
                .options(selectinload(Run.candidate))  # RunOut.stage reads it
                .where(Run.campaign_id == campaign_id)
                .order_by(Run.id.desc())
            )
        )
        .scalars()
        .all()
    )


@router.get(
    "/{campaign_id}/activity",
    response_class=PlainTextResponse,
    summary="What the platform did for this campaign",
    description="One line per recorded step, oldest first, times in UTC: runs placed and "
    "ended, stops asked for, a policy's requests. There even when a container printed "
    "nothing or never started.",
)
async def campaign_activity(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
    limit: int = 5000,
):
    if await session.get(Campaign, campaign_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")
    run_ids = select(Run.id).where(Run.campaign_id == campaign_id)
    events = (
        await session.execute(
            select(Event)
            .where((Event.campaign_id == campaign_id) | Event.run_id.in_(run_ids))
            .order_by(Event.id.desc())
            .limit(limit)
        )
    ).scalars().all()
    return render_activity(reversed(events)) or "(nothing recorded yet)"


@router.get("/{campaign_id}/report", response_class=PlainTextResponse)
async def campaign_report(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """The morning report: what beat production, what broke, what to do next.
    Markdown, meant to be pasted into chat or a ticket."""
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")

    runs = (
        (
            await session.execute(
                select(Run)
                .options(selectinload(Run.candidate))
                .where(Run.campaign_id == campaign_id)
                .order_by(Run.id)
            )
        )
        .scalars()
        .all()
    )
    results = (
        (
            await session.execute(
                select(Result)
                .where(Result.run_id.in_([r.id for r in runs] or [0]), Result.source == "llmbench")
                .order_by(Result.id)
            )
        )
        .scalars()
        .all()
    )
    machines = {
        m.id: m for m in (await session.execute(select(Machine))).scalars().all()
    }
    return render_campaign_report(
        campaign=campaign,
        runs=list(runs),
        results_by_run={r.run_id: r for r in results},  # last wins
        machines=machines,
    )


@router.get("/{campaign_id}/parity")
async def config_parity(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """How this campaign's config differs from production's, as recorded on
    Baselines for its model, engine and card type — the reference that
    matters, since an engine default is not what production runs."""
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")

    machines = (await session.execute(select(Machine))).scalars().all()
    allowed = campaign.machine_names or []
    card_type = next(
        (m.gpu_type for m in machines if (not allowed or m.name in allowed) and m.gpu_type), ""
    )
    production = await session.run_sync(
        lambda db: resolve_baseline(db, campaign.served_model_name, campaign.engine, card_type)
    )
    if production is None:
        return {"baseline_id": None, "missing": []}
    base = (campaign.search_space or {}).get("base") or {}
    config = {**base, **dict.fromkeys(swept_keys(campaign.search_space or {}))}
    return {"baseline_id": production.id,
            "missing": missing_flags(config, production.engine_args)}


@router.get("/{campaign_id}/leaderboard", response_model=list[LeaderboardEntry])
async def leaderboard(
    campaign_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Successful runs ranked by objective target metric (fallback: LLMBench
    score_total)."""
    campaign = await session.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such campaign")

    rows = (
        await session.execute(
            select(Run, Candidate, Result)
            .options(selectinload(Run.launch))
            .join(Candidate, Run.candidate_id == Candidate.id)
            .join(Result, Result.run_id == Run.id)
            .where(
                Run.campaign_id == campaign_id,
                Run.status == "succeeded",
                Result.source == "llmbench",
            )
        )
    ).all()
    # The ordering itself lives in app/evaluation/ranking.py, because the
    # auto-promotion pass in the worker has to agree with this board about who
    # won — it opens a merge request for whatever is at the top of it.
    return leaderboard_entries(campaign, list(rows))
