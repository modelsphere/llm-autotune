"""Baseline Hub: submitted baseline configs, run once by the platform, measured
by LLMBench, and ranked per model.

The router owns intake and reads; the worker-side controller
(orchestrator/baseline_hub.py) owns everything that touches a machine. A
submission's engine config is ONE normalized snake_case dict — entered field by
field, or compiled from a pasted `sglang serve`/`vllm serve` command — and
flags the platform has never heard of ride along as ordinary keys, so a new
engine version needs no schema change here.

Auth is `get_principal`, not `get_current_user`: submissions are expected from
service keys (an LLM agent evolving baselines) as much as from the browser.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
from app.plugin_api import (
    Baseline,
    BFCLSweepPlan,
    Campaign,
    Job,
    LLMBenchClient,
    MachineInfo,
    Node,
    Pool,
    Principal,
    Run,
    baseline_engine_args,
    benchmark_reference,
    cards_used,
    catalog_payload,
    config_hash,
    evaluation_rules_missing,
    file_digests,
    gang_blockers,
    gang_lease_warnings,
    get_async_session,
    get_driver,
    get_principal,
    get_settings,
    known_flags,
    machine_warnings,
    normalize_args,
    parse_launch_command,
    record_event,
    require_admin_principal,
    resolve_gang_candidates,
    sort_key,
)
from app.plugin_api import preflight as pf
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub import configs as hub_configs
from autotune_hub import recipe_rules, recipes
from autotune_hub.api.contest_token import token_enc_of
from autotune_hub.images import match_image, resolve_track_image, suggest_image
from autotune_hub.launch import launch_config_of
from autotune_hub.models import (
    TERMINAL_SUBMISSION_STATES,
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
    BaselineTrackStatus,
)
from autotune_hub.publications import find_track
from autotune_hub.schemas import (
    BaselineLeaderboardRow,
    BaselineMeasurementOut,
    BaselineResubmit,
    BaselineSubmissionCreate,
    BaselineSubmissionDetailOut,
    BaselineSubmissionOut,
    HubEntryInput,
)

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub"])

_ALLOWED_ENGINES = {"sglang", "vllm"}
_TERMINAL = {s.value for s in TERMINAL_SUBMISSION_STATES}


# ------------------------------------------------------------------- intake


def _resolved_args(
    engine: str, engine_args: dict, command: str, *, parsed: dict | None = None,
) -> dict:
    """The one normalized dict: an explicit dict wins, else the pasted command
    is compiled. Placement flags (model path, port, cards…) are stripped — they
    are separate submission fields, not tuning knobs. Either way the keys are
    canonicalized (alias spellings fold, --no-x parse artifacts become
    x: false), so a hand-typed `tensor_parallel_size` and a pasted `--tp`
    store as the same config."""
    if engine_args:
        args = dict(engine_args)
    elif parsed is not None:
        # Use the same Docker split and short flags as the preview.
        args = parsed["engine_args"]
    elif command:
        args = baseline_engine_args(command)
    else:
        return {}
    return normalize_args(engine, args)[0]


def _require_cards_match(engine_args: dict, gpu_count: int, machine_count: int = 1) -> None:
    """The config's world size must equal the hardware ask.

    `gpu_count` is PER MACHINE: a single-node ask is the whole world, and a
    gang's ask is `gpu_count × machine_count` — the one relation the launch holds
    the ask to.
    """
    world = cards_used(engine_args)
    nodes = max(1, machine_count)
    expected = gpu_count * nodes
    if world != expected:
        across = "card(s)" if nodes == 1 else f"card(s) across {nodes} machines"
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"the config occupies {world} {across} (tp×dp×pp) but the hardware "
            f"ask says {gpu_count} per machine × {nodes} = {expected} — make them "
            "agree, the launch will hold the ask to what the config actually uses",
        )


def _require_engine_supports_nodes(engine: str, machine_count: int) -> None:
    """vLLM multi-node is a different bootstrap (a Ray head plus workers, or
    external_launcher) the platform does not have; refuse it statically rather
    than spend a window discovering the gap at launch."""
    if max(1, machine_count) > 1 and engine != "sglang":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{engine} multi-node deployment is not supported yet; use sglang "
            "for a node group",
        )


async def _track_resources(
    session: AsyncSession, track: BaselineTrack, engine: str, engine_args: dict,
    machine_count: int, entry_recipe: recipes.EntryRecipe | None,
) -> tuple[int, int]:
    """Return nodes and cards per node for preflight, entry and resubmission."""
    if entry_recipe is not None:
        nodes, per_node = entry_recipe.nodes, entry_recipe.gpus_per_node
        cards = nodes * per_node
    else:
        nodes = max(1, machine_count)
        _require_engine_supports_nodes(engine, nodes)
        cards = cards_used(engine_args)
        if cards % nodes:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"the config occupies {cards} cards (tp×dp×pp), which does not divide "
                f"across {nodes} machines",
            )
        per_node = cards // nodes
    widest = (
        await session.execute(
            select(func.max(Node.gpu_count))
            .join(Pool, Pool.id == Node.pool_id)
            .where(Pool.gpu_type == track.gpu_type)
        )
    ).scalar() or 0
    if entry_recipe is not None and cards > widest:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"the recipe's pods claim {cards} cards, but the widest {track.gpu_type} "
            f"machine has {widest}",
        )
    if entry_recipe is None and per_node > widest:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"the config occupies {cards} cards (tp×dp×pp) = {per_node} per machine, "
            f"but the widest {track.gpu_type} machine has {widest}",
        )
    return nodes, per_node


async def _standalone_pin(slug: str) -> dict:
    """Resolve the configured default once, before a free-form entry waits for hardware."""
    from autotune_hub.benchmark_binding import BenchmarkBinder, BindingError

    slug = slug or get_settings().llmbench_benchmark_slug
    try:
        held = await anyio.to_thread.run_sync(BenchmarkBinder().get, slug)
    except BindingError as exc:
        raise HTTPException(502, "Cannot verify the LLMBench definition") from exc
    if not held or not held.get("config_hash") or not held.get("id"):
        raise HTTPException(409, "No verifiable benchmark for this entry")
    pin = benchmark_reference({**held, "slug": slug})
    if evaluation_rules_missing(pin):
        raise HTTPException(
            422, "A measurement-only benchmark needs frozen evaluation rules. "
            "Submit the configuration through a track that defines those rules.",
        )
    return pin


def _track_entry_pin(track: BaselineTrack, scan: dict) -> dict:
    pin = track.entry_pin(scan)
    if evaluation_rules_missing(pin):
        raise HTTPException(
            409, "This track is missing its evaluation objective. "
            "Ask the track administrator to set the ranking metric before submitting.",
        )
    return pin


def _benchmark_catalog() -> dict[str, list[str]] | None:
    return pf.benchmark_catalog(LLMBenchClient())


async def _require_benchmark_can_report(slug: str, target_metric: str) -> None:
    """422 when the chosen benchmark can never report the ranking metric —
    otherwise every run completes, scores None, and the morning reads
    "nothing measured" with no error anywhere. Skipped (never a blocker) when
    the benchmark platform cannot be asked right now."""
    if not slug and not target_metric:
        return
    catalog = await anyio.to_thread.run_sync(_benchmark_catalog)
    if catalog is None:
        return
    check = pf.benchmark_check("benchmark", "Benchmark", slug, catalog, target_metric)
    if check.status == pf.FAIL:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{check.detail}. {check.hint}".strip(),
        )


def _objective_of(target_metric: str) -> dict:
    """Resolved once at submit so the existing pipeline scores the result. No
    target metric declared = an empty objective: the run is then ranked by the
    benchmark's own score, which is the honest fallback for a benchmark whose
    modules we do not second-guess. Deliberately no redlines: those live on
    the benchmark itself, and the measurement freezes the benchmark's own
    thresholds and verdicts (module_reports)."""
    return {"target_metric": target_metric} if target_metric else {}


@router.post("/parse")
async def parse_command(
    body: dict,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Compile a pasted deployment — a whole `docker run` line or a bare serve
    command — into the submission's structured fields, for a live preview.

    The docker layer is never stored: env and volumes become the fields every
    substrate understands, platform-set flags (--gpus, --network, --ipc, …)
    are reported as dropped, and anything that could not carry over lands in
    `warnings` — pasted config must never silently fail to transfer. Unknown
    ENGINE flags come through as ordinary keys, split known/unknown for the
    editor's badges. No row is written."""
    parsed = parse_launch_command(str(body.get("command") or ""))
    track_report = None
    track_slug = str(body.get("track") or "").strip()
    if track_slug:
        track = await session.run_sync(lambda db: find_track(db, track_slug))
        if track is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no track {track_slug!r}")
        track_report = _apply_track(parsed, track)
    catalog = known_flags(parsed["engine"])
    keys = sorted(parsed["engine_args"])
    return {
        **parsed,
        "cards": cards_used(parsed["engine_args"]),
        "known_keys": [k for k in keys if k in catalog],
        "unknown_keys": [k for k in keys if k not in catalog],
        "track": track_report,
    }


