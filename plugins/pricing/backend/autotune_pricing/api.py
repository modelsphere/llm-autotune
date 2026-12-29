"""The platform's one price list.

Not a Baseline Hub table: a token's price belongs to the model, and anything
that knows how many tokens a minute a configuration sustains — a track's
board, the revenue board, a tuning campaign weighing its candidates — asks
this list what they are worth. Typed once, rather than once per (model, card)
or once per feature.

Anyone may read it, because a price is what makes a revenue column mean
anything, and only an admin may change it, because one row moves every
consumer at once.

Deleting a row is allowed even when tracks read it: they fall back to whatever
they were priced with before (a legacy per-track list, or nothing), and the
answer says which were affected rather than refusing. A price list nobody may
prune becomes a list nobody trusts.
"""

from __future__ import annotations

from app.plugin_api import (
    Principal,
    get_async_session,
    get_principal,
    require_admin_principal,
)
from autotune_hub.public import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineTrack,
    rank,
    rank_rules,
)
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_pricing import prices as pricing
from autotune_pricing.models import ModelPrice, TrackPrice
from autotune_pricing.schemas import (
    ModelPriceIn,
    ModelPriceOut,
    ModelPriceUpdate,
    RevenueScenario,
    TrackPricing,
    TrackPricingOut,
    TrackPricingSet,
    TrackPricingSource,
    TrackRevenueBoard,
    TrackRevenueRow,
    TrackRevenueSkipped,
)

router = APIRouter(prefix="/model-prices", tags=["model prices"])
# What a Hub track's tokens are worth: its price, and the revenue board.
tracks_router = APIRouter(prefix="/pricing", tags=["model prices"])


async def _rows(session: AsyncSession) -> list[ModelPrice]:
    return list(
        (await session.execute(select(ModelPrice).order_by(ModelPrice.model_key))).scalars().all()
    )


async def _readers(session: AsyncSession, prices: list[ModelPrice]) -> dict[int, list[str]]:
    """Which tracks each price row prices, resolved the same way the board
    resolves it — an explicit key, else the track's own names."""
    tracks = (await session.execute(select(BaselineTrack))).scalars().all()
    pins = await _pins(session)
    out: dict[int, list[str]] = {p.id: [] for p in prices}
    for track in tracks:
        row = pricing.resolve(
            prices,
            key=pins.get(track.id, _NO_PIN).model_key,
            names=[track.model_name, track.served_model_name, track.model_path],
        )
        if row is not None:
            out[row.id].append(track.slug)
    return out


def _out(price: ModelPrice, used_by: list[str] | None = None) -> ModelPriceOut:
    return ModelPriceOut.model_validate(price).model_copy(
        update={"used_by": sorted(used_by or [])}
    )


