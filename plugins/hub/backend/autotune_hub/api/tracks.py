"""Baseline Hub tracks: one leaderboard per (model, card type), rules fixed
by an admin, entries that are nothing but a pasted cookbook command.

Admin work (create, retry the benchmark, retire, adopt legacy rows) is gated
on `require_admin_principal` so an admin's own service key still qualifies.
Everything else — the index, a track's board, entering it — is any signed-in
principal, API keys included, same as the rest of the hub.

The LLMBench side lives in baseline_hub.benchmark_binding and runs in a
worker thread; the router only records its outcome on the track row.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import anyio
import yaml
from app.plugin_api import (
    GPU_TYPES,
    MODEL_MOUNT,
    BenchmarkSpec,
    Campaign,
    Candidate,
    ConfigRecord,
    Job,
    MachineInfo,
    Node,
    PlacementRefused,
    Pool,
    Principal,
    Recipe,
    Run,
    UserRole,
    busy_reason,
    coerce_gpu_type,
    command_recipe,
    compile_limits,
    config_hash,
    encrypt_secret,
    get_async_session,
    get_driver,
    get_principal,
    metric_choices,
    metric_displays,
    parse_launch_command,
    placement_groups,
    preflight,
    recipe_warnings,
    record_event,
    require_admin_principal,
    resolve_placement,
    run_recipe,
)
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub import board, recipe_rules, recipes
from autotune_hub import configs as hub_configs
from autotune_hub import weights as hub_weights
from autotune_hub.api.contest_token import set_token_enc, token_enc_of
from autotune_hub.api.submissions import (
    _has_track_machine,
    _llmbench_url,
    _out,
    _require_benchmark_can_report,
    _require_track_machine,
    _require_track_revision,
    _resolved_args,
    _runner_statuses,
    _track_entry_pin,
    _track_resources,
)
from autotune_hub.api.templates import default_template, saved_templates
from autotune_hub.benchmark_binding import (
    BenchmarkBinder,
    BindingError,
    description_for,
)
from autotune_hub.images import match_image, resolve_track_image
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineTrack,
    BaselineTrackStatus,
    TrackRevision,
    TrackWeights,
)
from autotune_hub.pair import pair_of
from autotune_hub.publications import find_track
from autotune_hub.schemas import (
    DEFAULT_GATE,
    DEFAULT_RANKING_METRIC,
    DEFAULT_RUN_MINUTES,
    BaselineSubmissionOut,
    BaselineTrackCreate,
    BaselineTrackDetailOut,
    BaselineTrackOut,
    BaselineTrackUpdate,
    BenchmarkYamlOut,
    NodeWeights,
    ParamsRollout,
    ParamsRolloutOut,
    ParamsRolloutTrackOut,
    RunTrackEntry,
    RunTrackOption,
    TemplateSyncIn,
    TemplateSyncOut,
    TrackAdoptResult,
    TrackBenchmarkLive,
    TrackBenchmarkSet,
    TrackDefaultsOut,
    TrackEntryCreate,
    TrackEntryPreflight,
    TrackGateSet,
    TrackLeader,
    TrackMetricPreview,
    TrackParamsSet,
    TrackRedlinesSet,
    TrackReferenceDrop,
    TrackReferenceFloor,
    TrackReferencePlan,
    TrackReferenceSet,
    WeightsCheckIn,
    WeightsNode,
    is_hf_model_id,
)
from autotune_hub.templates import (
    BFCL_RANKING_METRIC,
    BfclUptimeFloorError,
    Gate,
    TemplateError,
    apply_params,
    classify_params,
    fill,
    grid_report_levels,
    load_template,
    params_diff,
    summarize,
    template_sync,
    to_yaml,
)

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub tracks"])

# Every benchmark the platform creates carries this prefix, so a hand-made
# slug and a platform slug cannot collide by accident.
BENCHMARK_SLUG_PREFIX = "bh-"


def benchmark_slug_for(track_slug: str) -> str:
    return f"{BENCHMARK_SLUG_PREFIX}{track_slug}"


def gate_of(track: BaselineTrack) -> Gate:
    return Gate.from_dict(track.slo or {})


def _rank_rules(track: BaselineTrack) -> dict[str, Any]:
    """Everything `board.rank` needs to know about the track's rules, in one
    place so the index and the detail page judge rows identically."""
    return {
        "ranking_metric": track.ranking_metric,
        "ttft_percentile": gate_of(track).ttft_percentile,
        "benchmark_slug": track.benchmark_slug,
        "benchmark_config_hash": track.benchmark_config_hash,
        "accepted_hashes": list(track.benchmark_config_hashes or []),
        "measurement_batch": track.measurement_batch or 0,
        "origins": track.benchmark_origins,
        "quality_floors": dict(track.quality_floors or {}),
        "reference_measurement_id": (track.reference or {}).get("measurement_id"),
        "columns": list(track.board_columns or []),
        "metric_rules": track.metric_rules,
        "direction": track.evaluation_target()["objective"]["direction"],
        "unit": track.evaluation_target()["objective"]["unit"],
        "required_instances": track.required_instances,
        "reference_config_id": track.reference.get("config_id"),
    }


def _keep_hash_in_lineage(track: BaselineTrack, new_hash: str) -> None:
    """The benchmark was rewritten without changing what it measures: the
    hash it had stays comparable, so it joins the lineage instead of
    un-ranking the rows measured under it."""
    old = track.benchmark_config_hash or ""
    lineage = [h for h in (track.benchmark_config_hashes or []) if h]
    if old and old != new_hash and old not in lineage:
        lineage.append(old)
    track.benchmark_config_hashes = [h for h in lineage if h != new_hash]
    track.benchmark_config_hash = new_hash


async def _track_or_404(session: AsyncSession, slug: str, *, lock: bool = False) -> BaselineTrack:
    track = await session.run_sync(lambda db: find_track(db, slug, lock=lock))
    if track is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no track {slug!r}")
    return track


# ------------------------------------------------------------------ binding


def _snapshot(
    track: BaselineTrack,
    bind_benchmark_slug: str,
    *,
    template: str = "",
    fresh_slug: bool = False,
    custom: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Plain values for the worker thread — ORM rows stay on the event loop.
    `custom` = the templates saved from the Hub ({name: yaml}), read on the
    event loop so the worker resolves the template name the way the API did."""
    return {
        "id": track.id,
        "slug": track.slug,
        "model_name": track.model_name,
        "gpu_type": track.gpu_type,
        "slo": dict(track.slo or {}),
        "template": template or track.template,
        "external_contest": bool(track.contest_benchmark_id),
        "ranking_metric": track.ranking_metric,
        "bind_benchmark_slug": bind_benchmark_slug,
        "fresh_slug": fresh_slug,
        "previous_version": track.benchmark_snapshot.get("version"),
        "previous_revision": track.current_revision_id,
        "custom": dict(custom or {}),
    }


def _free_slug(binder: BenchmarkBinder, base: str) -> str:
    """The first slug near `base` that no benchmark holds yet.

    Replacing a track's benchmark must not overwrite the one its existing rows
    were measured against — that benchmark stays on LLMBench, locked, as the
    record of how they were measured. So the replacement takes the next name:
    `bh-qwen-a100`, then `-v2`, `-v3`.
    """
    for n in range(1, 21):
        slug = base if n == 1 else f"{base}-v{n}"
        if binder.get(slug) is None:
            return slug
    raise BindingError(f"no free benchmark slug near {base!r} — twenty are taken")


def _render_template(binder, snapshot):
    rules = {}
    gate = Gate.from_dict(snapshot["slo"])
    base = benchmark_slug_for(snapshot["slug"])
    doc, applied = fill(
        load_template(snapshot["template"], snapshot.get("custom")),
        slug=base,
        name=f"Baseline Hub · {snapshot['model_name']} on {snapshot['gpu_type']}",
        description=description_for(snapshot["id"]),
        gate=gate,
    )
    if not snapshot.get("external_contest"):
        try:
            doc, rules = binder.prepare_template(doc)
        except ValueError as exc:
            raise TemplateError(str(exc)) from exc

    if snapshot.get("fresh_slug"):
        if doc.get("measurement_only"):
            # Retry after a successful seal and rolled-back publication
            # must find the same object for the same preview.
            previous = str(snapshot.get("previous_version") or "0").removeprefix("v")
            version = int(previous) + 1 if previous.isdecimal() else 1
            doc["version"] = f"v{version}"
            fingerprint = hashlib.sha256(json.dumps(
                [snapshot["id"], snapshot["previous_revision"], doc], sort_keys=True,
            ).encode()).hexdigest()[:12]
            doc["slug"] = f"{base[:72]}-v{version}-{fingerprint}"
        else:
            doc["slug"] = _free_slug(binder, base)
    return doc, rules, applied


def preview_track_metrics(body: TrackMetricPreview, custom: dict[str, str]) -> dict:
    """Use the same template renderer and catalog as create, without importing or locking."""
    binder = BenchmarkBinder()
    ranking = ""
    try:
        if body.bind_benchmark_slug:
            bound = binder.bind_existing(body.bind_benchmark_slug)
            doc, receipt = bound.document, bound.metric_catalog
            if not doc.get("measurement_only"):
                return {"measurement_only": False, "metric_choices": [],
                        "metric_displays": {}, "ranking_metric": ""}
        else:
            template = body.template.strip()
            info = summarize(template, custom)
            ranking = info["ranking_metric"]
            # Identity fields fill the document header only. LLMBench receives modules.
            doc, _, _ = _render_template(binder, {
                "id": 0, "slug": "preview", "model_name": "", "gpu_type": "",
                "template": template, "custom": custom,
                "slo": body.gate.model_dump() if info["takes_gate"] else Gate().to_dict(),
            })
            receipt = binder.preview_measurement(doc, None)
        choices = metric_choices(receipt["metric_catalog"], doc)
    except TemplateError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (BindingError, KeyError, ValueError) as exc:
        raise HTTPException(
            422, "Could not verify the LLMBench metric catalog. Check the source and retry."
        ) from exc
    return {
        "measurement_only": True,
        "metric_choices": choices,
        "grid_report_levels": grid_report_levels(doc),
        "metric_displays": metric_displays(choices, [ranking]),
        "ranking_metric": ranking,
    }