def _apply_track(parsed: dict, track: BaselineTrack) -> dict:
    """Track mode for the preview: what the track fixes overrides the paste,
    and the report says so. The image is matched against the verified list
    (exact) with at most a suggestion for a near miss — the submitter picks;
    the platform never swaps a registry on its own."""
    replaced = []
    if parsed["model_path"] and parsed["model_path"] != track.model_path:
        replaced.append(
            f"model path {parsed['model_path']} → {track.model_path} (fixed by the track)"
        )
    parsed["model_path"] = track.model_path
    if parsed["served_model_name"] and parsed["served_model_name"] != track.served_model_name:
        replaced.append(
            f"served model name {parsed['served_model_name']} → {track.served_model_name} "
            "(fixed by the track)"
        )
    parsed["served_model_name"] = track.served_model_name
    verified = match_image(track.images or [], parsed["image"])
    suggestion = None if verified else suggest_image(track.images or [], parsed["image"])
    if verified:
        if parsed["engine"] and parsed["engine"] != verified["engine"]:
            raise HTTPException(422, "command engine conflicts with the track image")
        parsed["engine"] = str(verified["engine"])
    parsed["warnings"] = [
        w for w in parsed["warnings"]
        # the track's path is a host path, so the "no -v mounts it" question is moot
        if not w.startswith("model path ")
    ]
    return {
        "slug": track.slug,
        "image_verified": verified is not None,
        "image_suggestion": str(suggestion["image"]) if suggestion else "",
        "verified_images": list(track.images or []),
        "replaced": replaced,
    }


@router.get("/flag-catalog")
async def flag_catalog(_: Principal = Depends(get_principal)):
    """The advisory flag catalog per engine — each flag's canonical key, kind
    (value vs switch), accepted aliases and CLI spelling — for the editor's
    badges, alias folding and toggle rendering. Unknown is a badge, never a
    rejection."""
    return {"engines": catalog_payload()}


