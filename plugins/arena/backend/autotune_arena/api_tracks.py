"""Tournament Track slot management, Tournament-native Track creation/editing,
Pin & Sync, and unified machine-pool preflight."""

from __future__ import annotations

from typing import Any

import anyio
from app.plugin_api import (
    ApiError,
    ConfigRecord,
    Principal,
    get_async_session,
    get_principal,
    now,
    parse_recipe,
    preflight_pool,
    record_config,
    record_event,
    require_admin_principal,
    resolve_placement_nodes,
)
from autotune_hub.public import (
    BaselineTrack,
    create_track_for_arena,
    set_track_gate_for_arena,
    set_track_redlines_for_arena,
    submit_baseline_init_entry,
    track_nodes,
    update_track_for_arena,
)
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from autotune_arena import api_helpers as h
from autotune_arena import sync
from autotune_arena.models import (
    ArenaTournament,
    ArenaTrackSlot,
    TrackSlotStatus,
)

router = APIRouter()


def _tournament_or_404(session: Session, slug: str) -> ArenaTournament:
    t = session.scalars(select(ArenaTournament).where(ArenaTournament.slug == slug)).first()
    if t is None:
        raise ApiError(404, "not_found", f"no tournament {slug!r}")
    return t


def _slot_or_404(session: Session, tournament_id: int, track_slug: str) -> ArenaTrackSlot:
    s = session.scalars(
        select(ArenaTrackSlot).where(
            ArenaTrackSlot.tournament_id == tournament_id,
            ArenaTrackSlot.track_slug == track_slug,
        )
    ).first()
    if s is None:
        raise ApiError(404, "not_found", f"tournament has no track slot {track_slug!r}")
    return s


def _resolve_baseline_config(
    session: Session, raw: Any, actor: str, model_name: str
) -> ConfigRecord | None:
    if raw is None:
        return None
    if isinstance(raw, int) or (isinstance(raw, str) and raw.isdigit()):
        row = session.get(ConfigRecord, int(str(raw)))
        if row is None:
            raise ApiError(404, "not_found", f"no config {raw}")
        return row
    if isinstance(raw, dict) and raw.get("id") and str(raw["id"]).isdigit():
        row = session.get(ConfigRecord, int(str(raw["id"])))
        if row is None:
            raise ApiError(404, "not_found", f"no config {raw['id']}")
        return row
    if isinstance(raw, dict) and raw.get("recipe_text"):
        parsed = parse_recipe(str(raw["recipe_text"]))
        return record_config(
            session,
            parsed.recipe,
            dict(raw.get("files") or {}),
            model=model_name,
            origin_kind="arena_init",
            actor=actor,
        )
    if isinstance(raw, str) and raw.strip():
        parsed = parse_recipe(raw)
        return record_config(
            session, parsed.recipe, model=model_name, origin_kind="arena_init", actor=actor
        )
    raise ApiError(
        422,
        "invalid",
        "baseline_config must be a config id, launch command, or {recipe_text, files?}",
        [{"path": "/baseline_config", "message": "invalid"}],
    )