def _bind(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Create (or bind) the benchmark for a track. Never raises: the outcome
    is recorded on the track either way, and the admin reads it there."""
    binder = BenchmarkBinder()
    try:
        rules = {}
        if snapshot["bind_benchmark_slug"]:
            binding = binder.bind_existing(
                snapshot["bind_benchmark_slug"], track_id=snapshot["id"]
            )
        else:
            if "prepared" in snapshot:
                doc, rules, applied = snapshot["prepared"]
            else:
                doc, rules, applied = _render_template(binder, snapshot)
            binding = binder.create(
                slug=doc["slug"],
                yaml_text=to_yaml(doc),
                track_id=snapshot["id"],
                **(
                    {"contract": {
                        "objective": snapshot.get("ranking_metric"), "rules": rules,
                        "preview_digest": snapshot.get("preview_digest"),
                    }}
                    if doc.get("measurement_only")
                    else {}
                ),
            )
            binding.notes.extend(applied)
        if snapshot["bind_benchmark_slug"] or binding.adopted:
            binding.document = binding.document or binder.verified_export(
                binding.slug, binding.benchmark_id, binding.config_hash
            )
        else:
            binding.document = binding.document or doc
        if snapshot["bind_benchmark_slug"] and binding.document.get("measurement_only"):
            try:
                _, rules = binder.prepare_template(binding.document)
            except ValueError as exc:
                raise TemplateError(str(exc)) from exc
        return {"ok": True, "binding": binding, "rules": rules}
    except (TemplateError, BindingError) as exc:
        return {"ok": False, "error": str(exc)}


def _push_contest(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Bind (or unbind) a track's benchmark to its external contest board.
    Never raises: the outcome is recorded on the track and read there."""
    binder = BenchmarkBinder()
    try:
        return {"ok": True, "notes": binder.set_contest(
            slug=snapshot["benchmark_slug"],
            contest_benchmark_id=snapshot["contest_benchmark_id"],
            track_id=snapshot["id"],
        )}
    except BindingError as exc:  # BindingRefused is one of these
        return {"ok": False, "error": str(exc)}


async def _sync_contest(
    session: AsyncSession, track: BaselineTrack, *, unbinding: bool = False
) -> None:
    """Make LLMBench agree with the track about its contest board.

    Called after anything that changes either side of the binding — the id, or
    the benchmark it has to be written onto. `unbinding` is the admin clearing
    the id: that has to reach LLMBench, which holds the binding and would
    otherwise keep forwarding to a board the track no longer names. Every other
    caller has a board id or nothing to say, so a track that never had one
    costs no call.
    """
    if not track.benchmark_slug:
        return  # nothing to write onto yet; the next successful bind syncs it
    if not track.contest_benchmark_id and not unbinding:
        return
    if not track.benchmark_managed:
        # The one rule the binder never bends. Say so instead of silently
        # leaving the admin's id doing nothing.
        track.contest_error = (
            "this track points at a benchmark the platform did not create, so its "
            "contest board cannot be set from here — set contest_benchmark_id on "
            f"benchmark {track.benchmark_slug!r} in LLMBench directly"
            if track.contest_benchmark_id
            else ""
        )
        return
    outcome = await anyio.to_thread.run_sync(
        _push_contest,
        {
            "id": track.id,
            "benchmark_slug": track.benchmark_slug,
            "contest_benchmark_id": track.contest_benchmark_id,
        },
    )
    track.contest_error = (
        "; ".join(outcome["notes"]) if outcome["ok"] else outcome["error"]
    )


def _reset_binding(track: BaselineTrack) -> None:
    """A different definition cannot inherit evidence or confirmed limits."""
    track.benchmark_config_hashes = []
    track.benchmark_origins = {}
    track.quality_floors = {}
    track.quality_sources = {}
    track.reference = {}
    track.metric_rules = {}


def _apply_binding(track: BaselineTrack, outcome: dict[str, Any]) -> None:
    if not outcome["ok"]:
        track.benchmark_error = outcome["error"]
        track.status = BaselineTrackStatus.DRAFT.value
        return
    binding = outcome["binding"]
    changed = (
        binding.slug != track.benchmark_slug
        or (track.benchmark_id is not None and binding.benchmark_id != track.benchmark_id)
        or binding.config_hash != track.benchmark_config_hash
        or (track.benchmark_digest and binding.digest != track.benchmark_digest)
    )
    if changed:
        _reset_binding(track)
        if binding.document.get("measurement_only"):
            track.metric_rules = outcome.get("rules", {})
    # Exports normalize 0 to 0.0 and insert empty metric_configs. Keep
    # the original snapshot on a re-read of the identical sealed object.
    if (changed or not track.benchmark_digest or not track.benchmark_id
            or not track.benchmark_snapshot.get("modules")):
        track.benchmark_snapshot = binding.document
    track.benchmark_digest = binding.digest
    if binding.metric_catalog or track.metric_catalog:
        track.metric_catalog = binding.metric_catalog
    track.benchmark_slug = binding.slug
    track.benchmark_id = binding.benchmark_id
    track.benchmark_config_hash = binding.config_hash
    track.benchmark_locked = binding.locked
    track.benchmark_managed = binding.managed
    track.benchmark_error = ""
    track.status = BaselineTrackStatus.OPEN.value
    if track.opened_at is None:
        track.opened_at = datetime.now(UTC)


# -------------------------------------------------------------------- reads


async def _stats(session: AsyncSession, tracks: list[BaselineTrack]) -> dict[int, dict]:
    """Per track: how many entries, how many measured, and who leads."""
    ids = [t.id for t in tracks]
    if not ids:
        return {}
    counts: dict[int, dict] = {
        i: {"entry_count": 0, "measured_count": 0, "leader": None} for i in ids
    }
    rows = (
        await session.execute(
            select(BaselineSubmission.track_id, func.count())
            .where(BaselineSubmission.track_id.in_(ids))
            .group_by(BaselineSubmission.track_id)
        )
    ).all()
    for track_id, n in rows:
        counts[track_id]["entry_count"] = n
    measurements = (
        await session.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.track_id.in_(ids))
        )
    ).scalars().all()
    by_track: dict[int, list[BaselineMeasurement]] = {}
    for m in measurements:
        by_track.setdefault(m.track_id, []).append(m)
    for track in tracks:
        members = by_track.get(track.id, [])
        counts[track.id]["measured_count"] = len(members)
        ranked = board.rank(members, **_rank_rules(track))
        top = next((r for r in ranked if r["rank"] == 1), None)
        if top is not None:
            counts[track.id]["leader"] = TrackLeader(
                submission_id=top["submission_id"],
                measurement_id=top["measurement_id"],
                name=top["name"],
                version=top["version"],
                value=top["value"],
                gpu_count=top["gpu_count"],
            )
    return counts


async def _validate_track_placement(
    session: AsyncSession,
    pool_id: int | None,
    pinned_node_ids: list[int] | None,
    gpu_type: str,
) -> tuple[int | None, list[int]]:
    """Validate unified `{pool_id, pinned_node_ids}` against strict containment and GPU type."""
    clean_pool = pool_id if pool_id and pool_id > 0 else None
    clean_nodes = list(pinned_node_ids or [])
    if any(i <= 0 for i in clean_nodes) or len(set(clean_nodes)) != len(clean_nodes):
        raise HTTPException(422, "pinned_node_ids must contain distinct positive node IDs")
    if clean_pool is None and not clean_nodes:
        return None, []

    def _check(sync):
        try:
            pool, nodes = resolve_placement(
                sync, pool_ref=clean_pool, node_refs=clean_nodes, allow_empty=True
            )
        except PlacementRefused as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        if pool is not None and pool.gpu_type != gpu_type:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"pool {pool.name!r} has {pool.gpu_type} cards, not {gpu_type}",
            )
        return (pool.id if pool is not None else None), [n.id for n in nodes]

    return await session.run_sync(_check)


def _validate_metric_rules(document: dict, floors: dict, rules: dict) -> None:
    from autotune_hub.revisions import metric_keys

    declared = set(metric_keys(document))
    for key, rule in rules.items():
        if len(key) > 160 or key not in declared:
            raise HTTPException(422, f"Unknown metric in the bound benchmark: {key}")
        floor = floors.get(key)
        if floor is not None and ((rule.min is not None and rule.min < floor)
                                  or (rule.max is not None and rule.max < floor)):
            raise HTTPException(422, f"{key} conflicts with the confirmed floor {floor}")


def _validate_objective(track):
    if track.measurement_only and not any(
        "ranking" in c["uses"] and track.ranking_metric in (c["key"], *c["aliases"])
        for c in track.metric_choices
    ):
        raise HTTPException(
            422, f"/ranking_metric: unsupported by sealed benchmark: {track.ranking_metric}"
        )


def _set_metric_rules(track: BaselineTrack, rules: dict) -> None:
    if not track.measurement_only:
        _validate_metric_rules(track.benchmark_snapshot, track.quality_floors, rules)
    elif any(k not in track.metric_keys for k in rules):
        raise HTTPException(422, "Unknown metric in the bound benchmark")
    wanted = {k: v.model_dump(exclude_none=True) for k, v in rules.items()}
    if track.measurement_only:
        categories = track.metric_categories
        for key, rule in wanted.items():
            if categories.get(key) != rule["category"]:
                raise HTTPException(422, f"{key} has a fixed category in the catalog")
        for item in track.metric_choices:
            names = {item["key"], *item["aliases"]}
            minima = {k for k in names if wanted.get(k, {}).get("min") is not None}
            if item["category"] == "quality" and minima:
                old = {k for k in names if track.metric_rules.get(k, {}).get("min") is not None}
                if names & track.quality_floors.keys() or len(old | minima) > 1:
                    raise HTTPException(422, f"{item['key']}: change this floor through /redlines")
                if item["unit"] == "ratio" and any(not 0 <= wanted[k]["min"] <= 1 for k in minima):
                    raise HTTPException(422, f"{item['key']}: expected a ratio between 0 and 1")
        merged = {**track.metric_rules, **wanted}
        for key, rule in wanted.items():
            old = track.metric_rules.get(key, {})
            if rule["category"] != "quality" and any(
                old.get(k) != rule.get(k) for k in ("min", "max")
            ):
                raise HTTPException(
                    422, f"{key} requires a new measurement. Change the SLO or benchmark."
                )
        wanted = merged
    try:
        compile_limits(track.quality_floors, wanted)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    track.metric_rules = wanted


async def _track_out(
    session: AsyncSession,
    track: BaselineTrack,
    stats: dict | None = None,
) -> BaselineTrackOut:
    stats = stats or {}
    pool_name = ""
    if track.pool_id:
        p = await session.get(Pool, track.pool_id)
        pool_name = p.name if p else f"#{track.pool_id} (deleted)"
    node_ids = [int(i) for i in (track.pinned_node_ids or [])]
    node_names: list[str] = []
    if node_ids:
        rows = (await session.execute(select(Node).where(Node.id.in_(node_ids)))).scalars().all()
        by_id = {n.id: n.name for n in rows}
        node_names = [by_id[i] for i in node_ids if i in by_id]
    return BaselineTrackOut.model_validate(track).model_copy(
        update={
            "pool_name": pool_name,
            "target_id": track.publication.target_id if track.publication else None,
            "target_revision": track.publication.target_revision if track.publication else None,
            "benchmark_captured": bool(track.benchmark_snapshot),
            "metric_choices": track.metric_choices,
            "quality_sources": track.quality_sources,
            "measurement_only": track.measurement_only,
            "pinned_node_ids": node_ids,
            "pinned_node_names": node_names,
            "hf_model_id": track.model_name if is_hf_model_id(track.model_name) else "",
            "gate_text": track.gate_description() or (
                "Track rules" if track.measurement_only else "Benchmark redlines"
            ),
            "entry_count": stats.get("entry_count", 0),
            "measured_count": stats.get("measured_count", 0),
            "leader": stats.get("leader"),
        }
    )