@router.post("/submissions", response_model=BaselineSubmissionOut)
async def create_submission(
    body: BaselineSubmissionCreate,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The free-form path: any image or weights path with a native-scoring benchmark. Admin
    only since tracks exist — everyone else enters a track
    (POST /baseline-hub/tracks/{slug}/submissions), where those are fixed.
    Kept for operations and the GPU-free mock end-to-end."""
    if body.engine not in _ALLOWED_ENGINES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "engine must be sglang|vllm"
        )
    engine_args = _resolved_args(body.engine, body.engine_args, body.command)
    if not engine_args:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "give engine_args, or a command to parse them from",
        )
    _require_engine_supports_nodes(body.engine, body.machine_count)
    _require_cards_match(engine_args, body.gpu_count, body.machine_count)
    pin = await _standalone_pin(body.benchmark_slug)
    await _require_benchmark_can_report(body.benchmark_slug, body.target_metric)
    submission = BaselineSubmission(
        benchmark_pin=pin,
        name=body.name,
        served_model_name=body.served_model_name,
        model_path=body.model_path,
        engine=body.engine,
        image=body.image,
        engine_args=engine_args,
        extra_env=dict(body.extra_env),
        extra_volumes=dict(body.extra_volumes),
        service_port=body.service_port,
        precision=body.precision,
        gpu_type=body.gpu_type,
        gpu_count=body.gpu_count,
        machine_count=body.machine_count,
        share_machine=body.share_machine,
        benchmark_slug=pin["id"],
        objective=_objective_of(body.target_metric),
        max_run_minutes=body.max_run_minutes,
        notes=body.notes,
        created_by=principal.user.id,
        created_by_name=principal.actor,
    )
    session.add(submission)
    record_event(
        session,
        "baseline_submission_created",
        plugin="hub",
        actor=principal.actor,
        payload={"model": body.served_model_name, "hardware":
                     f"{body.gpu_count}x{body.gpu_type or 'any'}"
                     + (f" ×{body.machine_count} nodes" if body.machine_count > 1 else "")},
    )
    await session.flush()
    await session.run_sync(lambda sync: hub_configs.link_entry(sync, submission))
    await session.commit()
    await session.refresh(submission)
    reasons = await _queued_reasons(session, [submission])
    return _out(submission, **reasons.get(submission.id, {}))


# -------------------------------------------------------------------- reads


def _llmbench_url(submission_id: str) -> str:
    """The benchmark platform's own page for a submission — the API base with
    its /api suffix dropped is the web UI. Empty when there is nothing to link
    (no id recorded, or no base configured)."""
    if not submission_id:
        return ""
    base = (get_settings().llmbench_base_url or "").rstrip("/")
    if not base:
        return ""
    base = base.removesuffix("/api")
    return f"{base}/submissions/{submission_id}"


def _measurement_out(m: BaselineMeasurement) -> BaselineMeasurementOut:
    return BaselineMeasurementOut.model_validate(m).model_copy(
        update={"llmbench_url": _llmbench_url(m.llmbench_submission_id)}
    )


def file_digests_out(files: dict[str, str] | None) -> dict[str, dict[str, Any]]:
    """An entry's files as a reader compares them: by path, digest and size."""
    return {
        path: {"sha256": digest, "bytes": len((files or {})[path].encode("utf-8"))}
        for path, digest in file_digests(files).items()
    }


def _out(
    sub: BaselineSubmission,
    runner_status: str = "",
    run: Run | None = None,
    measurement: BaselineMeasurement | None = None,
    track_slug: str = "",
    queued_reason: str = "",
    queue_ahead: list[str] | None = None,
    warnings: list[str] | None = None,
) -> BaselineSubmissionOut:
    return BaselineSubmissionOut.model_validate(sub).model_copy(
        update={
            "files": file_digests_out(sub.files),
            "warnings": list(warnings or []),
            "cards": cards_used(sub.engine_args or {}),
            "track_slug": track_slug,
            # What measures it: its job, or (from before jobs) its campaign.
            "job_status": runner_status if sub.job_id else "",
            "campaign_status": runner_status if not sub.job_id else "",
            "run_id": run.id if run is not None else None,
            "run_status": run.status if run is not None else "",
            "queued_reason": queued_reason,
            "queue_ahead": list(queue_ahead or []),
            "latest_measurement": (
                _measurement_out(measurement) if measurement is not None else None
            ),
        }
    )


async def _queued_reasons(
    session: AsyncSession, subs: list
) -> dict[int, dict]:
    """`submission_id -> {queued_reason, queue_ahead}`, for the QUEUED ones only:
    why it is not placed, and who the machine queue serves before it.

    Only queued submissions are asked: a running or terminal one has no
    question to answer, and the gates are the same ones the worker applies, so
    asking about all of them would be doing the worker's job on the API path
    for nothing.
    """
    from autotune_hub.orchestrator import controller as bh
    from autotune_hub.orchestrator import queue as mq

    queued = [
        s for s in subs if s.status == BaselineSubmissionStatus.QUEUED.value
    ]
    if not queued:
        return {}

    def reasons(sync_session) -> dict[int, dict]:
        return {
            s.id: {
                "queued_reason": bh.queued_reason(sync_session, s),
                "queue_ahead": mq.ahead_of(sync_session, s, mq.usable_for(sync_session, s)),
            }
            for s in queued
        }

    return await session.run_sync(reasons)


async def _runner_statuses(session: AsyncSession, subs: list) -> dict[int, str]:
    """`submission_id -> status` of what measures it: its job, or (an entry
    from before jobs) its hidden campaign."""
    jobs = {s.job_id: s.id for s in subs if s.job_id}
    campaigns = {s.campaign_id: s.id for s in subs if s.campaign_id and not s.job_id}
    out: dict[int, str] = {}
    if jobs:
        rows = (await session.execute(
            select(Job.id, Job.status).where(Job.id.in_(list(jobs)))
        )).all()
        out.update({jobs[job_id]: status for job_id, status in rows})
    if campaigns:
        rows = (await session.execute(
            select(Campaign.id, Campaign.status).where(Campaign.id.in_(list(campaigns)))
        )).all()
        out.update({campaigns[campaign_id]: status for campaign_id, status in rows})
    return out


async def _track_slugs(session: AsyncSession, subs: list) -> dict[int, str]:
    ids = {s.track_id for s in subs if s.track_id}
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(BaselineTrack.id, BaselineTrack.slug).where(BaselineTrack.id.in_(ids))
        )
    ).all()
    return dict(rows)


