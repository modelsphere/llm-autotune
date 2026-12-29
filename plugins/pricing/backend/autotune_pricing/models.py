"""Model prices, and which price each Hub track reads.

On the pricing plugin's own metadata (`PricingBase`, `alembic_version_pricing`).
`track_prices` points at the Hub's tracks, the plugin this one requires.
"""

from datetime import datetime

from app.plugin_api import JsonType as JsonCol
from autotune_hub.public import BaselineTrack
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class PricingBase(DeclarativeBase):
    pass


class ModelPrice(PricingBase):
    """What one model's tokens sell for, once, for the whole platform.

    A track fixes a model AND a card type, so per-track prices meant the same
    model was priced again for every card it ran on — and the copies drifted.
    A token's price is a property of the model: the card only decides how many
    tokens a machine produces per minute. So the list price lives here, keyed
    by the model, and tracks reference it.

    `model_key` is the canonical name (lowercase, as the vendor writes it:
    `glm-4.6`, `kimi-k3`, `qwen3.8-27b`). `aliases` are the other spellings
    that resolve to this row — an OpenRouter id, a HuggingFace repo, the
    served name a track uses — matched loosely (case, punctuation and the
    quantization suffix are ignored), so `zai-org/GLM-4.6-FP8` finds `glm-4.6`
    without anyone typing an alias for every quantization.

    Prices are per 1M tokens, entered by hand per currency rather than
    converted: a CNY list price is its own number, not an exchange rate away
    from the USD one. Display only — nothing on this platform ranks by money,
    and no measurement carries a price.
    """

    __tablename__ = "model_prices"

    id: Mapped[int] = mapped_column(primary_key=True)
    model_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    # Whose list price this is (`z.ai`, `moonshotai`, `alibaba`) — the first
    # party wherever one sells the model, so the number is a list price rather
    # than a reseller's discount. Kept as text, not an enum: new vendors are
    # not a schema change.
    provider: Mapped[str] = mapped_column(String(64), default="")
    aliases: Mapped[list] = mapped_column(JsonCol, default=list)

    # -- the prices, per 1M tokens --------------------------------------------
    # {input, cached_input, output} or None when this currency has no price.
    usd: Mapped[dict | None] = mapped_column(JsonCol, nullable=True)
    cny: Mapped[dict | None] = mapped_column(JsonCol, nullable=True)
    # Percent of input tokens billed at the cached rate. 0 is what the sweep
    # actually runs — its prompts are unique, so none of them hits a prefix
    # cache. Raise it to model traffic that does; it splits the input tokens
    # and never claims a cache hit would be faster.
    cache_hit_percent: Mapped[float] = mapped_column(Float, default=0.0)
    display: Mapped[str] = mapped_column(String(8), default="usd")

    # -- provenance -----------------------------------------------------------
    # Where the number came from, so a stale price can be re-checked rather
    # than argued about.
    source: Mapped[str] = mapped_column(String(512), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # True while the row is exactly as the platform seeded it. The seeder only
    # ever inserts rows that are missing, so an edited row keeps its edit; this
    # flag is what tells a reader "nobody has checked this against the vendor".
    seeded: Mapped[bool] = mapped_column(Boolean, default=False)

    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TrackPrice(PricingBase):
    """How one Hub track is priced, when it is not simply by its model's name.

    No row: the track resolves its model's price by name (model_name, served
    name, weights path), which is right whenever the names agree.
    """

    __tablename__ = "track_prices"

    track_id: Mapped[int] = mapped_column(
        ForeignKey(BaselineTrack.id, ondelete="CASCADE"), primary_key=True
    )
    # Which row of `model_prices` the track is priced from, by `model_key`, for
    # a track whose names do not resolve on their own.
    model_key: Mapped[str] = mapped_column(String(128), default="")
    # LEGACY per-track price list: {usd|cny: {input, cached_input, output} per
    # 1M tokens, cache_hit_percent, display}, from before prices lived once per
    # model. Read only when the track resolves no model price.
    legacy: Mapped[dict] = mapped_column(JsonCol, default=dict)