@router.post(
    "/tournaments/{slug}/tracks",
    status_code=201,
    summary="Adopt an existing Hub Track or create a new Track directly in this Tournament",
)
async def add_track_to_tournament(
    slug: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    # Path A: Tournament-native new Hub Track creation
    if isinstance(body.get("create_track"), dict):
        try:
            created = await create_track_for_arena(db, principal, body["create_track"])
        except HTTPException as exc:
            raise ApiError(exc.status_code, "invalid", str(exc.detail)) from exc
        track_slug = created.slug
    else:
        track_slug = str(body.get("track_slug") or "").strip()
        if not track_slug:
            raise ApiError(
                422,
                "invalid",
                "supply track_slug (adopt) or create_track (new Hub Track)",
                [{"path": "/track_slug", "message": "required"}],
            )

    def _prepare(session: Session) -> tuple[int, bool, int | None]:
        t = _tournament_or_404(session, slug)
        track = session.scalars(
            select(BaselineTrack).where(BaselineTrack.slug == track_slug)
        ).first()
        if track is None:
            raise ApiError(404, "not_found", f"no Hub track {track_slug!r}")
        existing = session.scalars(
            select(ArenaTrackSlot).where(
                ArenaTrackSlot.tournament_id == t.id, ArenaTrackSlot.track_slug == track_slug
            )
        ).first()
        if existing is not None:
            raise ApiError(
                409, "conflict", f"track {track_slug!r} is already in tournament {slug!r}"
            )

        snap, rev, ref = sync.live_track_snapshot(session, track)
        pool_id, pinned_node_ids = h.resolve_arena_placement(
            session,
            pool_ref=body.get("pool_id") if body.get("pool_id") is not None else body.get("pool"),
            node_refs=body.get("pinned_node_ids") or body.get("nodes"),
            parent_pool_id=t.pool_id,
            parent_node_ids=list(t.pinned_node_ids or []) or None,
        )
        weight = float(body.get("weight", 1.0))
        if weight <= 0:
            raise ApiError(
                422, "invalid", "weight must be > 0", [{"path": "/weight", "message": ">0"}]
            )

        baseline_cfg = _resolve_baseline_config(
            session, body.get("baseline_config"), principal.actor, track.model_name
        )
        need_init = ref is None
        if need_init and baseline_cfg is None and not body.get("allow_uninitialized"):
            raise ApiError(
                422,
                "reference_required",
                f"track {track_slug!r} has no confirmed reference baseline yet; provide "
                "baseline_config to auto-initialize it, or confirm a reference on the Hub first",
                [{"path": "/baseline_config", "message": "required for fresh track"}],
            )

        slot = ArenaTrackSlot(
            tournament_id=t.id,
            track_slug=track_slug,
            weight=weight,
            status=(
                TrackSlotStatus.INITIALIZING.value if need_init else TrackSlotStatus.ACTIVE.value
            ),
            pinned_revision_id=rev,
            pinned_snapshot=snap,
            pinned_reference_value=ref.get("objective_value") if ref else None,
            pinned_reference_measurement_id=ref.get("measurement_id") if ref else None,
            pinned_start_config_id=(
                (ref.get("config_id") if ref else None)
                or (baseline_cfg.id if baseline_cfg else None)
            ),
            budget_override=dict(body.get("budget_override") or {}),
            pool_id=pool_id,
            pinned_node_ids=pinned_node_ids,
            init_margin_points=float(body.get("init_margin_points", 2.0)),
            added_at=now(),
            synced_at=None if need_init else now(),
        )
        session.add(slot)
        session.flush()
        if not need_init:
            sync.pin_target(session, slot)
            sync.schedule_backfill_for_slot(session, t, slot, trigger_reason="track_added")
        record_event(
            session,
            "arena_track_added",
            plugin="arena",
            actor=principal.actor,
            payload={"tournament": t.slug, "track": track_slug, "status": slot.status},
        )
        return slot.id, need_init, (baseline_cfg.id if baseline_cfg else None)

    slot_id, need_init, baseline_cfg_id = await db.run_sync(_prepare)
    await db.commit()

    # If fresh track needs baseline auto-init and baseline_config was provided, submit Hub entry
    if need_init and baseline_cfg_id is not None:
        cfg = await db.get(ConfigRecord, baseline_cfg_id)
        if cfg is not None:
            try:
                sub = await submit_baseline_init_entry(
                    db, principal, track_slug, config=cfg, name=f"{track_slug}-arena-baseline"
                )
                slot_row = await db.get(ArenaTrackSlot, slot_id)
                if slot_row is not None:
                    slot_row.init_submission_id = sub.id
                    await db.commit()
            except Exception as exc:  # noqa: BLE001
                slot_row = await db.get(ArenaTrackSlot, slot_id)
                if slot_row is not None:
                    slot_row.init_error = f"failed to queue baseline init: {exc}"[:500]
                    await db.commit()

    return await db.run_sync(lambda s: h.slot_out(s, s.get(ArenaTrackSlot, slot_id)))


@router.patch("/tournaments/{slug}/tracks/{track_slug}", summary="Update a Tournament Track slot")
async def update_track_slot(
    slug: str,
    track_slug: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _update(session: Session) -> int:
        t = _tournament_or_404(session, slug)
        slot = _slot_or_404(session, t.id, track_slug)
        if "weight" in body and body["weight"] is not None:
            w = float(body["weight"])
            if w <= 0:
                raise ApiError(422, "invalid", "weight must be > 0")
            slot.weight = w
        if "status" in body and body["status"] is not None:
            st = str(body["status"])
            if st not in (
                TrackSlotStatus.ACTIVE.value,
                TrackSlotStatus.PAUSED.value,
                TrackSlotStatus.RETIRED.value,
            ):
                raise ApiError(422, "invalid", "status must be active|paused|retired")
            slot.status = st
        if "budget_override" in body and isinstance(body["budget_override"], dict):
            slot.budget_override = dict(body["budget_override"])
        if any(k in body for k in ("pool_id", "pool", "pinned_node_ids", "nodes")):
            pool_ref = (
                body.get("pool_id")
                if "pool_id" in body
                else body.get("pool")
                if "pool" in body
                else slot.pool_id
            )
            node_refs = (
                body.get("pinned_node_ids")
                if "pinned_node_ids" in body
                else body.get("nodes")
                if "nodes" in body
                else slot.pinned_node_ids
            )
            slot.pool_id, slot.pinned_node_ids = h.resolve_arena_placement(
                session,
                pool_ref=pool_ref,
                node_refs=node_refs,
                parent_pool_id=t.pool_id,
                parent_node_ids=list(t.pinned_node_ids or []) or None,
            )
        if slot.status == TrackSlotStatus.ACTIVE.value and body.get("status") == "active":
            if not slot.pinned_reference_measurement_id:
                raise ApiError(409, "reference_required", "a baseline must be confirmed first")
            sync.schedule_backfill_for_slot(session, t, slot, trigger_reason="track_resumed")
        return slot.id

    slot_id = await db.run_sync(_update)
    await db.commit()
    return await db.run_sync(lambda s: h.slot_out(s, s.get(ArenaTrackSlot, slot_id)))


@router.post(
    "/tournaments/{slug}/tracks/{track_slug}/sync",
    summary="Pin & Sync a Tournament Track slot against live Hub Track changes (supports dry_run)",
)
async def sync_track_slot(
    slug: str,
    track_slug: str,
    dry_run: bool = Query(True),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _do(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
        slot = _slot_or_404(session, t.id, track_slug)
        track = session.scalars(
            select(BaselineTrack).where(BaselineTrack.slug == track_slug)
        ).first()
        if track is None:
            raise ApiError(404, "not_found", f"Hub track {track_slug!r} no longer exists")
        if dry_run:
            return {**sync.preview_sync(session, t, slot, track), "dry_run": True}
        return {**sync.apply_sync(session, t, slot, track, actor=principal.actor), "dry_run": False}

    res = await db.run_sync(_do)
    if not dry_run:
        await db.commit()
    return res


@router.post(
    "/tournaments/{slug}/tracks/{track_slug}/edit-track",
    summary="Tournament-native Hub Track edit with dry-run impact preview and immediate Pin & Sync",
)
async def edit_hub_track_from_tournament(
    slug: str,
    track_slug: str,
    body: dict[str, Any] = Body(...),
    dry_run: bool = Query(True),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    """Edit the underlying Hub Track directly from the Tournament.

    `dry_run=true` previews the exact impact class (`metadata` | `rejudge` | `breaking`)
    before mutating the Hub Track; `dry_run=false` applies the Hub Track edit and runs
    Pin & Sync on this Tournament slot automatically.
    """
    if not body or any(
        k not in {"gate", "redlines", "update"} or not isinstance(v, dict) for k, v in body.items()
    ):
        raise ApiError(422, "invalid", "expected update, gate or redlines")
    if "slug" in body.get("update", {}):
        raise ApiError(422, "invalid", "a slot cannot rename its Hub track slug")
    if "gate" in body:
        gate = body["gate"].get("gate") or body["gate"]
        if not isinstance(gate, dict) or not {"ttft_ms", "min_request_output_tps"} <= gate.keys():
            raise ApiError(422, "invalid", "gate requires both TTFT and minimum output TPS")
        body["gate"] = {"gate": gate, "confirm": body["gate"].get("confirm") is True}
        if not dry_run and not body["gate"]["confirm"]:
            raise ApiError(422, "invalid", "confirm the benchmark change before applying")
    if dry_run:

        def _preview(session: Session) -> dict[str, Any]:
            t = _tournament_or_404(session, slug)
            slot = _slot_or_404(session, t.id, track_slug)
            track = session.scalars(
                select(BaselineTrack).where(BaselineTrack.slug == track_slug)
            ).first()
            if track is None:
                raise ApiError(404, "not_found", f"no Hub track {track_slug!r}")
            sim_snap, _, _ = sync.live_track_snapshot(session, track)
            if isinstance(body.get("update"), dict):
                u = body["update"]
                if "ranking_metric" in u and u["ranking_metric"] is not None:
                    sim_snap["ranking_metric"] = str(u["ranking_metric"])
                if isinstance(u.get("metric_rules"), dict):
                    sim_snap["evaluation"]["metrics"] = u["metric_rules"]
                    rule = u["metric_rules"].get(sim_snap["ranking_metric"]) or {}
                    sim_snap["direction"] = rule.get("direction") or sim_snap["direction"]
                if "images" in u and u["images"] is not None:
                    sim_snap["images"] = sorted(
                        str(i.get("image") if isinstance(i, dict) else i) for i in u["images"]
                    )
                if "allow_custom_image" in u and u["allow_custom_image"] is not None:
                    sim_snap["allow_custom_image"] = bool(u["allow_custom_image"])
            if isinstance(body.get("gate"), dict):
                sim_snap["slo"] = dict(body["gate"].get("gate") or body["gate"])
            if isinstance(body.get("redlines"), dict):
                floors = dict(sim_snap.get("quality_floors") or {})
                floors.update(body["redlines"].get("floors") or {})
                sim_snap["quality_floors"] = floors
            return {**sync.preview_sync(session, t, slot, track, sim_snap), "dry_run": True}

        return await db.run_sync(_preview)

    # Validate the slot before any Hub service commits its own changes.
    await db.run_sync(lambda s: _slot_or_404(s, _tournament_or_404(s, slug).id, track_slug))
    try:
        if isinstance(body.get("update"), dict):
            await update_track_for_arena(db, principal, track_slug, body["update"])
        if isinstance(body.get("gate"), dict):
            await set_track_gate_for_arena(db, principal, track_slug, body["gate"])
        if isinstance(body.get("redlines"), dict):
            await set_track_redlines_for_arena(db, principal, track_slug, body["redlines"])
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    except HTTPException as exc:
        raise ApiError(exc.status_code, "invalid", str(exc.detail)) from exc

    def _sync(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
        slot = _slot_or_404(session, t.id, track_slug)
        track = session.scalars(
            select(BaselineTrack).where(BaselineTrack.slug == track_slug)
        ).first()
        assert track is not None
        preview = sync.preview_sync(session, t, slot, track)
        if preview["reference_required"]:
            return {**preview, "dry_run": False, "applied": False}
        return {**sync.apply_sync(session, t, slot, track, actor=principal.actor), "dry_run": False}

    res = await db.run_sync(_sync)
    await db.commit()
    return res


@router.post(
    "/tournaments/{slug}/tracks/{track_slug}/preflight",
    summary="Run unified machine-pool preflight for a Tournament Track slot",
)
async def preflight_track_slot(
    slug: str,
    track_slug: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _load(session: Session):
        t = _tournament_or_404(session, slug)
        slot = _slot_or_404(session, t.id, track_slug)
        track = session.scalars(
            select(BaselineTrack).where(BaselineTrack.slug == track_slug)
        ).first()
        if track is None:
            raise ApiError(404, "not_found", f"no Hub track {track_slug!r}")
        if slot.pool_id or slot.pinned_node_ids:
            nodes = resolve_placement_nodes(
                session,
                pool_id=slot.pool_id,
                node_ids=list(slot.pinned_node_ids or []) or None,
                include_away=True,
            )
        elif t.pool_id or t.pinned_node_ids:
            nodes = resolve_placement_nodes(
                session,
                pool_id=t.pool_id,
                node_ids=list(t.pinned_node_ids or []) or None,
                include_away=True,
            )
        else:
            nodes = track_nodes(session, track, include_away=True)
        budget = {**(t.budget or {}), **(slot.budget_override or {})}
        min_cards = int(budget.get("max_gpus") or 1)
        imgs = [str(i.get("image") or "") for i in (track.images or []) if isinstance(i, dict)]
        return nodes, track.model_path or "", imgs, min_cards

    nodes, model_path, imgs, min_cards = await db.run_sync(_load)
    res = await anyio.to_thread.run_sync(
        lambda: preflight_pool(nodes, model_path=model_path, images=imgs, min_cards=min_cards)
    )
    return {"tournament": slug, "track_slug": track_slug, **res}