@router.get("/my-track-slugs")
async def my_track_slugs(
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    query = (
        select(BaselineTrack.slug)
        .join(BaselineSubmission, BaselineSubmission.track_id == BaselineTrack.id)
        .where(BaselineSubmission.created_by == principal.user.id)
        .distinct()
        .order_by(BaselineTrack.slug)
    )
    return {"track_slugs": (await session.scalars(query)).all()}


# Keep the old drawer's `!track_slug` semantics for pre-existing orphaned rows.
_WITHOUT_TRACK = ~select(BaselineTrack.id).where(
    BaselineTrack.id == BaselineSubmission.track_id
).exists()


@router.get("/legacy-submission-count")
async def legacy_submission_count(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    count = await session.scalar(select(func.count(BaselineSubmission.id)).where(_WITHOUT_TRACK))
    return {"count": count}


@router.get("/legacy-submissions")
async def list_legacy_submissions(
    before: int | None = Query(None, gt=0, le=2**31 - 1),
    limit: int = Query(25, ge=1, le=100),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    sub = BaselineSubmission
    query = (
        select(sub.id, sub.name, sub.version, sub.notes, sub.served_model_name, sub.engine,
               sub.benchmark_slug, sub.gpu_type, sub.gpu_count, sub.status,
               sub.created_at, sub.created_by_name)
        .where(_WITHOUT_TRACK)
        .order_by(sub.id.desc())
    )
    if before is not None:
        query = query.where(sub.id < before)
    found = (await session.execute(query.limit(limit + 1))).mappings().all()
    rows = found[:limit]
    if not rows:
        return {"items": [], "next_cursor": None}
    queued_ids = [row.id for row in rows if row.status == BaselineSubmissionStatus.QUEUED.value]
    reasons = {}
    if queued_ids:
        queued = (await session.scalars(select(sub).where(sub.id.in_(queued_ids)))).all()
        reasons = await _queued_reasons(session, list(queued))
    measurement = BaselineMeasurement
    latest_ids = (
        select(func.max(measurement.id))
        .where(measurement.submission_id.in_([row.id for row in rows]))
        .group_by(measurement.submission_id)
    )
    latest = {
        row.submission_id: {
            "passed": row.passed, "objective_value": row.objective_value, "score": row.score,
        }
        for row in await session.execute(
            select(measurement.submission_id, measurement.passed,
                   measurement.objective_value, measurement.score)
            .where(measurement.id.in_(latest_ids))
        )
    }
    return {
        "items": [
            {
                **row,
                "queued_reason": "", "queue_ahead": [],
                **reasons.get(row.id, {}),
                "latest_measurement": latest.get(row.id),
            }
            for row in rows
        ],
        "next_cursor": rows[-1].id if len(found) > limit else None,
    }


@router.get("/submission-options")
async def submission_options(
    q: str = Query("", max_length=128),
    track_id: int | None = Query(None, gt=0, le=2**31 - 1),
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    sub = BaselineSubmission
    query = select(sub.id, sub.name, sub.version, sub.status).order_by(sub.id.desc()).limit(50)
    if track_id is not None:
        query = query.where(sub.track_id == track_id)
    q = q.strip()
    if q:
        name_matches = sub.name.icontains(q, autoescape=True)
        ident = q.removeprefix("#")
        if ident.isascii() and ident.isdecimal() and len(ident) <= 10 and int(ident) <= 2**31 - 1:
            id_matches = sub.id == int(ident)
            query = query.where(id_matches if q.startswith("#") else or_(id_matches, name_matches))
        else:
            query = query.where(name_matches)
    return [dict(row) for row in (await session.execute(query)).mappings()]


@router.get("/submissions", response_model=list[BaselineSubmissionOut])
async def list_submissions(
    served_model_name: str = "",
    status_filter: str = "",
    track_id: int | None = None,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    query = select(BaselineSubmission).order_by(BaselineSubmission.id.desc())
    if served_model_name:
        query = query.where(BaselineSubmission.served_model_name == served_model_name)
    if status_filter:
        query = query.where(BaselineSubmission.status == status_filter)
    if track_id is not None:
        query = query.where(BaselineSubmission.track_id == track_id)
    subs = (await session.execute(query)).scalars().all()
    statuses = await _runner_statuses(session, list(subs))
    slugs = await _track_slugs(session, list(subs))
    reasons = await _queued_reasons(session, list(subs))
    measurements = {
        m.submission_id: m
        for m in (
            await session.execute(
                select(BaselineMeasurement)
                .where(BaselineMeasurement.submission_id.in_([s.id for s in subs] or [0]))
                .order_by(BaselineMeasurement.id)
            )
        ).scalars()
    }
    return [
        _out(s, statuses.get(s.id, ""), None, measurements.get(s.id),
             track_slug=slugs.get(s.track_id or 0, ""),
             **reasons.get(s.id, {}))
        for s in subs
    ]


@router.get("/submissions/{submission_id}", response_model=BaselineSubmissionDetailOut)
async def get_submission(
    submission_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    sub = await session.get(BaselineSubmission, submission_id)
    if sub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such submission")
    runner_status = (await _runner_statuses(session, [sub])).get(sub.id, "")
    run = None
    if sub.job_id or sub.campaign_id:
        owner = (Run.job_id == sub.job_id) if sub.job_id else (
            Run.campaign_id == sub.campaign_id)
        run = (
            await session.execute(select(Run).where(owner).order_by(Run.id.desc()).limit(1))
        ).scalar_one_or_none()
    measurements = (
        (
            await session.execute(
                select(BaselineMeasurement)
                .where(BaselineMeasurement.submission_id == sub.id)
                .order_by(BaselineMeasurement.id)
            )
        )
        .scalars()
        .all()
    )
    latest = measurements[-1] if measurements else None
    slugs = await _track_slugs(session, [sub])
    reasons = await _queued_reasons(session, [sub])
    base = _out(sub, runner_status, run, latest, track_slug=slugs.get(sub.track_id or 0, ""),
                **reasons.get(sub.id, {}))
    return BaselineSubmissionDetailOut(
        **base.model_dump(),
        measurements=[_measurement_out(m) for m in measurements],
    )


# ------------------------------------------------------------ state changes


@router.post("/submissions/{submission_id}/abort", response_model=BaselineSubmissionOut)
async def abort_submission(
    submission_id: int,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    sub = await session.get(BaselineSubmission, submission_id)
    if sub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such submission")
    if sub.status in _TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"already {sub.status}")
    sub.abort_requested_at = datetime.now(UTC)
    if sub.status == BaselineSubmissionStatus.QUEUED.value:
        # Nothing is running yet, so conclude right here. If the worker races
        # us and starts it this very tick, the abort request stands and the
        # controller winds it down on the next one.
        sub.status = BaselineSubmissionStatus.ABORTED.value
        sub.finished_at = datetime.now(UTC)
    record_event(
        session,
        "baseline_submission_abort_requested",
        plugin="hub",
        actor=principal.actor,
        payload={"submission": sub.id},
    )
    await session.commit()
    await session.refresh(sub)
    return _out(sub)


@router.post("/submissions/{submission_id}/resubmit", response_model=BaselineSubmissionOut)
async def resubmit(
    submission_id: int,
    body: BaselineResubmit,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Evolve a baseline: clone with overrides as the next version. The old
    submission and its measurement stay exactly as they were — versions are
    how a baseline changes, rows are never edited."""
    return await resubmit_entry(submission_id, body, principal, session)


def _sweep_plan(
    body: BaselineResubmit | HubEntryInput, old: BaselineSubmission | None,
) -> BFCLSweepPlan | None:
    """Both preflight and submission resolve an omitted scan from the original entry."""
    if "bfcl_sweep" in body.model_fields_set or not old or not old.bfcl_sweep:
        return body.bfcl_sweep
    try:
        return BFCLSweepPlan.model_validate(
            {k: v for k, v in old.bfcl_sweep.items() if k in BFCLSweepPlan.model_fields}
        )
    except ValidationError:
        raise HTTPException(
            409, "Cannot reuse the BFCL plan. Set bfcl_sweep or pass null for benchmark defaults."
        ) from None


async def resubmit_entry(
    submission_id: int,
    body: BaselineResubmit,
    principal: Principal,
    session: AsyncSession,
    *,
    source: dict[str, Any] | None = None,
):
    """Persist the v1 idempotency key and the new version in the same transaction."""
    old = await session.get(BaselineSubmission, submission_id)
    if old is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such submission")
    track = await _track_for_resubmit(session, old, body)

    def pick(override, current):
        return current if override is None else override

    entry_recipe = _resubmitted_recipe(old, body)
    rule_warnings = (
        await recipe_rules.enforce(session, entry_recipe.recipe) if entry_recipe is not None
        else []
    )
    image = entry_recipe.image if entry_recipe is not None else pick(body.image, old.image)
    engine = entry_recipe.engine if entry_recipe is not None else old.engine
    parsed = None
    if track is not None:
        parsed = (
            parse_launch_command(body.command) if body.command and body.command.strip() else None
        )
        if entry_recipe is None and body.image is None and parsed and parsed.get("image"):
            image = parsed["image"]
        image, engine = resolve_track_image(
            track, image, recipe=entry_recipe, engine=body.engine, parsed=parsed, previous=old,
        )
    if entry_recipe is not None:
        engine_args = entry_recipe.engine_args
        gpu_count, machine_count = entry_recipe.gpus_per_node, entry_recipe.nodes
    else:
        engine_args = _resolved_args(
            engine, body.engine_args or {}, body.command or "", parsed=parsed,
        )
        if not engine_args and engine != old.engine:
            raise HTTPException(422, "provide launch arguments when changing engines")
        if not engine_args:
            engine_args = dict(old.engine_args or {})
        machine_count = pick(body.machine_count, old.machine_count)
        if track is None:
            gpu_count = pick(body.gpu_count, old.gpu_count)
            _require_engine_supports_nodes(engine, machine_count)
            _require_cards_match(engine_args, gpu_count, machine_count)
    if track is not None:
        machine_count, gpu_count = await _track_resources(
            session, track, engine, engine_args, machine_count, entry_recipe,
        )
        if entry_recipe is None and body.gpu_count is not None:
            _require_cards_match(engine_args, body.gpu_count, machine_count)
    benchmark_slug = pick(body.benchmark_slug, old.benchmark_slug)
    target = pick(body.target_metric, (old.objective or {}).get("target_metric", ""))
    # A track entry's next version is measured as the track stands now, as a
    # first entry would be: its weights, benchmark and ranking metric may have
    # moved since the version it evolves was made.
    fixed = {
        "model_path": pick(body.model_path, old.model_path),
        "precision": pick(body.precision, old.precision),
        "gpu_type": pick(body.gpu_type, old.gpu_type),
        "max_run_minutes": pick(body.max_run_minutes, old.max_run_minutes),
    }
    if track is not None:
        fixed = {f: getattr(track, f) for f in fixed}
        benchmark_slug = track.benchmark_slug
        target = track.ranking_metric or target
    scan = {}
    if "bfcl_sweep" in body.model_fields_set or old.bfcl_sweep:
        from autotune_hub.api.tracks import bfcl_sweep_snapshot
        if track is None:
            raise HTTPException(422, "BFCL scans require a standalone BFCL track")
        scan = await bfcl_sweep_snapshot(_sweep_plan(body, old), track, session)

    pin = _track_entry_pin(track, scan) if track else await _standalone_pin(benchmark_slug)
    await _require_benchmark_can_report(benchmark_slug, target)
    sub = BaselineSubmission(
        source=dict(source or {}),
        name=pick(body.name, old.name),
        bfcl_sweep=scan,
        benchmark_pin=pin,
        is_baseline=pick(body.is_baseline, old.is_baseline),
        served_model_name=(
            entry_recipe.served_name if entry_recipe is not None else old.served_model_name
        ),
        model_path=fixed["model_path"],
        engine=engine,
        image=image,
        engine_args=engine_args,
        extra_env=(
            entry_recipe.extra_env if entry_recipe is not None
            else pick(body.extra_env, dict(old.extra_env or {}))
        ),
        extra_volumes=(
            {} if entry_recipe is not None
            else pick(body.extra_volumes, dict(old.extra_volumes or {}))
        ),
        recipe=entry_recipe.recipe.model_dump() if entry_recipe is not None else {},
        recipe_source=(
            ("" if body.recipe_text else old.recipe_source) if entry_recipe is not None else ""
        ),
        # The files mounted into the engine go with the entry, as on submit:
        # without them the next version would not be the config it evolves.
        files=dict(old.files or {}),
        config_hash=(
            config_hash(entry_recipe.recipe, dict(old.files or {}))
            if entry_recipe is not None else ""
        ),
        service_port=pick(body.service_port, old.service_port),
        precision=fixed["precision"],
        gpu_type=fixed["gpu_type"],
        gpu_count=gpu_count,
        machine_count=machine_count,
        share_machine=pick(body.share_machine, old.share_machine),
        benchmark_slug=pin["id"],
        objective=_objective_of(target),
        max_run_minutes=fixed["max_run_minutes"],
        notes=pick(body.notes, old.notes),
        track_id=old.track_id,
        # A new version is the same entrant entering again, so it inherits the
        # contest token the previous version carried — otherwise a resubmission
        # would silently stop being forwarded. Whoever resubmits uses their own
        # saved token when they have one, since the entry is posted as them.
        contest_api_token_enc=(
            await token_enc_of(session, principal.user.id) or old.contest_api_token_enc or ""
        ),
        # Whoever resubmits publishes it, so their saved name wins; the previous
        # version's name is the fallback so a resubmission never loses one.
        contributor=(
            (principal.user.contributor or "").strip()
            or old.contributor
            or principal.user.username
        ),
        supersedes_id=old.id,
        version=old.version + 1,
        created_by=principal.user.id,
        created_by_name=principal.actor,
    )
    session.add(sub)
    record_event(
        session,
        "baseline_submission_resubmitted",
        plugin="hub",
        actor=principal.actor,
        payload={"supersedes": old.id, "model": old.served_model_name},
    )
    await session.flush()
    await session.run_sync(lambda sync: hub_configs.link_entry(sync, sub))
    await session.commit()
    await session.refresh(sub)
    reasons = await _queued_reasons(session, [sub])
    return _out(sub, track_slug=track.slug if track else "", warnings=rule_warnings,
                **reasons.get(sub.id, {}))


def _resubmitted_recipe(old: BaselineSubmission, body: BaselineResubmit):
    """The next version's recipe: a new document, or the old one with only its
    image changed. None for an entry of flags, env and volumes that stays one."""
    if not (body.recipe_text or "").strip() and not old.recipe:
        return None
    flat = [
        f for f in ("engine_args", "command", "extra_env", "extra_volumes",
                    "gpu_count", "machine_count")
        if getattr(body, f) not in (None, "", {})
    ]
    if flat:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{', '.join(flat)}: a recipe entry changes by its recipe (recipe_text)",
        )
    source = body.recipe_text if (body.recipe_text or "").strip() else dict(old.recipe)
    return recipes.read(source, image=body.image or "", served_name=old.served_model_name)


async def _has_track_machine(session: AsyncSession, track: BaselineTrack) -> bool:
    # Busy and unleased machines still count. Scheduling handles capacity.
    query = select(Node.id).join(Pool).where(Pool.gpu_type == track.gpu_type)
    if track.pool_id is not None:
        query = query.where(Node.pool_id == track.pool_id)
    if track.pinned_node_ids:
        query = query.where(Node.id.in_(track.pinned_node_ids))
    return await session.scalar(query.exists().select())


async def _require_track_machine(session: AsyncSession, track: BaselineTrack) -> None:
    if not await _has_track_machine(session, track):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"No registered {track.gpu_type} machine matches track {track.slug}. "
            "Ask an administrator to register a matching machine before submitting.",
        )


def _require_track_revision(track: BaselineTrack | None, expected: str | None) -> None:
    """Call after locking the track, before resolving its submission settings."""
    if expected is None:
        return
    if not isinstance(expected, str) or not 1 <= len(expected) <= 32:
        raise HTTPException(422, "expected_track_revision must be a non-empty revision ID")
    if track is None or track.current_revision_id != expected:
        raise HTTPException(409, {
            "code": "track_revision_changed",
            "message": "Track revision changed. Reload the track before submitting.",
        })


async def _track_for_resubmit(
    session: AsyncSession, old: BaselineSubmission, body: BaselineResubmit
) -> BaselineTrack | None:
    """A version of a track entry stays inside the track: the fixed fields
    cannot be overridden, the image must be verified, and a retired track
    takes no new versions. A free-form submission carries no track."""
    track = None
    if old.track_id is not None:
        lock = body.expected_track_revision is not None
        track = await session.get(
            BaselineTrack, old.track_id, populate_existing=lock,
            with_for_update={"of": BaselineTrack} if lock else None,
        )
    _require_track_revision(track, body.expected_track_revision)
    if old.track_id is None:
        return None
    if track is None or track.status != BaselineTrackStatus.OPEN.value:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"this entry's track is {track.status if track else 'gone'}; it takes no new versions",
        )
    await _require_track_machine(session, track)
    fixed = [
        f for f in ("model_path", "gpu_type", "benchmark_slug", "target_metric",
                    "precision", "max_run_minutes")
        if getattr(body, f) is not None
    ]
    if fixed:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{', '.join(fixed)}: fixed by track {track.slug}",
        )
    return track


@router.post("/submissions/{submission_id}/set-reference")
async def set_reference(
    submission_id: int,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Designate this measured baseline as THE reference for its
    (model, engine, card type) — the anchor campaigns rank against.

    A one-way sync into the legacy `baselines` table, which stays the shim
    `resolve_baseline` reads until the hub replaces it. Deliberately explicit,
    never automatic: the reference means "production's config", and a cookbook
    experiment must not become the campaign anchor just by being measured.
    """
    sub = await session.get(BaselineSubmission, submission_id)
    if sub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such submission")
    if sub.status != BaselineSubmissionStatus.MEASURED.value:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"only a measured submission can become the reference (this one is {sub.status})",
        )
    existing = (
        await session.execute(
            select(Baseline).where(
                Baseline.served_model_name == sub.served_model_name,
                Baseline.engine == sub.engine,
                Baseline.card_type == sub.gpu_type,
            )
        )
    ).scalar_one_or_none()
    source = f"baseline_hub:{sub.id}"
    # The whole LaunchConfig crosses, not just the knobs: the reference is
    # what "tune from this" and a merge request read too.
    config = launch_config_of(sub)
    if existing is None:
        existing = Baseline(
            served_model_name=sub.served_model_name,
            engine=sub.engine,
            card_type=sub.gpu_type,
            source=source,
            notes=f"set from baseline hub submission #{sub.id} ({sub.name} v{sub.version})",
            created_by=principal.user.id,
        )
        session.add(existing)
    else:
        existing.source = source
        existing.notes = (
            f"set from baseline hub submission #{sub.id} ({sub.name} v{sub.version})"
        )
    config.apply_to_baseline(existing)
    record_event(
        session,
        "baseline_reference_set",
        plugin="hub",
        actor=principal.actor,
        payload={"submission": sub.id, "model": sub.served_model_name,
                     "card_type": sub.gpu_type},
    )
    await session.commit()
    return {"ok": True, "baseline_id": existing.id, "source": source}


# --------------------------------------------------------------- leaderboard


def _partition_key(m: BaselineMeasurement) -> tuple:
    # Never rank across these: card-count normalization is not card-type
    # normalization, and two benchmarks' numbers share no scale.
    return (m.served_model_name, m.gpu_type, m.gpu_count, m.benchmark_slug, m.target_metric)


@router.get("/leaderboard", response_model=list[BaselineLeaderboardRow])
async def leaderboard(
    served_model_name: str = "",
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    query = select(BaselineMeasurement)
    if served_model_name:
        query = query.where(BaselineMeasurement.served_model_name == served_model_name)
    measurements = (await session.execute(query)).scalars().all()

    partitions: dict[tuple, list[BaselineMeasurement]] = {}
    for m in measurements:
        partitions.setdefault(_partition_key(m), []).append(m)

    rows: list[BaselineLeaderboardRow] = []
    for key in sorted(partitions):
        rows.extend(_ranked_partition(partitions[key], target=key[4]))
    return rows


def _rankable_value(m: BaselineMeasurement) -> float | None:
    """What this measurement ranks by: the objective when it scored, else the
    benchmark's own score — the honest fallback for a benchmark whose modules
    the hub does not second-guess."""
    return m.objective_value if m.objective_value is not None else m.score


def _ranked_partition(
    members: list[BaselineMeasurement], target: str
) -> list[BaselineLeaderboardRow]:
    objective = {"target_metric": target} if target else {}
    rankable = [
        m for m in members if _rankable_value(m) is not None and m.feasible is not False
    ]
    unrankable = sorted(
        (m for m in members if m not in rankable), key=lambda m: m.id, reverse=True
    )
    rankable.sort(key=lambda m: sort_key(_rankable_value(m), objective))
    rows = [_row(m, rank=position) for position, m in enumerate(rankable, start=1)]
    rows.extend(_row(m, rank=None) for m in unrankable)
    return rows


def _row(m: BaselineMeasurement, rank: int | None) -> BaselineLeaderboardRow:
    return BaselineLeaderboardRow(
        measurement_id=m.id,
        submission_id=m.submission_id,
        name=m.name,
        version=m.version,
        served_model_name=m.served_model_name,
        engine=m.engine,
        engine_version=m.engine_version,
        precision=m.precision,
        gpu_type=m.gpu_type,
        gpu_count=m.gpu_count,
        benchmark_slug=m.benchmark_slug,
        bfcl_sweep=dict(m.bfcl_sweep or {}),
        target_metric=m.target_metric,
        value=m.objective_value if m.objective_value is not None else None,
        score=m.score,
        feasible=m.feasible,
        passed=m.passed,
        rank=rank,
        measured_at=m.measured_at,
    )


# ----------------------------------------------------------------- preflight


@router.post("/submissions/{submission_id}/preflight")
async def submission_preflight(
    submission_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Probe the machines this submission could land on: lease, image
    present, model path, GPU fit, ports — plus whether the benchmark can
    report the ranking metric. Same checks the controller's gates apply, made
    loud before a submission sits queued with no error anywhere."""
    sub = await session.get(BaselineSubmission, submission_id)
    if sub is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such submission")
    nodes = max(1, sub.machine_count or 1)
    catalog = await anyio.to_thread.run_sync(_benchmark_catalog)
    if nodes > 1:
        def load_groups(sync_session):
            out = []
            q = select(Pool).order_by(Pool.id)
            if sub.gpu_type:
                q = q.where(Pool.gpu_type == sub.gpu_type)
            for pool in sync_session.scalars(q).all():
                for gname, members in resolve_gang_candidates(
                    sync_session, pool, nodes_count=nodes
                ):
                    if len(members) != nodes:
                        continue
                    label = f"{pool.name}/{gname}" if gname else pool.name
                    out.append({
                        "group": pool,
                        "label": label,
                        "ranked": [(rank, MachineInfo.of(n)) for rank, n in enumerate(members)],
                        "blockers": gang_blockers(sync_session, members),
                        "warnings": gang_lease_warnings(members),
                    })
            return out

        entries = await session.run_sync(load_groups)

        def probe_groups() -> dict:
            shared = [
                pf.benchmark_check(
                    "benchmark", "Benchmark", sub.benchmark_slug or "", catalog,
                    (sub.objective or {}).get("target_metric", ""),
                )
            ]
            machine_rows: list[dict] = []
            group_rows: list[dict] = []
            for entry in entries:
                pool = entry["group"]
                label = entry["label"]
                group_rows.append({
                    "group": label,
                    "members": [machine.name for _, machine in entry["ranked"]],
                    "master": entry["ranked"][0][1].name,
                    "blockers": entry["blockers"],
                    "warnings": entry["warnings"],
                })
                driver = get_driver("ssh_docker")
                rows = pf.inspect_group(
                    driver, entry["ranked"], image=sub.image, model_path=sub.model_path,
                    volumes=sub.extra_volumes or {}, service_port=sub.service_port,
                    nccl_env=pool.nccl_env or {},
                )
                for row in rows:
                    row["group"] = label
                    row["checks"].extend(shared)
                    row["checks"].extend(
                        pf.Check("group_blocker", "Gang ready", pf.FAIL, blocker).as_dict()
                        for blocker in entry["blockers"]
                    )
                    row["failed"] = sum(
                        1 for c in row["checks"] if c["status"] == pf.FAIL
                    )
                    row["warnings"] = sum(
                        1 for c in row["checks"] if c["status"] == pf.WARN
                    )
                    row["ok"] = row["failed"] == 0
                    machine_rows.append(row)
            return {
                "machines": machine_rows,
                "groups": group_rows,
                "ok": bool(entries)
                and not any(entry["blockers"] for entry in entries)
                and all(r["ok"] for r in machine_rows),
                "note": "" if entries else (
                    f"no pool can form a {nodes}-node gang of type "
                    f"{sub.gpu_type or 'any'} — configure a pool on the Resources page"
                ),
            }

        return await anyio.to_thread.run_sync(probe_groups)

    machines = (
        (await session.execute(select(Node).order_by(Node.id))).scalars().all()
    )
    candidates = [
        m
        for m in machines
        if (not sub.gpu_type or m.gpu_type == sub.gpu_type)
        and m.gpu_count >= sub.gpu_count
    ]
    finish_by = datetime.now(UTC) + timedelta(minutes=sub.max_run_minutes)

    def probe() -> dict:
        shared = [
            pf.benchmark_check(
                "benchmark", "Benchmark", sub.benchmark_slug or "", catalog,
                (sub.objective or {}).get("target_metric", ""),
            )
        ]
        names = [m.name for m in candidates]
        by_warn = {
            w["machine"]: w
            for w in machine_warnings(candidates, names, finish_by=finish_by)
        }
        out = []
        for machine in candidates:
            warning = by_warn.get(machine.name)
            lease = pf.lease_check(warning) if warning else None
            # A machine we do not hold is already the finding; an ssh probe of
            # it would only make the answer slow.
            if lease is not None and lease.status == pf.FAIL:
                out.append(pf.summarize(machine.name, [lease, *shared]))
                continue
            checks = [lease] if lease else []
            driver = get_driver(machine.driver or "ssh_docker")
            if not hasattr(driver, "_ssh"):
                checks.append(pf.Check(
                    "substrate", "Deployment substrate", pf.SKIP,
                    f"{machine.name} runs on the {driver.name} substrate; readiness "
                    "is decided cluster-side",
                ))
            else:
                info = MachineInfo.of(machine)
                checks.extend(pf.inspect(
                    driver, info, image=sub.image, model_path=sub.model_path,
                    volumes=sub.extra_volumes or {}, port=sub.service_port,
                    widest_candidate_cards=sub.gpu_count,
                ))
            checks.extend(shared)
            out.append(pf.summarize(machine.name, checks))
        return {
            "machines": out,
            "ok": bool(out) and all(r["ok"] for r in out),
            "note": "" if candidates else (
                f"no registered machine matches {sub.gpu_count}x{sub.gpu_type or 'any'}"
            ),
        }

    return await anyio.to_thread.run_sync(probe)