@router.get("", response_model=list[ModelPriceOut])
async def list_prices(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    prices = await _rows(session)
    used = await _readers(session, prices)
    return [_out(p, used.get(p.id)) for p in prices]


@router.post("", response_model=ModelPriceOut, status_code=status.HTTP_201_CREATED)
async def create_price(
    body: ModelPriceIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    taken = (
        await session.execute(select(ModelPrice.id).where(ModelPrice.model_key == body.model_key))
    ).scalar_one_or_none()
    if taken is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"model {body.model_key!r} is already priced"
        )
    price = ModelPrice(
        model_key=body.model_key,
        display_name=body.display_name or body.model_key,
        provider=body.provider,
        aliases=body.aliases,
        usd=body.usd.model_dump() if body.usd else None,
        cny=body.cny.model_dump() if body.cny else None,
        cache_hit_percent=body.cache_hit_percent,
        display=body.display,
        source=body.source,
        notes=body.notes,
        # Typed by a person, so never "as the platform seeded it".
        seeded=False,
        created_by=principal.user.id,
    )
    session.add(price)
    await session.commit()
    await session.refresh(price)
    used = await _readers(session, [price])
    return _out(price, used.get(price.id))


@router.patch("/{price_id}", response_model=ModelPriceOut)
async def update_price(
    price_id: int,
    body: ModelPriceUpdate,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    price = await session.get(ModelPrice, price_id)
    if price is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no price row {price_id}")
    fields = body.model_dump(exclude_unset=True)
    if "model_key" in fields and fields["model_key"] and fields["model_key"] != price.model_key:
        taken = (
            await session.execute(
                select(ModelPrice.id).where(ModelPrice.model_key == fields["model_key"])
            )
        ).scalar_one_or_none()
        if taken is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"model {fields['model_key']!r} is already priced"
            )
        # Tracks pinned to the old key would silently fall back to a name
        # match, so they are re-pinned to the key they are already reading.
        await _repin(session, price.model_key, fields["model_key"])
        price.model_key = fields["model_key"]
    for name in ("display_name", "provider", "aliases", "cache_hit_percent",
                 "display", "source", "notes"):
        if name in fields:
            setattr(price, name, fields[name])
    for currency in ("usd", "cny"):
        if currency in fields:
            value = getattr(body, currency)
            setattr(price, currency, value.model_dump() if value else None)
    # A price a person has looked at is no longer the shipped guess, whatever
    # they changed — the flag says "unchecked", not "untouched".
    price.seeded = False
    await session.commit()
    await session.refresh(price)
    used = await _readers(session, [price])
    return _out(price, used.get(price.id))


async def _repin(session: AsyncSession, old_key: str, new_key: str) -> None:
    rows = (
        await session.execute(select(TrackPrice).where(TrackPrice.model_key == old_key))
    ).scalars().all()
    for row in rows:
        row.model_key = new_key


@router.delete("/{price_id}")
async def delete_price(
    price_id: int,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    price = await session.get(ModelPrice, price_id)
    if price is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no price row {price_id}")
    used = (await _readers(session, [price])).get(price.id, [])
    # An explicit pin to a row that no longer exists would price nothing and
    # explain nothing; clearing it lets the track resolve by name again.
    for row in (
        await session.execute(select(TrackPrice).where(TrackPrice.model_key == price.model_key))
    ).scalars().all():
        row.model_key = ""
    await session.delete(price)
    await session.commit()
    return {"deleted": price_id, "model_key": price.model_key, "was_pricing": sorted(used)}


# -- what a Hub track's tokens are worth -------------------------------------

# A track with no row of its own: resolved by its names, no legacy list.
_NO_PIN = TrackPrice(model_key="", legacy={})


async def _pins(session: AsyncSession) -> dict[int, TrackPrice]:
    return {
        row.track_id: row
        for row in (await session.execute(select(TrackPrice))).scalars().all()
    }


async def _price_list(session: AsyncSession) -> list[ModelPrice]:
    return list((await session.execute(select(ModelPrice))).scalars().all())


def _priced(
    track: BaselineTrack, pin: TrackPrice, prices: list[ModelPrice]
) -> tuple[dict, TrackPricingSource]:
    """What this track's tokens are worth, and where that number came from.

    The platform's price list first — a token's price belongs to the model,
    so one row prices every track serving it. A track priced before that list
    existed keeps reading its own legacy list, which is why nothing loses
    its revenue column on the day of the deploy; the source says which of the
    two a reader is looking at.
    """
    row = pricing.resolve(
        prices,
        key=pin.model_key or "",
        names=[track.model_name, track.served_model_name, track.model_path],
    )
    if row is not None:
        return pricing.pricing_of(row), TrackPricingSource(
            kind="model",
            model_key=row.model_key,
            display_name=row.display_name or row.model_key,
            provider=row.provider,
            pinned=bool(pin.model_key),
        )
    legacy = dict(pin.legacy or {})
    if pricing.priced_in(legacy):
        return legacy, TrackPricingSource(kind="track")
    # A pin that resolves to nothing is worth saying out loud: the track shows
    # no revenue, and "no prices set" would send an admin to fix the wrong end.
    if pin.model_key:
        return {}, TrackPricingSource(kind="missing", model_key=pin.model_key, pinned=True)
    return {}, TrackPricingSource(kind="none")


async def _track_or_404(session: AsyncSession, slug: str) -> BaselineTrack:
    track = (
        await session.execute(select(BaselineTrack).where(BaselineTrack.slug == slug))
    ).scalar_one_or_none()
    if track is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no track {slug!r}")
    return track


async def _track_pricing(session: AsyncSession, track: BaselineTrack) -> TrackPricingOut:
    pin = await session.get(TrackPrice, track.id) or _NO_PIN
    priced, source = _priced(track, pin, await _price_list(session))
    return TrackPricingOut(
        track_slug=track.slug,
        # Validated, not handed over as a dict, so a shape that slipped
        # through fails here rather than as a wrong number on the page.
        pricing=TrackPricing.model_validate(priced),
        pricing_source=source,
        price_model_key=pin.model_key,
    )


@tracks_router.get("/tracks", response_model=list[TrackPricingOut])
async def tracks_pricing(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Every track's prices, for a list of tracks."""
    tracks = (await session.execute(select(BaselineTrack))).scalars().all()
    prices = await _price_list(session)
    pins = await _pins(session)
    out = []
    for track in tracks:
        pin = pins.get(track.id, _NO_PIN)
        priced, source = _priced(track, pin, prices)
        out.append(TrackPricingOut(
            track_slug=track.slug, pricing=TrackPricing.model_validate(priced),
            pricing_source=source, price_model_key=pin.model_key,
        ))
    return out


@tracks_router.get("/tracks/{slug}", response_model=TrackPricingOut)
async def track_pricing(
    slug: str,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await _track_pricing(session, await _track_or_404(session, slug))


@tracks_router.put("/tracks/{slug}", response_model=TrackPricingOut)
async def set_track_pricing(
    slug: str,
    body: TrackPricingSet,
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Pin a track to a row of the price list, or correct its legacy list."""
    track = await _track_or_404(session, slug)
    pin = await session.get(TrackPrice, track.id)
    if pin is None:
        pin = TrackPrice(track_id=track.id, model_key="", legacy={})
        session.add(pin)
    if body.price_model_key is not None:
        # Pinned by key, not by id: the price list is edited by people, and a
        # row re-keyed on purpose carries its readers with it (_repin) while
        # a row deleted on purpose releases them.
        key = body.price_model_key.strip().lower()
        if key:
            known = (
                await session.execute(select(ModelPrice.id).where(ModelPrice.model_key == key))
            ).scalar_one_or_none()
            if known is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, f"no price row for {key!r}")
        pin.model_key = key
    if body.pricing is not None:
        pin.legacy = body.pricing.model_dump()
    await session.commit()
    return await _track_pricing(session, track)


@tracks_router.get("/revenue-board", response_model=TrackRevenueBoard)
async def revenue_board(
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """Every track's winner in one table, ranked by what a day of it is worth.

    One row per track, because a track's answer is its winner: the best known
    way to serve that model on that card. The comparison this board exists for
    is ACROSS tracks — model against model, card against card — which only
    holds because two things are shared. Throughput is normalized to 8 cards
    (the measurement already is), and the price comes from the platform's
    model price list, so GLM-4.6 on H100 and GLM-4.6 on A100 are billed at the
    same rate and the difference in revenue is the hardware, not the pricing
    an admin happened to type on one of the two tracks.

    Rows without a winner, or whose model nobody has priced, are not silently
    dropped — they come back in `skipped` with which half is missing.
    """
    tracks = (await session.execute(select(BaselineTrack))).scalars().all()
    prices = await _price_list(session)
    pins = await _pins(session)
    measurements = (
        await session.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.track_id.is_not(None))
        )
    ).scalars().all()
    by_track: dict[int, list[BaselineMeasurement]] = {}
    for m in measurements:
        by_track.setdefault(m.track_id, []).append(m)
    # Two columns, and only entries that belong to a track: the board shows
    # who submitted the winner, not the free-form half of the hub.
    submitters = dict(
        (
            await session.execute(
                select(BaselineSubmission.id, BaselineSubmission.created_by_name)
                .where(BaselineSubmission.track_id.is_not(None))
            )
        ).all()
    )

    rows: list[TrackRevenueRow] = []
    skipped: list[TrackRevenueSkipped] = []
    for track in sorted(tracks, key=lambda t: t.name.lower()):
        # Ranked here rather than through `_stats`: the winner's SCENARIOS are
        # what the money is computed from, and _stats keeps only the summary.
        # The rules are the track's own, so this row is the same row its board
        # puts first.
        ranked = rank(by_track.get(track.id, []), **rank_rules(track))
        winner = next((r for r in ranked if r["rank"] == 1), None)
        priced, source = _priced(track, pins.get(track.id, _NO_PIN), prices)
        if winner is None:
            skipped.append(TrackRevenueSkipped(
                track_slug=track.slug, track_name=track.name, model_name=track.model_name,
                gpu_type=track.gpu_type, reason="no_winner",
            ))
            continue
        if not pricing.priced_in(priced):
            skipped.append(TrackRevenueSkipped(
                track_slug=track.slug, track_name=track.name, model_name=track.model_name,
                gpu_type=track.gpu_type, reason="no_prices",
            ))
            continue
        scenarios = [
            RevenueScenario(**s, revenue=pricing.revenue_of(s, priced))
            for s in winner["scenarios"]
        ]
        primary = scenarios[0] if scenarios else None
        rows.append(TrackRevenueRow(
            track_id=track.id, track_slug=track.slug, track_name=track.name,
            track_status=track.status, model_name=track.model_name,
            served_model_name=track.served_model_name, precision=track.precision,
            gpu_type=track.gpu_type, gpu_count=winner["gpu_count"],
            measurement_id=winner["measurement_id"], submission_id=winner["submission_id"],
            name=winner["name"], version=winner["version"], engine=winner["engine"],
            engine_version=winner["engine_version"],
            submitted_by=submitters.get(winner["submission_id"], ""),
            value=winner["value"], ranking_metric=track.ranking_metric,
            measured_at=winner["measured_at"], pricing=priced, pricing_source=source,
            scenarios=scenarios,
            primary_key=primary.key if primary else "",
            revenue=primary.revenue if primary else {},
        ))

    def _worth(row: TrackRevenueRow) -> float:
        """Rank by the primary scenario in whichever currency the row has —
        USD first so a mixed board still orders, since a row priced only in
        CNY cannot be compared against a USD one by its number alone."""
        for currency in pricing.CURRENCIES:
            value = row.revenue.get(currency)
            if value is not None:
                return value
        return float("-inf")

    rows.sort(key=_worth, reverse=True)
    labels: list[str] = []
    for row in rows:
        for scenario in row.scenarios:
            if scenario.label not in labels:
                labels.append(scenario.label)
    return TrackRevenueBoard(
        rows=rows,
        skipped=skipped,
        models=sorted({r.model_name for r in rows}),
        gpu_types=sorted({r.gpu_type for r in rows}),
        scenario_labels=labels,
        currencies=[c for c in pricing.CURRENCIES if any(c in r.revenue for r in rows)],
    )
