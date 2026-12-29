"""The platform's price list, over the wire.

One row per model: what its tokens sell for per 1M, in whichever currencies
someone has typed. Display only — nothing on this platform ranks by money —
but shared, so a model priced once is priced for every track that serves it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from autotune_hub.public import TrackScenario
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CurrencyPrices(BaseModel):
    """List price per 1M tokens in one currency."""

    input: float = Field(default=0, ge=0)
    cached_input: float = Field(default=0, ge=0)
    output: float = Field(default=0, ge=0)


class TrackPricing(BaseModel):
    """What a track's throughput would be worth, per 1M tokens.

    Display only: no ranking, no gate, nothing stored on a measurement. Both
    currencies are entered by hand rather than converted — a CNY list price is
    its own number, not an exchange rate away from the USD one.
    """

    usd: CurrencyPrices | None = None
    cny: CurrencyPrices | None = None
    # Percent of input tokens billed at the cached rate. Zero by default,
    # which is what the sweep actually runs: its prompts are unique, so none
    # of them hits a prefix cache. Set it to model traffic that does — the
    # split is taken literally (x% of input at the cached price), never as a
    # claim about how much faster a cache hit would be.
    cache_hit_percent: float = Field(default=0, ge=0, le=100)
    display: Literal["usd", "cny", "both"] = "usd"

    @model_validator(mode="after")
    def _display_something_priced(self) -> TrackPricing:
        have = [name for name in ("usd", "cny") if getattr(self, name) is not None]
        if not have:
            return self
        if self.display == "both" and len(have) == 2:
            return self
        if self.display not in have:
            self.display = have[0] if len(have) == 1 else "both"
        return self


class TrackPricingSource(BaseModel):
    """Where a track's prices came from.

        model    the platform's price list, resolved from the track's model
                 (`pinned` when an admin chose the row rather than the name
                 matching it)
        track    the track's own legacy price list, from before prices were
                 shared — still shown, never edited here again
        missing  pinned to a key the price list no longer holds: no revenue,
                 and the pin is the thing to fix
        none     nobody has priced this model
    """

    kind: Literal["model", "track", "missing", "none"] = "none"
    model_key: str = ""
    display_name: str = ""
    provider: str = ""
    pinned: bool = False


class ModelPriceIn(BaseModel):
    """A new price row, or a full replacement of one."""

    model_config = ConfigDict(populate_by_name=True)

    model_key: str = Field(min_length=1, max_length=128)
    display_name: str = Field(default="", max_length=128)
    provider: str = Field(default="", max_length=64)
    # Other spellings that resolve here — an OpenRouter id, a HuggingFace
    # repo, the served name a track uses. Matched loosely, so a quantized
    # copy (`GLM-4.6-FP8`) needs no alias of its own.
    aliases: list[str] = Field(default_factory=list, max_length=40)
    usd: CurrencyPrices | None = None
    cny: CurrencyPrices | None = None
    cache_hit_percent: float = Field(default=0, ge=0, le=100)
    display: Literal["usd", "cny", "both"] = "usd"
    source: str = Field(default="", max_length=512)
    notes: str = ""

    @field_validator("model_key")
    @classmethod
    def _canonical(cls, v: str) -> str:
        key = v.strip().lower()
        if not key:
            raise ValueError("a price row needs a model key")
        return key

    @field_validator("aliases")
    @classmethod
    def _clean_aliases(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for alias in v:
            text = str(alias).strip()
            if text and text not in out:
                out.append(text)
        return out

    @model_validator(mode="after")
    def _display_something_priced(self) -> ModelPriceIn:
        have = [name for name in ("usd", "cny") if getattr(self, name) is not None]
        if not have:
            return self
        if self.display == "both" and len(have) == 2:
            return self
        if self.display not in have:
            self.display = have[0] if len(have) == 1 else "both"
        return self


class ModelPriceUpdate(ModelPriceIn):
    """Same shape, but the key may be left alone."""

    model_key: str | None = Field(default=None, max_length=128)

    @field_validator("model_key")
    @classmethod
    def _canonical(cls, v: str | None) -> str | None:
        if v is None:
            return None
        key = v.strip().lower()
        if not key:
            raise ValueError("a price row needs a model key")
        return key


class ModelPriceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    model_key: str
    display_name: str
    provider: str
    aliases: list[str] = Field(default_factory=list)
    usd: CurrencyPrices | None = None
    cny: CurrencyPrices | None = None
    cache_hit_percent: float = 0
    display: str = "usd"
    source: str = ""
    notes: str = ""
    # True while the row is exactly as the platform seeded it — nobody has
    # checked this number against the vendor since.
    seeded: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # Filled by the router: which tracks are priced from this row, by slug.
    # A price nobody reads and a price on every board are different things to
    # edit, and the difference belongs where the editing happens.
    used_by: list[str] = Field(default_factory=list)


class RevenueScenario(TrackScenario):
    """A scenario with what its tokens are worth: a day at list price on one
    8-card machine, per currency it is priced in."""

    revenue: dict[str, float | None] = Field(default_factory=dict)


class TrackRevenueRow(BaseModel):
    """One track's winner, priced.

    Deliberately one row per track and not per entry: a revenue board compares
    what the best known way to serve a model on a card is worth, and the
    runners-up are the track's own business. The card count is the winner's,
    but the throughput behind the money is normalized to 8 cards — that is
    what lets a 2-card entry and an 8-card entry appear on the same board.
    """

    track_id: int
    track_slug: str
    track_name: str
    track_status: str
    model_name: str
    served_model_name: str
    precision: str = ""
    gpu_type: str
    gpu_count: int
    # The winner itself.
    measurement_id: int
    submission_id: int
    name: str
    version: int = 1
    engine: str = ""
    engine_version: str = ""
    submitted_by: str = ""
    value: float | None = None
    ranking_metric: str = ""
    measured_at: datetime | None = None
    # The money, and where the prices came from.
    pricing: TrackPricing = Field(default_factory=TrackPricing)
    pricing_source: TrackPricingSource = Field(default_factory=TrackPricingSource)
    scenarios: list[RevenueScenario] = Field(default_factory=list)
    # The scenario the board ranks by — the benchmark's first, which is the
    # one the track's own ranking metric is read from.
    primary_key: str = ""
    revenue: dict[str, float | None] = Field(default_factory=dict)


class TrackRevenueSkipped(BaseModel):
    """A track with no priced winner, and which half is missing — the board
    is only honest if it says what it left out."""

    track_slug: str
    track_name: str
    model_name: str
    gpu_type: str
    reason: Literal["no_winner", "no_prices"]


class TrackRevenueBoard(BaseModel):
    """Every track's winner in one table, ranked by what a day of it is worth.

    Comparing across models and cards is the whole point, so nothing here is
    per-track: one price list, one normalization (8 cards), one scenario shape
    named on every row. Rows whose scenario shapes differ are still not the
    same measurement — the label rides along so a reader can see it.
    """

    rows: list[TrackRevenueRow] = Field(default_factory=list)
    skipped: list[TrackRevenueSkipped] = Field(default_factory=list)
    # Distinct values across the rows, for the filters, in the order shown.
    models: list[str] = Field(default_factory=list)
    gpu_types: list[str] = Field(default_factory=list)
    scenario_labels: list[str] = Field(default_factory=list)
    currencies: list[str] = Field(default_factory=list)


class TrackPricingOut(BaseModel):
    """What one track's tokens are worth, and where that number came from."""

    track_slug: str
    pricing: TrackPricing = Field(default_factory=TrackPricing)
    pricing_source: TrackPricingSource = Field(default_factory=TrackPricingSource)
    # The row of the price list this track is pinned to; "" = resolved by name.
    price_model_key: str = ""


class TrackPricingSet(BaseModel):
    """Pin a track to a row of the price list ("" resolves it by name again),
    or correct a track's legacy price list in place."""

    price_model_key: str | None = Field(default=None, max_length=128)
    pricing: TrackPricing | None = None