@router.get("/track-defaults", response_model=TrackDefaultsOut)
async def track_defaults(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """What a new track starts from: the same defaults the API applies when a
    field is left out."""
    name = await default_template(session)
    ranking = DEFAULT_RANKING_METRIC
    if name:
        try:
            ranking = summarize(name, await saved_templates(session))["ranking_metric"]
        except TemplateError:
            # A broken default must not prevent choosing another template.
            pass
    return TrackDefaultsOut(
        template=name,
        gate=DEFAULT_GATE,
        ranking_metric=ranking,
        max_run_minutes=DEFAULT_RUN_MINUTES,
    )


@router.get("/pinnable-machines")
async def pinnable_machines(
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
) -> list[dict[str, Any]]:
    rows = (
        await session.execute(select(Node).order_by(Node.name, Node.id))
    ).scalars().all()
    return [
        {"id": n.id, "name": n.name, "pool_id": n.pool_id, "gpu_type": n.gpu_type or ""}
        for n in rows
    ]


@router.get("/card-types")
async def card_types(_: Principal = Depends(get_principal)) -> dict[str, list[str]]:
    """Canonical accelerator card types offered by track and submission forms."""
    return {"gpu_types": list(GPU_TYPES)}


@router.get("/tracks", response_model=list[BaselineTrackOut])
async def list_tracks(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    tracks = (
        await session.execute(select(BaselineTrack).order_by(BaselineTrack.id))
    ).scalars().all()
    order = {
        BaselineTrackStatus.OPEN.value: 0,
        BaselineTrackStatus.DRAFT.value: 1,
        BaselineTrackStatus.RETIRED.value: 2,
    }
    tracks = sorted(tracks, key=lambda t: (order.get(t.status, 9), t.name.lower()))
    stats = await _stats(session, list(tracks))
    return [await _track_out(session, t, stats.get(t.id)) for t in tracks]


@router.get("/tracks/{slug}", response_model=BaselineTrackDetailOut)
async def get_track(
    slug: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    track = await _track_or_404(session, slug)
    stats = await _stats(session, [track])
    subs = (
        await session.execute(
            select(BaselineSubmission)
            .where(BaselineSubmission.track_id == track.id)
            .order_by(BaselineSubmission.id.desc())
        )
    ).scalars().all()
    measurements = (
        await session.execute(
            select(BaselineMeasurement)
            .where(BaselineMeasurement.track_id == track.id)
            .order_by(BaselineMeasurement.id)
        )
    ).scalars().all()
    latest = {m.submission_id: m for m in measurements}
    statuses = await _runner_statuses(session, list(subs))
    rows = board.rank(
        list(measurements),
        **_rank_rules(track),
        submitted_by={s.id: s.created_by_name for s in subs},
    )
    base = await _track_out(session, track, stats.get(track.id))
    return BaselineTrackDetailOut(
        **base.model_dump(),
        board=rows,
        pair=pair_of(rows, track.ranking_metric or ""),
        has_registered_machine=await _has_track_machine(session, track),
        weights=await _weights_of(session, track),
        entries=[
            _out(s, statuses.get(s.id, ""), None, latest.get(s.id),
                 track_slug=track.slug)
            for s in subs
        ],
    )


@router.get("/track-revisions/{revision_id}/metric-catalog")
async def revision_metric_catalog(
    revision_id: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Return only this revision's public definitions, never a live export or private params."""
    revision = await session.get(TrackRevision, revision_id)
    if revision is None:
        raise HTTPException(404, "Unknown Track revision")
    document = revision.document
    evaluation = document["evaluation"]
    receipt = evaluation.get("metric_catalog")
    if receipt and (receipt["benchmark_id"] != document["benchmark_id"]
                    or receipt["benchmark_digest"] != evaluation["benchmark_digest"]):
        raise HTTPException(409, "Metric catalog does not match the Track revision")
    return {"revision_id": revision_id, "catalog_receipt": receipt or None}


@router.get("/tracks/{slug}/benchmark", response_model=TrackBenchmarkLive)
async def track_benchmark(
    slug: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The benchmark as LLMBench holds it right now, against what the track
    recorded. Its own endpoint (not part of the detail) so the page's polling
    never turns into polling LLMBench."""
    track = await _track_or_404(session, slug)
    if not track.benchmark_slug:
        return TrackBenchmarkLive()
    def ask() -> tuple[dict | None, list[dict]]:
        binder = BenchmarkBinder()
        return binder.live(track.benchmark_slug), binder.modules(track.benchmark_slug)

    live, modules = await anyio.to_thread.run_sync(ask)
    base = (_llmbench_url("x") or "").removesuffix("/submissions/x")
    return TrackBenchmarkLive(
        live=live,
        modules=modules,
        recorded_config_hash=track.benchmark_config_hash,
        drifted=bool(
            live and track.benchmark_config_hash
            and live.get("config_hash") != track.benchmark_config_hash
        ),
        url=f"{base}/benchmarks/{track.benchmark_slug}" if base else "",
    )


# -------------------------------------------------------------------- admin


async def bfcl_sweep_snapshot(plan, track: BaselineTrack, session: AsyncSession) -> dict:
    if plan is None:
        return {}
    if not track.benchmark_config_hash:
        raise HTTPException(409, "BFCL scan requires a recorded benchmark version")
    # Validate the published measurement protocol, even if its template has
    # since changed. Only pre-snapshot tracks need the legacy fallback.
    modules = track.benchmark_snapshot.get("modules") or []
    if not modules and track.template:
        texts = await saved_templates(session)
        modules = load_template(track.template, texts)["modules"]
    if not modules:
        try:
            held = await anyio.to_thread.run_sync(BenchmarkBinder().get, track.benchmark_slug)
        except BindingError as exc:
            raise HTTPException(502, "Cannot verify the BFCL benchmark") from exc
        if not held or held.get("config_hash") != track.benchmark_config_hash:
            raise HTTPException(409, "BFCL scan requires the track's recorded benchmark version")
        modules = held.get("modules") or []
    if [m.get("module_name") for m in modules] != ["bfcl_v4"]:
        raise HTTPException(422, "Concurrency scans require a standalone BFCL track")
    params = modules[0].get("params") or modules[0].get("params_json") or {}
    limits = {k: params[k] for k in ("max_seconds", "max_total_seconds") if k in params}
    try:
        BenchmarkSpec(kind="bfcl", bfcl={"concurrency_grid": plan.resolved(), **limits})
    except ValidationError:
        raise HTTPException(422, "Check the BFCL scan budget (47 hours max)") from None
    return {**plan.snapshot(), "benchmark_config_hash": track.benchmark_config_hash}


@router.post("/tracks", response_model=BaselineTrackOut, status_code=status.HTTP_201_CREATED)
async def create_track(
    body: BaselineTrackCreate,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Open a track: save the rules, then create (or bind) its benchmark on
    LLMBench. A refusal over there leaves the track as a draft with the
    error on it and a retry endpoint — never half a track."""
    taken = await session.run_sync(lambda db: find_track(db, body.slug))
    if taken is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"track slug {body.slug!r} is taken")
    custom = await saved_templates(session)
    if not body.bind_benchmark_slug:
        body.template = body.template.strip() or await default_template(session)
        try:
            load_template(body.template, custom)
        except TemplateError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    pool_id, pinned_node_ids = await _validate_track_placement(
        session, body.pool_id, body.pinned_node_ids, body.gpu_type
    )

    gate = body.gate.model_dump()
    ranking_metric = body.ranking_metric.strip()
    if not body.bind_benchmark_slug:
        template_info = summarize(body.template, custom)
        if not template_info["takes_gate"]:
            gate = Gate().to_dict()
        if "ranking_metric" not in body.model_fields_set:
            ranking_metric = template_info["ranking_metric"]

    track = BaselineTrack(
        slug=body.slug,
        name=body.name,
        status=BaselineTrackStatus.DRAFT.value,
        model_name=body.model_name,
        served_model_name=body.served_model_name,
        model_path=body.model_path,
        precision=body.precision,
        gpu_type=body.gpu_type,
        pool_id=pool_id,
        pinned_node_ids=pinned_node_ids,
        images=[i.model_dump() for i in body.images],
        allow_custom_image=body.allow_custom_image,
        slo=gate,
        template="" if body.bind_benchmark_slug else body.template,
        ranking_metric=ranking_metric,
        contest_benchmark_id=body.contest_benchmark_id,
        max_run_minutes=body.max_run_minutes,
        cookbook_url=body.cookbook_url.strip(),
        notes=body.notes,
        created_by=principal.user.id,
    )
    if body.metric_rules and not body.bind_benchmark_slug and body.contest_benchmark_id:
        # Validate before creating the remote benchmark. Never publish the seed as the binding.
        _validate_metric_rules(load_template(body.template, custom), {}, body.metric_rules)
    session.add(track)
    await session.flush()

    outcome = await anyio.to_thread.run_sync(_bind, _snapshot(
        track, body.bind_benchmark_slug, custom=await saved_templates(session)))
    _apply_binding(track, outcome)
    _validate_objective(track)
    if body.metric_rules:
        _set_metric_rules(track, body.metric_rules)
    await _sync_contest(session, track)
    record_event(
        session,
        "baseline_track_created",
        plugin="hub",
        actor=principal.actor,
        payload={
                "track": track.id, "slug": track.slug, "status": track.status,
                "benchmark": track.benchmark_slug, "error": track.benchmark_error,
            },
    )
    await session.commit()
    await session.refresh(track)
    return await _track_out(session, track)


@router.post("/tracks/{slug}/retry-benchmark", response_model=BaselineTrackOut)
async def retry_benchmark(
    slug: str,
    body: dict | None = None,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Run the binding again for a draft track. Optionally bind an existing
    benchmark instead (`{"bind_benchmark_slug": ...}`)."""
    track = await _track_or_404(session, slug)
    if track.status != BaselineTrackStatus.DRAFT.value:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"track is {track.status}; only a draft retries its benchmark"
        )
    bind_slug = str((body or {}).get("bind_benchmark_slug") or "").strip()
    if not bind_slug and not track.template:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "this track was created by binding an existing benchmark; give bind_benchmark_slug",
        )
    outcome = await anyio.to_thread.run_sync(_bind, _snapshot(
        track, bind_slug, custom=await saved_templates(session)))
    _apply_binding(track, outcome)
    await _sync_contest(session, track)
    record_event(
        session,
        "baseline_track_benchmark_retried",
        plugin="hub",
        actor=principal.actor,
        payload={"track": track.id, "status": track.status, "error": track.benchmark_error},
    )
    await session.commit()
    await session.refresh(track)
    return await _track_out(session, track)


@router.post("/tracks/{slug}/benchmark", response_model=BaselineTrackOut)
async def set_track_benchmark(
    slug: str,
    body: TrackBenchmarkSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Compatibility endpoint. New clients preview and apply a Track change."""
    try:
        return await _legacy_change(session, slug, principal, "benchmark", body)
    except HTTPException as exc:
        if exc.status_code != 502:
            raise
        # Retain the previous binding and report the remote error to legacy clients.
        track = await _track_or_404(session, slug)
        track.benchmark_error = str(exc.detail)
        if not track.benchmark_slug:
            track.status = BaselineTrackStatus.DRAFT.value
        record_event(
            session, "baseline_track_benchmark_refused", plugin="hub", actor=principal.actor,
            payload={"track": track.id, "kept": track.benchmark_slug, "error": str(exc.detail)},
        )
        await session.commit()
        raise


async def _benchmark_request(session, track, body):
    previous = track.benchmark_slug
    custom = await saved_templates(session)
    if body.mode == "bind":
        bind_slug = body.bind_benchmark_slug.strip()
        if not bind_slug:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "binding needs bind_benchmark_slug — the slug of a benchmark on LLMBench",
            )
        template = ""
    else:
        bind_slug = ""
        template = (body.template or track.template or await default_template(session)).strip()
        try:
            load_template(template, custom)
        except TemplateError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    rebinding_the_same = bool(bind_slug) and bind_slug == previous
    snapshot = _snapshot(
        track,
        bind_slug,
        template=template,
        fresh_slug=bool(previous) and not rebinding_the_same,
        custom=custom,
    )
    ranking_metric = track.ranking_metric
    if template:
        info = summarize(template, custom)
        if not info["takes_gate"]:
            snapshot["slo"] = Gate().to_dict()
            ranking_metric = info["ranking_metric"]
        elif not gate_of(track).ttft_ms:
            snapshot["slo"] = dict(DEFAULT_GATE)
            ranking_metric = info["ranking_metric"]
        elif ranking_metric in (DEFAULT_RANKING_METRIC, BFCL_RANKING_METRIC, "bfcl_v4.total_tpm"):
            module_key = ranking_metric.split(".", 1)[0]
            if not any(module["key"] == module_key for module in info["modules"]):
                ranking_metric = info["ranking_metric"]
    snapshot["ranking_metric"] = ranking_metric
    if not rebinding_the_same:
        track.template = template
    track.slo = snapshot["slo"]
    track.ranking_metric = ranking_metric
    return snapshot


@router.patch("/tracks/{slug}", response_model=BaselineTrackOut)
async def update_track(
    slug: str,
    body: BaselineTrackUpdate,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await _legacy_change(session, slug, _, "update", body)


async def _legacy_change(session, slug, principal, operation, body):
    from autotune_hub.changes import apply_change

    result = await apply_change(session, slug, principal, {operation: body}, legacy=True)
    await session.commit()
    return result["track"]


async def _update_fields(session, track, body):
    if body.slug is not None and body.slug != track.slug:
        taken = await session.run_sync(lambda db: find_track(db, body.slug))
        if taken is not None and taken.id != track.id:
            raise HTTPException(status.HTTP_409_CONFLICT, f"track slug {body.slug!r} is taken")
        # The URL changes with it. Entries hang off the track's id, and the
        # benchmark keeps the slug it was created under — renaming a track
        # never renames anything on LLMBench.
        track.slug = body.slug
    if body.name is not None:
        track.name = body.name
    if body.model_name is not None and body.model_name != track.model_name:
        # The model is what the board, its reports and the catalog entry are
        # about; a track for another model is another track.
        if is_hf_model_id(track.model_name):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"the track's Hugging Face model id is {track.model_name}, fixed when the "
                "track was made; open a new track for another model",
            )
        track.model_name = body.model_name
    if body.served_model_name is not None:
        track.served_model_name = body.served_model_name
    if body.model_path is not None and body.model_path.strip() != track.model_path:
        track.model_path = body.model_path.strip()
        # Queued submissions retain their original weights and execution pin.
    if body.allow_custom_image is not None:
        track.allow_custom_image = body.allow_custom_image
    if body.images is not None:
        track.images = [i.model_dump() for i in body.images]
    if not track.allow_custom_image and not track.images:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "restricted tracks require at least one verified image",
        )
    if body.ranking_metric is not None:
        track.ranking_metric = body.ranking_metric.strip()
        _validate_objective(track)
    if body.max_run_minutes is not None:
        track.max_run_minutes = body.max_run_minutes
    if body.cookbook_url is not None:
        track.cookbook_url = body.cookbook_url.strip()
    if body.notes is not None:
        track.notes = body.notes
    if body.metric_rules is not None:
        _set_metric_rules(track, body.metric_rules)
    if body.board_columns is not None:
        track.board_columns = [c.model_dump() for c in body.board_columns]
    if "pool_id" in body.model_fields_set or "pinned_node_ids" in body.model_fields_set:
        next_pool = (
            (body.pool_id or None) if "pool_id" in body.model_fields_set else track.pool_id
        )
        next_nodes = (
            list(body.pinned_node_ids or [])
            if "pinned_node_ids" in body.model_fields_set
            else ([] if next_pool != track.pool_id else list(track.pinned_node_ids or []))
        )
        track.pool_id, track.pinned_node_ids = await _validate_track_placement(
            session, next_pool, next_nodes, track.gpu_type
        )
    if body.contest_benchmark_id is not None:
        # 0 means unbind. Push either way — LLMBench holds the binding, so a
        # change that stops at our row would keep forwarding to the old board.
        track.contest_benchmark_id = body.contest_benchmark_id or None


def _replacement(track: BaselineTrack) -> dict[str, Any]:
    if track.contest_benchmark_id:
        raise HTTPException(409, "Unbind the external contest before changing its benchmark ID")
    return {"id": track.id, "benchmark_slug": track.benchmark_slug,
            "expected_config_hash": track.benchmark_config_hash}


def _record_replacement(track: BaselineTrack, outcome: dict[str, Any]) -> None:
    binding = outcome["binding"]
    # Carry the previous slug only for hashes that may enter the comparable lineage.
    origins = track.benchmark_origins
    for key in [track.benchmark_config_hash, *(track.benchmark_config_hashes or [])]:
        if key:
            origins.setdefault(key, track.benchmark_slug)
    track.benchmark_origins = origins
    track.benchmark_snapshot = binding.document
    track.benchmark_id = binding.benchmark_id
    track.benchmark_slug = binding.slug
    track.benchmark_digest = binding.digest
    if binding.metric_catalog or track.metric_catalog:
        track.metric_catalog = binding.metric_catalog
    track.benchmark_locked = binding.locked
    if track.measurement_only:
        _merge_generated_rules(track, binding.generated_rules)


def _merge_generated_rules(track, generated):
    gated = {key.split(".")[0] for key in generated if key.endswith(".request_output_tps")}
    track.metric_rules = {
        **{
            key: rule
            for key, rule in track.metric_rules.items()
            if not (key.split(".")[0] in gated and ".ttft_" in key)
        },
        **generated,
    }


def _regate(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Rewrite a track's benchmark to a new gate. Never raises."""
    binder = BenchmarkBinder()
    try:
        config_hash, notes = binder.reapply_gate(
            slug=snapshot["benchmark_slug"],
            gate=Gate.from_dict(snapshot["slo"]),
            track_id=snapshot["id"],
            **({"rules":snapshot["rules"]} if snapshot.get("rules") else {}),
            **({"contract": snapshot["contract"]} if snapshot.get("contract") else {}),
            expected_config_hash=snapshot["expected_config_hash"],
        )
        return {"ok": True, "config_hash": config_hash, "notes": notes,
                "binding": binder.written_binding}
    except (TemplateError, BindingError) as exc:
        return {"ok": False, "error": str(exc)}


@router.post("/tracks/{slug}/gate", response_model=BaselineTrackOut)
async def set_track_gate(
    slug: str,
    body: TrackGateSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await _legacy_change(session, slug, principal, "gate", body)


def _set_floors(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Move minimum redlines on a track's benchmark. Never raises."""
    binder = BenchmarkBinder()
    try:
        config_hash, notes = binder.set_floors(
            slug=snapshot["benchmark_slug"],
            floors=snapshot["floors"],
            track_id=snapshot["id"],
            expected_config_hash=snapshot.get("expected_config_hash") or "",
        )
        return {"ok": True, "config_hash": config_hash, "notes": notes,
                "binding": binder.written_binding}
    except BfclUptimeFloorError as exc:
        return {"ok": False, "error": str(exc), "status_code": status.HTTP_422_UNPROCESSABLE_ENTITY}
    except (TemplateError, BindingError) as exc:
        return {"ok": False, "error": str(exc)}


def _require_rewritable(track: BaselineTrack) -> None:
    if not track.benchmark_slug or not track.benchmark_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "this track has no benchmark yet; nothing to rewrite"
        )
    if not track.benchmark_managed:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"benchmark {track.benchmark_slug!r} was not created by the platform, so its "
            "redlines cannot be changed from here",
        )


# How far under the intended floor the written floor sits. A quality score is
# a fraction of a small question count (GPQA-diamond at 20 samples moves in
# steps of 0.05), and `0.85 - 0.05` is 0.7999999999999999 in a float while
# `0.9 - 0.05` is 0.8500000000000001 — so a later run scoring exactly 17/20
# against a floor meant to be 0.85 would fail on the last bit. The epsilon is
# far below any real score step (mmlu_pro's 12k questions move by 8e-5) and
# far above float noise.
FLOOR_EPSILON = 1e-6


def floor_below(score: float, margin_points: float) -> float:
    """The floor `margin_points` percentage points under `score`, nudged down
    by FLOOR_EPSILON so a score landing exactly on the intended floor passes.
    Points, not percent of the score: 5 points under 0.85 is 0.80 (16/20),
    which is the unit a question count moves in."""
    return round(score - margin_points / 100 - FLOOR_EPSILON, 6)


def _quality_scores(m: BaselineMeasurement) -> dict[str, dict[str, Any]]:
    """The quality numbers a baseline can be confirmed on: every metric of a
    non-scenario module that the benchmark holds a minimum redline on, with
    the row's own score and that minimum. Keyed `<module>.<metric>`."""
    metrics = m.metrics or {}
    out: dict[str, dict[str, Any]] = {}
    for report in m.module_reports or []:
        if not isinstance(report, dict):
            continue
        module = str(report.get("module") or report.get("module_name") or "")
        for bound in report.get("bounds") or []:
            if not isinstance(bound, dict) or bound.get("role") != "redline":
                continue
            if bound.get("min") is None or not board.is_quality_metric(
                report, str(bound.get("metric"))
            ):
                continue
            key = f"{module}.{bound.get('metric')}"
            out[key] = {
                "score": board.as_number(metrics.get(key)),
                "previous_min": board.as_number(bound.get("min")),
            }
    return out


@router.post("/tracks/{slug}/reference", response_model=TrackReferencePlan)
async def confirm_reference(
    slug: str,
    body: TrackReferenceSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Preview or publish a reference and the floors supported by its evidence.

    Measurement-only tracks keep their sealed benchmark. Legacy native
    floors use a compatible sibling, preserving the original measurements.
    """
    track = await _track_or_404(session, slug)
    if not track.measurement_only:
        _require_rewritable(track)
    m = (
        await session.execute(
            select(BaselineMeasurement).where(
                BaselineMeasurement.id == body.measurement_id,
                BaselineMeasurement.track_id == track.id,
            )
        )
    ).scalar_one_or_none()
    if m is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"no measurement {body.measurement_id} on track {slug!r}",
        )
    if board.stale_benchmark(
        m,
        track.benchmark_config_hash,
        list(track.benchmark_config_hashes or []),
        track.measurement_batch or 0,
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "that entry was measured under a version of the benchmark the track no "
            "longer compares with; confirm one measured under the current rules",
        )
    if track.measurement_only or body.quality_metrics is not None:
        from autotune_hub import baselines

        try:
            ref, changes, sources = baselines.plan(
                track,
                m,
                metrics=body.quality_metrics or [],
                floors=body.floors,
                margin_points=body.margin_points,
                actor=principal.actor,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        plan = TrackReferencePlan(
            measurement_id=m.id,
            floors=[
                TrackReferenceFloor(
                    key=k,
                    score=ref["scores"][k],
                    floor=v,
                    previous_min=track.quality_floors.get(
                        k, track.metric_rules.get(k, {}).get("min")
                    ),
                )
                for k, v in changes.items()
            ],
        )
        if changes:
            rules, updated, _ = baselines.quality_update(track, changes)
            rows = await session.scalars(
                select(BaselineMeasurement).where(BaselineMeasurement.track_id == track.id)
            )
            for row in rows:
                if board.stale_benchmark(
                    row,
                    track.benchmark_config_hash,
                    track.benchmark_config_hashes,
                    track.measurement_batch or 0,
                ):
                    continue
                old = board.decision(
                    row, track.ranking_metric, track.quality_floors, track.metric_rules
                )
                new = board.decision(row, track.ranking_metric, updated, rules)
                if not old["failures"] and new["failures"]:
                    plan.drops.append(
                        TrackReferenceDrop(
                            measurement_id=row.id,
                            submission_id=row.submission_id,
                            name=row.name,
                            version=row.version,
                            reason=next(iter(new["failures"].values())),
                        )
                    )
        from autotune_hub.changes import reference_impact

        plan.impact = await reference_impact(session, track, principal, body, ref, changes, sources)
        plan.preview_id = plan.impact["preview_id"]
        if not body.dry_run:
            track._publisher = principal.actor
            baselines.apply(track, ref, changes, sources)
            record_event(
                session,
                "baseline_track_reference_confirmed",
                plugin="hub",
                actor=principal.actor,
                payload={"track": track.id, "measurement": m.id, "floors": changes},
            )
            await session.commit()
            await session.refresh(track)
            plan.track = await _track_out(session, track)
        return plan
    if not m.passed and not board.quality_only_failures(m):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "that entry did not pass the benchmark on its throughput or its run; a "
            "baseline has to be a sound run (one that missed only a quality floor can "
            "be confirmed: its own scores set the floors)",
        )

    scores = _quality_scores(m)
    metrics = m.metrics or {}
    floors: list[TrackReferenceFloor] = []
    for key in sorted(set(scores) | set(body.floors)):
        module, _, metric = key.rpartition(".")
        bfcl_accuracy = module.split("#")[0] == "bfcl_v4"
        if bfcl_accuracy and metric != "accuracy" and not metric.startswith("accuracy_"):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"{key} is not a BFCL accuracy metric; use Redlines for telemetry requirements",
            )
        score = scores.get(key, {}).get("score")
        if score is None:
            score = board.as_number(metrics.get(key))
        if key in body.floors:
            floor = float(body.floors[key])
        else:
            if score is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"the entry reported no value for {key}; give its floor by hand or "
                    "leave it out",
                )
            floor = floor_below(score, body.margin_points)
            if bfcl_accuracy:
                floor = max(0.0, floor)
        if bfcl_accuracy and not 0 <= floor <= 1:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                                "BFCL accuracy floors must be between 0 and 1")
        if score is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"the entry never reported {key}; it cannot be floored from this run",
            )
        if score < floor:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"{key}: the baseline itself scored {score:g}, under the floor {floor:g}; "
                "confirming would un-rank it",
            )
        floors.append(TrackReferenceFloor(
            key=key, score=score,
            previous_min=scores.get(key, {}).get("previous_min"), floor=floor,
        ))
    if not floors:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "the benchmark holds no quality floor to confirm and none was given — "
            "name one in `floors`",
        )
    wanted = {f.key: f.floor for f in floors}
    combined_floors = {**dict(track.quality_floors or {}), **wanted}

    # Use the same operating point as the board under all confirmed floors.
    others = (
        await session.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.track_id == track.id)
        )
    ).scalars().all()
    drops = []
    for row in others:
        if board.stale_benchmark(
            row,
            track.benchmark_config_hash,
            list(track.benchmark_config_hashes or []),
            track.measurement_batch or 0,
        ):
            continue
        judged = board.rejudge_bfcl(row, combined_floors)
        missed = board.below_floor(judged, combined_floors)
        reason = f"below the confirmed quality floor: {missed}" if missed else ""
        if not reason:
            for report in judged.module_reports or []:
                key = str(report.get("module") or report.get("module_name"))
                if (board.is_bfcl(report) and board.bfcl_levels(judged.metrics or {}, key)
                        and report.get("passed") is False):
                    reason = report.get("error") or "BFCL benchmark did not pass"
                    break
        if reason:
            drops.append(TrackReferenceDrop(
                measurement_id=row.id, submission_id=row.submission_id,
                name=row.name, version=row.version,
                reason=reason,
            ))

    if body.dry_run:
        return TrackReferencePlan(measurement_id=m.id, floors=floors, drops=drops)

    accuracy_only = all(
        key.partition(".")[0].split("#")[0] == "bfcl_v4" for key in wanted
    )
    prior_hash = track.benchmark_config_hash
    compatible = board.bfcl_accuracy_calibration_hashes(track)
    outcome = await anyio.to_thread.run_sync(
        _set_floors, {
            **_replacement(track), "floors": wanted,
        },
    )
    if not outcome["ok"]:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, outcome["error"])

    _record_replacement(track, outcome)
    _keep_hash_in_lineage(track, outcome["config_hash"])
    track.quality_floors = {**dict(track.quality_floors or {}), **wanted}
    reference = {
        "measurement_id": m.id,
        "submission_id": m.submission_id,
        "name": m.name,
        "version": m.version,
        "margin_points": body.margin_points,
        "scores": {f.key: f.score for f in floors},
        "confirmed_by": principal.actor,
        "confirmed_at": datetime.now(UTC).isoformat(),
    }
    current_hash = track.benchmark_config_hash
    if prior_hash and current_hash and (accuracy_only or prior_hash == current_hash):
        previous_hashes = (compatible | {prior_hash}) - {current_hash}
        if previous_hashes:
            reference["bfcl_accuracy_calibration"] = {
                "benchmark_slug": track.benchmark_slug,
                "current_hash": current_hash,
                "previous_hashes": sorted(previous_hashes),
            }
    track.reference = reference
    record_event(
        session,
        "baseline_track_reference_confirmed",
        plugin="hub",
        actor=principal.actor,
        payload={
                "track": track.id, "measurement": m.id, "floors": wanted,
                "benchmark": track.benchmark_slug, "config_hash": outcome["config_hash"],
                "drops": [d.measurement_id for d in drops], "applied": outcome["notes"],
            },
    )
    await session.commit()
    await session.refresh(track)
    stats = await _stats(session, [track])
    return TrackReferencePlan(
        measurement_id=m.id, floors=floors, drops=drops, applied=outcome["notes"],
        track=await _track_out(session, track, stats.get(track.id)),
    )


@router.post("/tracks/{slug}/redlines", response_model=BaselineTrackOut)
async def set_track_redlines(
    slug: str,
    body: TrackRedlinesSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await _legacy_change(session, slug, principal, "redlines", body)


def _set_params(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Change module params on a track's benchmark. Never raises."""
    binder = BenchmarkBinder()
    try:
        config_hash, notes = binder.set_params(
            slug=snapshot["benchmark_slug"],
            params=snapshot["params"],
            track_id=snapshot["id"],
            expected_config_hash=snapshot["expected_config_hash"],
            **({"contract": snapshot["contract"]} if snapshot.get("contract") else {}),
        )
        return {"ok": True, "config_hash": config_hash, "notes": notes,
                "binding": binder.written_binding}
    except (TemplateError, BindingError) as exc:
        return {"ok": False, "error": str(exc)}


@router.post("/tracks/{slug}/params", response_model=BaselineTrackOut)
async def set_track_params(
    slug: str,
    body: TrackParamsSet,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await _legacy_change(session, slug, principal, "params", body)


def _read_benchmark(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Export a track's benchmark. Never raises."""
    binder = BenchmarkBinder()
    try:
        doc = binder.read(slug=snapshot["benchmark_slug"], track_id=snapshot["id"])
        return {"ok": True, "doc": doc}
    except (TemplateError, BindingError) as exc:
        return {"ok": False, "error": str(exc)}


@router.get("/tracks/{slug}/benchmark/yaml", response_model=BenchmarkYamlOut)
async def track_benchmark_yaml(
    slug: str,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The track's benchmark as LLMBench's own export YAML.

    `/benchmark` above is a summary and deliberately carries no params; this
    is the view that does, so it is both what the params editor loads and the
    only way to read back what a write actually did.
    """
    track = await _track_or_404(session, slug)
    _require_rewritable(track)
    outcome = await anyio.to_thread.run_sync(
        _read_benchmark, {"id": track.id, "benchmark_slug": track.benchmark_slug}
    )
    if not outcome["ok"]:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, outcome["error"])
    return BenchmarkYamlOut(
        slug=track.benchmark_slug,
        benchmark_id=track.benchmark_id or 0,
        config_hash=track.benchmark_config_hash,
        yaml=to_yaml(outcome["doc"]),
    )


def _preview_params(snapshot: dict[str, Any]) -> dict[str, Any]:
    """What a params write would move on this track. Never raises."""
    binder = BenchmarkBinder()
    try:
        return {
            "ok": True,
            "applied": binder.preview_params(
                slug=snapshot["benchmark_slug"],
                params=snapshot["params"],
                track_id=snapshot["id"],
            ),
        }
    except (TemplateError, BindingError) as exc:
        return {"ok": False, "error": str(exc)}


def _load_doc(text: str, what: str) -> dict[str, Any]:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"{what} is not valid YAML: {exc}"
        ) from exc
    if not isinstance(doc, dict) or not doc.get("modules"):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"{what} is not a benchmark export (no modules)",
        )
    return doc


@router.post("/tracks/{slug}/template-sync", response_model=TemplateSyncOut)
async def track_template_sync(
    slug: str,
    body: TemplateSyncIn,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """What it takes to bring this track's live benchmark to what a template
    (by default its own) would create for it now — module params only, never
    written here. The answer is the params editor's two documents, so applying
    it is an ordinary params rollout: same preview, same comparable/confirm
    choice, same per-track record, benchmark id kept.

    Refused (422) when the template differs in structure — other modules, or
    other metrics on a module: only replacing the benchmark carries that."""
    track = await _track_or_404(session, slug)
    _require_rewritable(track)
    name = (body.template or track.template).strip()
    if not name:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "this track was not created from a template; name one to sync from",
        )
    try:
        template = load_template(name, await saved_templates(session))
    except TemplateError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    outcome = await anyio.to_thread.run_sync(
        _read_benchmark, {"id": track.id, "benchmark_slug": track.benchmark_slug}
    )
    if not outcome["ok"]:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, outcome["error"])
    current = outcome["doc"]
    try:
        params, notes = template_sync(current, template, gate_of(track))
    except TemplateError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    synced = yaml.safe_load(to_yaml(current))
    apply_params(synced, params)
    return TemplateSyncOut(
        template=name,
        base_yaml=to_yaml(current),
        yaml=to_yaml(synced),
        params=params,
        risk=classify_params(synced, params),
        notes=notes,
    )


@router.post("/params-rollout", response_model=ParamsRolloutOut)
async def params_rollout(
    body: ParamsRollout,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Plan against each Track independently. Stop at the first failed publication."""
    from autotune_hub.changes import apply_change, plan_change

    base_doc = _load_doc(body.base_yaml, "the document the editor loaded")
    edited_doc = _load_doc(body.yaml, "the edited document")
    try:
        params = params_diff(base_doc, edited_doc)
    except TemplateError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if not params:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "nothing changed in the YAML"
        )

    seen: set[int] = set()
    targets: list[BaselineTrack] = []
    for slug in body.tracks:
        track = await _track_or_404(session, slug)
        if track.id in seen:
            continue
        seen.add(track.id)
        _require_rewritable(track)
        if track.measurement_only and body.comparable:
            raise HTTPException(
                422, f"{slug}: changed measurement parameters require remeasurement"
            )
        targets.append(track)

    # Judged on the document as it will be: a param is inert or not in the
    # mode the module ends up in.
    risk = classify_params(edited_doc, params)
    measured = (
        await session.execute(
            select(func.count())
            .select_from(BaselineMeasurement)
            .where(BaselineMeasurement.track_id.in_([t.id for t in targets]))
        )
    ).scalar() or 0
    if not body.comparable and not body.confirm and not body.dry_run:
        if measured:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{measured} measured {'row was' if measured == 1 else 'rows were'} "
                f"taken across these {len(targets)} track(s) under the current "
                "params; they stay on the board but stop ranking. Repeat with "
                "comparable=true if the change only sharpens the same "
                "measurement, or confirm=true to un-rank them anyway.",
            )

    rows: list[ParamsRolloutTrackOut] = []
    change = {"params": {"params": params, "comparable": body.comparable,
                         "confirm": body.confirm, "note": body.note}}
    stopped_at = ""
    for slug in [t.slug for t in targets]:
        track = await _track_or_404(session, slug)
        row = ParamsRolloutTrackOut(
            slug=slug, ok=False, benchmark_config_hash=track.benchmark_config_hash,
            benchmark_config_hashes=list(track.benchmark_config_hashes or []),
        )
        rows.append(row)
        try:
            if body.dry_run:
                row.impact = await plan_change(session, slug, principal, change)
                outcome = await anyio.to_thread.run_sync(
                    _preview_params, {**_replacement(track), "params": params},
                )
                row.ok = outcome["ok"]
                row.applied = outcome.get("applied") or []
                row.error = outcome.get("error", "")
            else:
                result = await apply_change(
                    session, slug, principal, change, preview_id=(body.preview_ids or {}).get(slug),
                    legacy=body.preview_ids is None,
                )
                row.benchmark_config_hash = track.benchmark_config_hash
                row.benchmark_config_hashes = list(track.benchmark_config_hashes or [])
                row.applied = result["applied_notes"]
                row.ok = True
                await session.commit()
        except HTTPException as exc:
            row.error = str(exc.detail)
            if not body.dry_run:
                await session.rollback()
                if exc.status_code == 409 and len(rows) == 1:
                    raise
                stopped_at = slug
                break
    return ParamsRolloutOut(
        params=params, dry_run=body.dry_run, tracks=rows, stopped_at=stopped_at, risk=risk,
        measured_rows=measured,
    )


@router.post("/tracks/{slug}/retire", response_model=BaselineTrackOut)
async def retire_track(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    track = await _track_or_404(session, slug)
    if track.status == BaselineTrackStatus.RETIRED.value:
        raise HTTPException(status.HTTP_409_CONFLICT, "already retired")
    track.status = BaselineTrackStatus.RETIRED.value
    track.retired_at = datetime.now(UTC)
    record_event(
        session,
        "baseline_track_retired",
        plugin="hub",
        actor=principal.actor,
        payload={"track": track.id},
    )
    await session.commit()
    await session.refresh(track)
    stats = await _stats(session, [track])
    return await _track_out(session, track, stats.get(track.id))


@router.post("/tracks/{slug}/reopen", response_model=BaselineTrackOut)
async def reopen_track(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    track = await _track_or_404(session, slug)
    if track.status != BaselineTrackStatus.RETIRED.value:
        raise HTTPException(status.HTTP_409_CONFLICT, f"track is {track.status}, not retired")
    if not track.benchmark_slug:
        raise HTTPException(status.HTTP_409_CONFLICT, "no benchmark bound; retry it instead")
    track.status = BaselineTrackStatus.OPEN.value
    track.retired_at = None
    record_event(
        session,
        "baseline_track_reopened",
        plugin="hub",
        actor=principal.actor,
        payload={"track": track.id},
    )
    await session.commit()
    await session.refresh(track)
    stats = await _stats(session, [track])
    return await _track_out(session, track, stats.get(track.id))


@router.post("/tracks/{slug}/adopt-submissions", response_model=TrackAdoptResult)
async def adopt_submissions(
    slug: str,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Attach the track-less rows that already match this track — same served
    model, card type and benchmark — so entries made before tracks existed
    land on its board. One-off, idempotent; rows already on a track are
    never moved."""
    track = await _track_or_404(session, slug)
    if not track.benchmark_slug:
        raise HTTPException(status.HTTP_409_CONFLICT, "no benchmark bound yet")
    subs = (
        await session.execute(
            select(BaselineSubmission).where(
                BaselineSubmission.track_id.is_(None),
                BaselineSubmission.served_model_name == track.served_model_name,
                BaselineSubmission.gpu_type == track.gpu_type,
                BaselineSubmission.benchmark_slug == track.benchmark_slug,
            )
        )
    ).scalars().all()
    for s in subs:
        s.track_id = track.id
    measurements = (
        await session.execute(
            select(BaselineMeasurement).where(
                BaselineMeasurement.track_id.is_(None),
                BaselineMeasurement.served_model_name == track.served_model_name,
                BaselineMeasurement.gpu_type == track.gpu_type,
                BaselineMeasurement.benchmark_slug == track.benchmark_slug,
            )
        )
    ).scalars().all()
    for m in measurements:
        m.track_id = track.id
    record_event(
        session,
        "baseline_track_adopted_rows",
        plugin="hub",
        actor=principal.actor,
        payload={"track": track.id, "submissions": len(subs),
                     "measurements": len(measurements)},
    )
    await session.commit()
    return TrackAdoptResult(submissions=len(subs), measurements=len(measurements))


# ------------------------------------------------------------------ entries


@dataclass
class _Entry:
    """An entry's input, read against its track: what would be stored."""

    recipe: Any  # recipes.EntryRecipe | None
    engine: str
    image: str
    engine_args: dict[str, Any]
    extra_env: dict[str, str]
    extra_volumes: dict[str, str]
    nodes: int
    per_node: int
    files: dict[str, str]
    # What the Hub's warning recipe rules say about it (blocking ones refuse).
    warnings: list[str] = field(default_factory=list)


def _require_open(track: BaselineTrack) -> None:
    if track.status == BaselineTrackStatus.DRAFT.value:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "the track's benchmark is not ready yet — an admin has to retry it",
        )
    if track.status == BaselineTrackStatus.RETIRED.value:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "the track is retired; it takes no new entries"
        )


async def _read_entry(
    session: AsyncSession, track: BaselineTrack, body: TrackEntryCreate
) -> _Entry:
    """Everything an entry is checked for before it is stored, raising the
    first thing wrong with it. Shared by submitting an entry and by its
    preflight, so the two cannot disagree."""
    entry_recipe = None
    rule_warnings: list[str] = []
    if body.recipe_text.strip():
        if body.command.strip() or body.engine_args or body.extra_env or body.extra_volumes:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "give a recipe or a command with flags, env and volumes, not both: a "
                "recipe's flags, env and volumes are its values",
            )
        entry_recipe = recipes.read(
            body.recipe_text, image=body.image, served_name=track.served_model_name
        )
        rule_warnings = await recipe_rules.enforce(session, entry_recipe.recipe)
    elif body.files:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "files are mounted by a recipe entry's chart: give the config as a recipe",
        )
    parsed = parse_launch_command(body.command) if body.command.strip() else None
    wanted = (
        entry_recipe.image if entry_recipe is not None
        else body.image.strip() or (str(parsed["image"]) if parsed else "")
    )
    image, engine = resolve_track_image(
        track, wanted, recipe=entry_recipe, engine=body.engine, parsed=parsed,
    )

    if entry_recipe is not None:
        engine_args = entry_recipe.engine_args
        extra_env = entry_recipe.extra_env
        extra_volumes: dict[str, str] = {}
    else:
        engine_args = _resolved_args(engine, body.engine_args, body.command, parsed=parsed)
        # Explicit dicts win (the editor sends rows); a bare pasted command keeps
        # its env and volumes, so an agent posting only `command` loses nothing.
        extra_env = dict(body.extra_env) or (dict(parsed["extra_env"]) if parsed else {})
        extra_volumes = (
            dict(body.extra_volumes) or (dict(parsed["extra_volumes"]) if parsed else {})
        )
    # A recipe runs as written: it may carry no flags we can read at all.
    if not engine_args and entry_recipe is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "give engine_args, or a command to parse them from",
        )
    for host, target in extra_volumes.items():
        if target.split(":", 1)[0].rstrip("/") == MODEL_MOUNT:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"the track mounts its own weights at {MODEL_MOUNT}; drop the volume "
                f"{host} → {target}",
            )

    nodes, per_node = await _track_resources(
        session, track, engine, engine_args, body.machine_count, entry_recipe,
    )
    await _require_benchmark_can_report(track.benchmark_slug, track.ranking_metric)
    return _Entry(
        recipe=entry_recipe, engine=engine, image=image,
        engine_args=engine_args, extra_env=extra_env, extra_volumes=extra_volumes,
        nodes=nodes, per_node=per_node, files=dict(body.files),
        warnings=rule_warnings,
    )


@router.post(
    "/tracks/{slug}/submissions",
    response_model=BaselineSubmissionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_entry(
    slug: str,
    body: TrackEntryCreate,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Enter a track. The track supplies everything it fixes; the entry brings
    a verified image and the launch config. Card count is read off the config
    (tp×dp×pp) and checked against the widest machine of the track's card
    type, so an entry never queues for hardware that does not exist."""
    return await enter_track(slug, body, principal, session)


async def enter_track(
    slug: str,
    body: TrackEntryCreate,
    principal: Principal,
    session: AsyncSession,
    *,
    source: dict[str, Any] | None = None,
    commit: bool = True,
):
    """An entry, from a person or from the platform: a measured run entered as
    it ran, a TuningAgent result. `source` records where it came from."""
    track = await _track_or_404(session, slug, lock=body.expected_track_revision is not None)
    _require_track_revision(track, body.expected_track_revision)
    _require_open(track)
    await _require_track_machine(session, track)

    entry = await _read_entry(session, track, body)
    entry_recipe, engine, verified = entry.recipe, entry.engine, {"image": entry.image}
    engine_args, extra_env, extra_volumes = entry.engine_args, entry.extra_env, entry.extra_volumes
    nodes, per_node = entry.nodes, entry.per_node
    if entry_recipe and (source or {}).get("kind") == "handoff":
        await _require_recipe_destination(session, track, entry_recipe.recipe, entry.files)

    # The contest identity is the entrant's: a token typed here, else the one
    # they saved on their user page. Copied onto the entry rather than read
    # back at run time, so a later change to the saved token never rewrites how
    # an entry already in flight is forwarded. Empty is fine everywhere — the
    # entry is measured and ranked on our board either way.
    typed = body.contest_api_token.strip()
    contest_token_enc = (
        encrypt_secret(typed) if typed else await token_enc_of(session, principal.user.id)
    )
    if typed and body.remember_contest_token:
        await set_token_enc(session, principal.user.id, contest_token_enc)

    # Same three-step fallback for the name it is published under — except this
    # one is not a secret, and it ends at the submitter's own name rather than
    # at nothing, because an empty contributor makes LLMBench skip forwarding.
    contributor = (
        body.contributor.strip()
        or (principal.user.contributor or "").strip()
        or principal.user.username
    )
    if body.contributor.strip() and body.remember_contributor:
        principal.user.contributor = body.contributor.strip()

    scan = await bfcl_sweep_snapshot(body.bfcl_sweep, track, session)
    sub = BaselineSubmission(
        name=body.name,
        bfcl_sweep=scan,
        benchmark_pin=_track_entry_pin(track, scan),
        is_baseline=body.is_baseline,
        served_model_name=(
            entry_recipe.served_name if entry_recipe is not None else track.served_model_name
        ),
        model_path=track.model_path,
        engine=engine,
        image=str(verified["image"]),
        engine_args=engine_args,
        extra_env=extra_env,
        extra_volumes=extra_volumes,
        recipe=entry_recipe.recipe.model_dump() if entry_recipe is not None else {},
        recipe_source=body.recipe_source.strip() if entry_recipe is not None else "",
        files=dict(entry.files),
        config_hash=(
            config_hash(entry_recipe.recipe, entry.files) if entry_recipe is not None else ""
        ),
        source=dict(source or {}),
        service_port=body.service_port,
        precision=track.precision,
        gpu_type=track.gpu_type,
        gpu_count=per_node,
        machine_count=nodes,
        share_machine=body.share_machine,
        benchmark_slug=track.benchmark_slug,
        objective={"target_metric": track.ranking_metric} if track.ranking_metric else {},
        max_run_minutes=track.max_run_minutes,
        notes=body.notes,
        track_id=track.id,
        contributor=contributor,
        contest_api_token_enc=contest_token_enc,
        created_by=principal.user.id,
        created_by_name=principal.actor,
    )
    session.add(sub)
    record_event(
        session,
        "baseline_submission_created",
        plugin="hub",
        actor=principal.actor,
        payload={"model": track.served_model_name, "track": track.slug,
                     "hardware": f"{per_node}x{track.gpu_type}"
                     + (f" ×{nodes} nodes" if nodes > 1 else "")},
    )
    # Where the weights are is asked again before this entry starts, unless it
    # was asked a moment ago (its preflight does): weights are copied by hand,
    # and an entry is often submitted right after they were.
    await session.run_sync(lambda sync: hub_weights.forget(
        sync, track, older_than=hub_weights.RECENT))
    await session.flush()
    await session.run_sync(lambda sync: hub_configs.link_entry(sync, sub))
    if commit:
        await session.commit()
        await session.refresh(sub)
    else:
        # Handoff and approval own the transaction covering the receipt and its entry.
        await session.flush()
    return _out(sub, track_slug=track.slug, warnings=entry.warnings)


# ------------------------------------------------- a measured run, as an entry


@dataclass
class _RunConfig:
    """What a run ran, as AutoTune records it: the campaign's recipe with the
    run's config and image applied, the files it mounted, and their hash."""

    recipe: Recipe
    files: dict[str, str]
    config_hash: str
    image: str
    model_path: str
    gpu_type: str
    campaign_id: int | None
    job_id: int | None = None


async def _run_config(session: AsyncSession, run_id: int) -> _RunConfig:
    """The exact config a run served, with the card type it ran on: its
    job's config, or its campaign's recipe with its candidate applied."""
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no run {run_id} on record")
    job = await session.get(Job, run.job_id) if run.job_id else None
    campaign = await session.get(Campaign, run.campaign_id) if run.campaign_id else None
    candidate = await session.get(Candidate, run.candidate_id) if run.candidate_id else None
    if job is None and (campaign is None or candidate is None):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no run {run_id} on record")
    snap = run.env_snapshot or {}
    card = snap.get("card_type") or snap.get("machine_gpu_type") or ""
    if not card and run.node_id:
        node = await session.get(Node, run.node_id)
        card = node.gpu_type if node is not None else ""
    if job is not None:
        record = await session.get(ConfigRecord, job.config_id)
        recipe = Recipe.model_validate(record.recipe or {})
        files = dict(record.files or {})
        model_path = job.model_path or ""
    else:
        recipe = run_recipe(campaign, dict(candidate.config or {}), run.image or "")
        files = dict(run.files or {})
        model_path = campaign.model_path or ""
    return _RunConfig(
        recipe=recipe, files=files, config_hash=config_hash(recipe, files),
        image=recipes.image_ref(recipe), model_path=model_path,
        gpu_type=coerce_gpu_type(card or "") or "",
        campaign_id=campaign.id if campaign is not None else None,
        job_id=job.id if job is not None else None,
    )


def _same_weights(a: str, b: str) -> bool:
    return bool(a) and a.rstrip("/") == (b or "").rstrip("/")


async def _has_recipe_destination(
    session: AsyncSession, track: BaselineTrack, document: dict | None, files: dict | None,
) -> bool:
    """Ignore temporary capacity and leases, but respect the track's pool and pins."""
    from autotune_hub.orchestrator.queue import runs_recipes

    return await session.run_sync(lambda sync: any(
        runs_recipes(sync, node, document, files)
        for node in hub_weights.machines_for(sync, track, away=True)
    ))


async def _require_recipe_destination(
    session: AsyncSession, track: BaselineTrack, recipe: Recipe, files: dict,
) -> None:
    """Check the final recipe again even when a workspace started on a compatible node."""
    document = recipe.model_dump()
    if await _has_recipe_destination(session, track, document, files):
        return
    required = "Kubernetes LLMService"
    if command_recipe(document, files):
        required += " or Deployment"
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY,
        f"Track {track.slug} has no compatible {track.gpu_type} node for this recipe. "
        f"Ask an administrator to assign a {required} node to the track, then retry.",
    )


@router.get("/runs/{run_id}/tracks", response_model=list[RunTrackOption])
async def tracks_for_run(
    run_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """The open tracks this run's config could be entered in: the same
    weights on the same card type. A tuning campaign's winner goes onto the
    board this way without copying its config by hand."""
    config = await _run_config(session, run_id)
    tracks = (
        await session.execute(
            select(BaselineTrack)
            .where(BaselineTrack.status == BaselineTrackStatus.OPEN.value)
            .order_by(BaselineTrack.name)
        )
    ).scalars().all()
    return [
        RunTrackOption(
            slug=t.slug, name=t.name, image=config.image,
            image_verified=match_image(t.images or [], config.image) is not None,
        )
        for t in tracks
        if t.gpu_type == config.gpu_type and _same_weights(t.model_path, config.model_path)
    ]


@router.post(
    "/runs/{run_id}/enter",
    response_model=BaselineSubmissionOut,
    status_code=status.HTTP_201_CREATED,
)
async def enter_run(
    run_id: int,
    body: RunTrackEntry,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Enter a measured run's config in a track, exactly as it ran: the
    recipe it rendered (its config and its own image applied) and the files it
    mounted. A plain Deployment can also run a lossless command import.
    Reject incompatible tracks before accepting the entry. An admin entering a run
    whose image the track does not list adds the image to the track's verified list on the way;
    anyone else is told to ask one."""
    config = await _run_config(session, run_id)
    track = await _track_or_404(session, body.track)
    if track.gpu_type != config.gpu_type or not _same_weights(track.model_path, config.model_path):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"run {run_id} served {config.model_path or 'unknown weights'} on "
            f"{config.gpu_type or 'an unknown card'}; track {track.slug} is "
            f"{track.model_path} on {track.gpu_type}",
        )
    await _require_recipe_destination(session, track, config.recipe, config.files)
    if not track.allow_custom_image and match_image(track.images or [], config.image) is None:
        if principal.user.role != UserRole.ADMIN.value:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"{config.image} is not a verified image for this track; an admin can "
                "enter this run, which adds it",
            )
        track.images = [
            *(track.images or []),
            {"engine": config.recipe.engine, "image": config.image,
             "label": f"from run {run_id}"},
        ]
    entry = TrackEntryCreate(
        name=body.name,
        notes=body.notes or f"The config of run {run_id}.",
        recipe_text=json.dumps(config.recipe.model_dump()),
        recipe_source=f"run {run_id}",
        files=config.files,
    )
    return await enter_track(
        track.slug, entry, principal, session,
        source={"kind": "run", "run_id": run_id, "campaign_id": config.campaign_id,
                "job_id": config.job_id,
                "config_hash": config.config_hash},
    )


# ----------------------------------------------------------- where the weights are


async def _weights_of(session: AsyncSession, track: BaselineTrack) -> list[NodeWeights]:
    """Each machine of the track's card type, and whether it holds the weights
    at the track's current path (the worker checks; see weights.py)."""
    def read(sync):
        out = []
        for machine in hub_weights.machines_for(sync, track, away=True):
            found = hub_weights.verdict(sync, track, machine)
            row = hub_weights.row_of(sync, track, machine)
            out.append(NodeWeights(
                node_id=machine.id, node=machine.name, state=found.state,
                nodes=[WeightsNode(**n) for n in (row.nodes or [])] if row else [],
                checked_at=row.checked_at if row else None,
            ))
        return out

    return await session.run_sync(read)


@router.post("/tracks/{slug}/weights/check", response_model=list[NodeWeights])
async def recheck_weights(
    slug: str,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Forget what is known about where the weights are; the worker checks
    every machine again within a tick or two, and entries wait for it."""
    track = await _track_or_404(session, slug)
    for row in (await session.execute(
        select(TrackWeights).where(TrackWeights.track_id == track.id)
    )).scalars():
        await session.delete(row)
    await session.commit()
    return await _weights_of(session, track)


@router.post("/weights-check", response_model=list[NodeWeights])
async def check_weights_now(
    body: WeightsCheckIn,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Before a track exists: which machines of a card type hold a weights
    path, asked of each machine now (a k8s machine probes its nodes, which can
    take a minute). Writes nothing."""
    gpu_type = coerce_gpu_type(body.gpu_type) or body.gpu_type
    nodes = (await session.execute(
        select(Node)
        .join(Pool, Pool.id == Node.pool_id)
        .where(Pool.gpu_type == gpu_type)
        .order_by(Node.id)
    )).scalars().all()

    async def one(node: Node) -> NodeWeights:
        probe_nodes = await anyio.to_thread.run_sync(
            hub_weights.probe, MachineInfo.of(node), node.driver or "",
            node.cluster_id, body.image, body.model_path.strip(),
        )
        present = hub_weights.summarize(probe_nodes)
        state = {True: "present", False: "absent"}.get(present, "unknown")
        return NodeWeights(node_id=node.id, node=node.name, state=state,
                              nodes=[WeightsNode(**n) for n in probe_nodes])

    results: list[NodeWeights] = []

    async def collect(node: Node) -> None:
        results.append(await one(node))

    async with anyio.create_task_group() as group:
        for node in nodes:
            group.start_soon(collect, node)
    return sorted(results, key=lambda r: r.node_id)


# ----------------------------------------------------------------- preflight
#
# The whole way an entry goes, checked step by step without submitting it:
# would the submit take it, does its recipe render on the cluster, can the
# benchmark rank it, and on each machine it could use — is the machine ours to
# use, are its cards free, where are the weights (and the cards), does the node
# pull the image and mount the weights. Streamed one step at a time.


def _check(key: str, label: str, status: str, detail: str = "", hint: str = "",
           group: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "status": status, "detail": detail, "hint": hint,
            "group": group}


def _weights_check(sync, track: BaselineTrack, node: Node, per_node: int,
                   group: str) -> dict[str, Any]:
    found = hub_weights.verdict(sync, track, node)
    row = hub_weights.row_of(sync, track, node)
    nodes = list(row.nodes or []) if row is not None else []
    label = "Weights"
    key = f"weights:{node.id}"

    def node_line(n: dict) -> str:
        cards = n.get("cards")
        have = "has the weights" if n.get("present") is True else (
            "no weights" if n.get("present") is False else "could not tell")
        return f"{n.get('node')}: {have}" + (f", {cards} card(s)" if cards is not None else "")

    lines = "; ".join(node_line(n) for n in nodes)
    if found.state == "absent":
        return _check(key, label, "fail", found.detail, "Check the track model path or "
                      "copy the weights to the selected nodes, then check again.", group)
    if found.state == "nocards":
        return _check(key, label, "fail", f"{found.detail} ({lines})", "Copy the weights to "
                      "a node that offers the cards.", group)
    if found.state == "unknown":
        return _check(key, label, "warn", f"could not tell ({lines}); the launch finds out",
                      group=group)
    if found.state == "checking":
        return _check(key, label, "warn", "not answered in time; an entry waits for it",
                      group=group)
    short = [n for n in nodes if n.get("present") is True and n.get("cards")
             and int(n["cards"]) < per_node]
    if found.narrow or short:
        return _check(key, label, "warn", f"runs go to {', '.join(found.nodes)} only ({lines})",
                      group=group)
    return _check(key, label, "pass", lines or "here", group=group)


def _render_check(recipe_dict: dict, machine: Node, model_path: str) -> dict[str, Any]:
    """The LLMService a run would create on the machine's cluster: the
    cluster's layer composed onto the recipe, and the platform's launch checks
    on the result (cards named twice, a chart too old for the cluster's card
    resource, an input left unanswered)."""
    from app.plugin_api import LaunchSpec, recipe_shape

    recipe = Recipe.model_validate(recipe_dict)
    driver = get_driver("k8s", cluster_id=machine.cluster_id)
    if not hasattr(driver, "manifest"):
        return _check("render", "Renders on the cluster", "skip",
                      "the cluster does not launch LLMServices")
    spec = LaunchSpec(
        run_id=0, machine=MachineInfo.of(machine), engine=recipe.engine, image=recipe.image,
        model_path=model_path, served_model_name=recipe.served_name, recipe=recipe_dict,
    )
    try:
        _, obj = driver.manifest(spec)
    except Exception as exc:  # noqa: BLE001 — the reason is the report
        return _check("render", "Renders on the cluster", "fail", str(exc)[:600])
    site = next((layer["values"] for layer in obj["spec"]["layers"]
                 if layer["name"] == "site"), {})
    model = site.get("model") or {}
    parts = [f"chart {obj['spec']['chart']['name']} {obj['spec']['chart']['version']}",
             f"{recipe_shape(recipe).total_gpus} card(s)"]
    if model.get("gpuResource"):
        parts.append(f"requested as {model['gpuResource']}")
    if site.get("schedulerName"):
        parts.append(f"scheduler {site['schedulerName']}")
    return _check("render", "Renders on the cluster", "pass", ", ".join(parts))


def _benchmark_check(track: BaselineTrack) -> dict[str, Any]:
    from app.plugin_api import LLMBenchClient

    catalog = preflight.benchmark_catalog(LLMBenchClient())
    found = preflight.benchmark_check("benchmark", "Benchmark", track.benchmark_slug, catalog,
                                      track.ranking_metric or "")
    return {**found.as_dict(), "group": ""}


def _node_checks(machine: Node, image: str, model_path: str, cards: int,
                 port: int) -> list[dict[str, Any]]:
    """Run the platform preflight. An empty model_path skips a mount already
    checked by the Hub's per-node probe, without skipping the image pull."""
    info = MachineInfo.of(machine)
    driver = get_driver(machine.driver or "ssh_docker", cluster_id=machine.cluster_id)
    try:
        if hasattr(driver, "_ssh"):
            found = preflight.inspect(driver, info, image=image, model_path=model_path,
                                      volumes={}, port=port, widest_candidate_cards=cards)
        elif hasattr(driver, "preflight"):
            found = driver.preflight(info, image=image, model_path=model_path,
                                     widest_candidate_cards=cards)
        else:
            return [_check(f"node:{machine.id}", "Node", "skip",
                           f"the {driver.name} substrate has no preflight", group=machine.name)]
    except Exception as exc:  # noqa: BLE001 — the reason is the report
        return [_check(f"node:{machine.id}", "Node", "fail", f"the probe failed: {exc}"[:600],
                       group=machine.name)]
    return [{**c.as_dict(), "key": f"{c.key}:{machine.id}", "group": machine.name}
            for c in found]


@router.post("/tracks/{slug}/preflight")
async def preflight_entry(
    slug: str,
    body: TrackEntryPreflight,
    stream: bool = False,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Every check an entry meets on its way to a measurement, without
    submitting it. With no entry in the body, the track itself: its first
    verified image, on every machine it could use.

    `stream=true` answers as it goes, one JSON object per line
    (application/x-ndjson): {"event": "start", key, label, group} as a check
    begins, {"event": "step", ...the check} as it ends ({"event": "end", key}
    when it answered as several checks under keys of their own), and last {"event":
    "done", ok, runs_on, steps}. Without it, the done object alone. A step's
    status is pass, warn (it runs, but read this), fail (it will not run
    there) or skip (could not be checked)."""
    track = await _track_or_404(session, slug)
    raw = dict(body.model_extra or {})
    has_entry = bool(raw.get("command") or raw.get("recipe_text") or raw.get("engine_args"))
    lock = anyio.Lock()

    async def run(emit) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []

        async def step(found: dict[str, Any]) -> dict[str, Any]:
            steps.append(found)
            await emit({"event": "step", **found})
            return found

        async def start(key: str, label: str, group: str = "") -> None:
            await emit({"event": "start", "key": key, "label": label, "group": group})

        def done(runs_on: list[str]) -> dict[str, Any]:
            ok = bool(runs_on) and not any(
                s["status"] == "fail" for s in steps if not s.get("group"))
            return {"event": "done", "ok": ok, "runs_on": runs_on, "steps": steps}

        # -- the entry, as the submit would read it
        await start("entry", "Entry" if has_entry else "Track")
        image = str((track.images or [{}])[0].get("image") or "")
        per_node, nodes_wanted, recipe_dict = 1, 1, {}
        try:
            _require_open(track)
            await _require_track_machine(session, track)
            if has_entry:
                raw.setdefault("name", "preflight")
                draft = TrackEntryCreate.model_validate(raw)
                await bfcl_sweep_snapshot(draft.bfcl_sweep, track, session)
                entry = await _read_entry(session, track, draft)
                image, per_node, nodes_wanted = entry.image, entry.per_node, entry.nodes
                recipe_dict = entry.recipe.recipe.model_dump() if entry.recipe else {}
                detail = (f"{entry.engine}, {entry.image}, {per_node} card(s)"
                          + (f" × {nodes_wanted} nodes" if nodes_wanted > 1 else ""))
                await step(_check("entry", "Entry", "pass", detail))
                if entry.recipe is not None:
                    for w in recipe_warnings(entry.recipe.recipe):
                        await step(_check("recipe", "Recipe", "warn", w))
                for w in entry.warnings:
                    await step(_check("recipe-rules", "Recipe rules", "warn", w))
            else:
                await step(_check("entry", "Track", "pass",
                                  f"open; checked with its image {image or '(none)'}"))
        except HTTPException as exc:
            await step(_check("entry", "Entry" if has_entry else "Track", "fail",
                              str(exc.detail)))
            return done([])
        except Exception as exc:  # pydantic's message names the field
            await step(_check("entry", "Entry", "fail", str(exc)[:600]))
            return done([])

        # -- the benchmark
        await start("benchmark", "Benchmark")
        await step(await anyio.to_thread.run_sync(_benchmark_check, track))

        # -- the nodes it could use
        def candidates(sync) -> list[Node]:
            return hub_weights.machines_for(sync, track, away=True)

        machines = await session.run_sync(candidates)
        if not machines:
            await step(_check("machines", "Nodes", "fail",
                              f"no {track.gpu_type} node is registered"
                              + (f" (the track is pinned to pool #{track.pool_id})"
                                 if track.pool_id else "")))
            return done([])

        def readiness(sync, machine: Node) -> tuple[dict, dict]:
            from autotune_hub.orchestrator.controller import machine_unusable

            probe_sub = BaselineSubmission(
                name="preflight", gpu_type=track.gpu_type, gpu_count=per_node,
                machine_count=nodes_wanted, engine_args={}, recipe=recipe_dict,
                files=dict(raw.get("files") or {}),
                share_machine=bool(raw.get("share_machine")), track_id=track.id,
            )
            why = machine_unusable(sync, probe_sub, machine, per_node, weights_too=False)
            ready = _check(f"ready:{machine.id}", "Ready", "fail" if why else "pass",
                           why or f"{machine.state}, {machine.gpu_count} card(s)",
                           group=machine.name)
            busy = busy_reason(sync, machine, cards=per_node, share=probe_sub.share_machine)
            free = _check(f"cards:{machine.id}", "Free cards", "warn" if busy else "pass",
                          f"busy now: {busy}; an entry waits its turn" if busy
                          else f"{per_node} free now", group=machine.name)
            return ready, free

        async def one(machine: Node, runs_on: list[str]) -> None:
            mine: list[dict] = []
            async with lock:
                ready, free = await session.run_sync(lambda sync: readiness(sync, machine))
            for found in (ready, free):
                await start(found["key"], found["label"], machine.name)
                mine.append(await step(found))
            if ready["status"] == "fail":
                return
            if recipe_dict and (machine.driver or "") == "k8s":
                await start(f"render:{machine.id}", "Renders on the cluster", machine.name)
                found = await anyio.to_thread.run_sync(
                    _render_check, recipe_dict, machine, track.model_path)
                mine.append(await step({**found, "key": f"render:{machine.id}",
                                        "group": machine.name}))
            pending_weights = None
            if track.model_path:
                await start(f"weights:{machine.id}", "Weights", machine.name)
                nodes = await anyio.to_thread.run_sync(
                    hub_weights.probe, MachineInfo.of(machine), machine.driver or "",
                    machine.cluster_id, image, track.model_path)
                async with lock:
                    def write(sync):
                        hub_weights.record(
                            sync, track.id, machine.id, track.model_path, nodes,
                            node_selector=machine.effective_node_selector,
                        )
                        sync.flush()
                        return _weights_check(sync, track, machine, per_node, machine.name)
                    found = await session.run_sync(write)
                    await session.commit()
                # A generic mount on an arbitrary pool node must not override a
                # definitive per-node answer. Only retry an inconclusive probe.
                if hub_weights.summarize(nodes) is None:
                    pending_weights = found
                else:
                    mine.append(await step(found))
            await start(f"node:{machine.id}", "Node and image", machine.name)
            checks = await anyio.to_thread.run_sync(
                _node_checks, machine, image, track.model_path if pending_weights else "",
                per_node, int(raw.get("service_port") or 28200),
            )
            for found in checks:
                if found["key"] == f"model_path:{machine.id}":
                    if pending_weights and found["status"] in ("pass", "fail"):
                        pending_weights = _check(
                            pending_weights["key"], "Weights", found["status"], found["detail"],
                            found.get("hint", ""), machine.name,
                        )
                    continue
                mine.append(await step(found))
            if pending_weights:
                mine.append(await step(pending_weights))
            # Its checks came back under their own keys (node, image...).
            await emit({"event": "end", "key": f"node:{machine.id}"})
            if not any(s["status"] == "fail" for s in mine):
                runs_on.append(machine.name)

        runs_on: list[str] = []
        async with anyio.create_task_group() as group:
            for machine in machines:
                group.start_soon(one, machine, runs_on)
        if nodes_wanted > 1:
            choices = placement_groups(
                [m for m in machines if m.name in runs_on], nodes_count=nodes_wanted,
            )
            if not choices:
                await step(_check("topology", "Topology", "fail",
                                  f"no pool can fit {nodes_wanted} eligible nodes together"))
                return done([])
            runs_on = [m.name for _, members in choices for m in members]
        return done(sorted(set(runs_on)))

    if not stream:
        async def ignore(_: dict) -> None:
            return None
        return await run(ignore)

    async def events():
        send, receive = anyio.create_memory_object_stream[dict](max_buffer_size=256)

        async def worker() -> None:
            async with send:
                await send.send(await run(send.send))

        async with anyio.create_task_group() as tg, receive:
            tg.start_soon(worker)
            async for event in receive:
                yield json.dumps(event, default=str) + "\n"

    return StreamingResponse(
        events(), media_type="application/x-ndjson",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )
