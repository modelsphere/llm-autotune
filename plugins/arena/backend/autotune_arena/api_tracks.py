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
    grant_nodes,
    now,
    parse_recipe,
    preflight_pool,
    record_config,
    record_event,
    require_admin_principal,
)
from autotune_hub.public import (
    apply_change,
    create_track_for_arena,
    find_track,
    plan_change,
    revision_numbers,
    submit_baseline_init_entry,
)
from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from autotune_arena import api_helpers as h
from autotune_arena import scoring, sync
from autotune_arena.models import (
    ArenaTrackSlot,
    TrackSlotStatus,
)

router = APIRouter()


def _slot_or_404(session: Session, tournament_id: int, track_slug: str) -> ArenaTrackSlot:
    track = find_track(session, track_slug)
    s = session.scalars(
        select(ArenaTrackSlot).where(
            ArenaTrackSlot.tournament_id == tournament_id,
            ArenaTrackSlot.track_id == track.id if track else
            (ArenaTrackSlot.track_id.is_(None) & (ArenaTrackSlot.track_slug == track_slug)),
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
        # Reject an archived tournament before creating anything in the shared Hub.
        await db.run_sync(h.tournament_or_404, slug, write=True)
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
        t = h.tournament_or_404(session, slug, write=True)
        track = find_track(session, track_slug)
        if track is None:
            raise ApiError(404, "not_found", f"no Hub track {track_slug!r}")
        existing = session.scalars(
            select(ArenaTrackSlot).where(
                ArenaTrackSlot.tournament_id == t.id, ArenaTrackSlot.track_id == track.id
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
        weight = scoring.weight(body.get("weight", 1.0))

        baseline_cfg = _resolve_baseline_config(
            session, body.get("baseline_config"), principal.actor, track.model_name
        )
        start_cfg = _resolve_baseline_config(
            session, body.get("start_config"), principal.actor, track.model_name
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
            track_id=track.id,
            track_slug=track.slug,
            weight=weight,
            status=(
                TrackSlotStatus.INITIALIZING.value if need_init else TrackSlotStatus.ACTIVE.value
            ),
            pinned_revision_id=rev,
            pinned_snapshot=snap,
            pinned_reference_value=ref.get("objective_value") if ref else None,
            pinned_reference_measurement_id=ref.get("measurement_id") if ref else None,
            pinned_start_config_id=(
                (start_cfg.id if start_cfg else None)
                or (ref.get("config_id") if ref else None)
                or (baseline_cfg.id if baseline_cfg else None)
            ),
            budget_override=h.slot_budget_override(body.get("budget_override", {})),
            pool_id=pool_id,
            pinned_node_ids=pinned_node_ids,
            init_margin_points=float(body.get("init_margin_points", 2.0)),
            added_at=now(),
            synced_at=None if need_init else now(),
        )
        h.run_placement(session, t, slot, track, require_pool=False)
        if slot.budget_override.get("llm_cost_usd") is not None:
            h.validate_llm_budget(session, t, slot=slot)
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
        t = h.tournament_or_404(session, slug, write=True)
        slot = _slot_or_404(session, t.id, track_slug)
        if "weight" in body and body["weight"] is not None:
            w = scoring.weight(body["weight"])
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
        if "budget_override" in body:
            previous = (slot.budget_override or {}).get("llm_cost_usd")
            slot.budget_override = h.slot_budget_override(body["budget_override"])
            cap = slot.budget_override.get("llm_cost_usd")
            if cap is not None and cap != previous:
                h.validate_llm_budget(session, t, slot=slot)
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
        track = sync.slot_track(session, slot)
        if track is not None:
            h.run_placement(session, t, slot, track, require_pool=False)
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
    revision_id: str | None = Query(None),
    preview_id: str | None = Query(None),
    dry_run: bool = Query(True),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _do(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug, write=not dry_run)
        slot = _slot_or_404(session, t.id, track_slug)
        track = find_track(session, track_slug, lock=not dry_run)
        if track is None or track.id != slot.track_id:
            raise ApiError(404, "not_found", f"Hub track {track_slug!r} no longer exists")
        if dry_run:
            return {**sync.preview_sync(session, t, slot, track, revision_id=revision_id),
                    "dry_run": True}
        if not preview_id:
            raise ApiError(
                409, "preview_required", "Preview the selected revision before switching"
            )
        session.refresh(slot, with_for_update=True)
        result = sync.apply_sync(session, t, slot, track, actor=principal.actor,
                                 revision_id=revision_id, preview_id=preview_id)
        return {**result, "dry_run": False}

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
    """Publish a shared change; switching a breaking slot requires its own confirmation."""
    slot_id = await db.run_sync(
        lambda s: _slot_or_404(
            s, h.tournament_or_404(s, slug, write=not dry_run).id, track_slug
        ).id
    )
    if "gate" in body and isinstance(body["gate"], dict) and "gate" not in body["gate"]:
        body["gate"] = {"gate": body["gate"]}
    try:
        if dry_run:
            plan = await plan_change(db, track_slug, principal, body)
        else:
            token = body.pop("preview_id", None)
            plan = await apply_change(db, track_slug, principal, body, preview_id=token)
    except HTTPException as exc:
        raise ApiError(exc.status_code, "invalid", str(exc.detail)) from exc

    local = next((item for item in plan["tournaments"] if item["slot_id"] == slot_id), None)
    if not local:
        raise ApiError(409, "preview_stale", "Tournament binding changed. Preview again.")
    if dry_run:
        # Other tournaments can pin revisions that were never bound here.
        track_id = local["track_id"]
        numbers = await db.run_sync(lambda s: revision_numbers(s, {track_id}))
        local = {**local, "revision_numbers": numbers.get(track_id, {})}
    else:
        def _sync(session):
            slot = session.get(ArenaTrackSlot, slot_id)
            t = h.tournament_or_404(session, slug, write=True)
            track = sync.slot_track(session, slot)
            preview = sync.preview_sync(session, t, slot, track)
            if preview["impact"] == "breaking" or preview["reference_required"] or (
                t.pin_sync_policy == "manual"
            ):
                return {**preview, "applied": False}
            return sync.apply_sync(session, t, slot, track, actor=principal.actor)

        local = await db.run_sync(_sync)
        await db.commit()
    return {**local, "dry_run": dry_run, "published": not dry_run, "hub": plan,
            "preview_id": plan["preview_id"]}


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
        t = h.tournament_or_404(session, slug)
        slot = _slot_or_404(session, t.id, track_slug)
        track = find_track(session, track_slug)
        if track is None:
            raise ApiError(404, "not_found", f"no Hub track {track_slug!r}")
        pin = h.run_placement(session, t, slot, track)
        nodes = grant_nodes(session, {**pin, "pool_id": pin.get("pool"),
                                      "node_ids": pin.get("nodes")})
        budget = h.effective_budget(t, slot)
        snapshot = slot.pinned_snapshot or {}
        images = snapshot.get("images", track.images) or []
        imgs = [str(i.get("image") or "") if isinstance(i, dict) else str(i) for i in images]
        return nodes, snapshot.get("model_path", track.model_path) or "", imgs, budget

    nodes, model_path, imgs, budget = await db.run_sync(_load)
    res = await anyio.to_thread.run_sync(
        lambda: preflight_pool(
            nodes,
            model_path=model_path,
            images=imgs,
            min_cards=budget["cards_per_node"],
            nodes_count=budget["nodes_count"],
            max_gpus=budget["max_gpus"],
            gang_name=budget["gang_name"],
        )
    )
    return {"tournament": slug, "track_slug": track_slug, **res}
