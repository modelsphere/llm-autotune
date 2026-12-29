"""What a model's tokens are worth, and what a day of them comes to.

Platform-level on purpose, not a Baseline Hub detail. Everything here answers
"this configuration sustains N tokens a minute — what is that worth", and that
question is asked in more than one place: a track's board and the revenue
board today, a tuning campaign comparing what its candidates would earn
tomorrow. The price list is one table (`model_prices`), so whoever asks gets
the same number.

Two things live here, both display-only:

  resolving  which row of `model_prices` a model is priced from. The price of
             a token belongs to the MODEL; the card type only decides how many
             tokens a machine makes per minute. A caller names a model several
             ways (a track: `model_name`, `served_model_name`, the weights
             path; a campaign: its baseline's served name and path), and none
             of them is guaranteed to be the vendor's spelling — so matching is
             loose (case, punctuation and the quantization suffix are ignored)
             and an admin can always pin the row by key.

  revenue    a day at list price on one 8-card machine, from a scenario's
             `input_tpm_card_norm` / `output_tpm_card_norm`. Any caller with
             those two numbers can price itself.

Nothing here ranks anything. `total_tpm_card_norm` is already normalized to 8
cards, which is what makes revenue comparable across a 2-card entry and an
8-card one — and, with one price list for the model, across cards and models
at the same time.
"""

from __future__ import annotations

import re
from typing import Any

from app.plugin_api import scenarios

MINUTES_PER_DAY = 1440
PER_MILLION = 1_000_000
CURRENCIES = ("usd", "cny")

# Quantization/format suffixes: a quantized copy of a model sells its tokens
# at the model's price, so `Qwen3.8-27B-FP8` must resolve to `qwen3.8-27b`.
_QUANT = (
    "fp8", "fp4", "bf16", "fp16", "int8", "int4", "awq", "gptq", "gguf",
    "mxfp4", "w4a16", "w8a8", "nvfp4", "quantized",
)


def normalize(name: str) -> str:
    """A model name reduced to what two spellings of it have in common:
    lowercase, no vendor prefix, no path, punctuation folded to `-`.

    `zai-org/GLM-4.6` and `/mnt/disk0/models/GLM_4.6` both become `glm-4.6`.
    """
    text = str(name or "").strip().lower()
    if not text:
        return ""
    # A weights path or an OpenRouter/HF id: the last segment is the model.
    text = text.rstrip("/").split("/")[-1]
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"[^a-z0-9.\-]+", "", text)
    return text.strip("-")


def _without_quant(key: str) -> str:
    """The same key with trailing quantization suffixes dropped."""
    parts = key.split("-")
    while len(parts) > 1 and parts[-1] in _QUANT:
        parts.pop()
    return "-".join(parts)


def spellings(*names: str) -> list[str]:
    """Every normalized form of these names worth matching on, in the order
    they were given — the caller's order is the priority order."""
    out: list[str] = []
    for name in names:
        key = normalize(name)
        for candidate in (key, _without_quant(key)):
            if candidate and candidate not in out:
                out.append(candidate)
    return out


def keys_of(price: Any) -> set[str]:
    """Every spelling one price row answers to."""
    names = [getattr(price, "model_key", "") or "", *(getattr(price, "aliases", None) or [])]
    return set(spellings(*names))


def resolve(prices: list[Any], *, key: str = "", names: list[str] | None = None) -> Any | None:
    """The price row for a model, or None.

    An explicit `key` wins and never falls back: an admin who pinned a row
    meant that row, and silently pricing from a name match instead would hide
    a typo behind a plausible number. Otherwise the names are tried in the
    order given, so a track's own `model_name` beats the path its weights sit
    at.
    """
    if key:
        wanted = normalize(key)
        return next((p for p in prices if normalize(p.model_key) == wanted), None)
    lookup: dict[str, Any] = {}
    for price in prices:
        for spelling in keys_of(price):
            lookup.setdefault(spelling, price)
    for candidate in spellings(*(names or [])):
        if candidate in lookup:
            return lookup[candidate]
    return None


def pricing_of(price: Any) -> dict[str, Any]:
    """A price row in the shape the board and the track page read prices in
    (the same shape a track's legacy `pricing` column holds)."""
    return {
        "usd": dict(price.usd) if price.usd else None,
        "cny": dict(price.cny) if price.cny else None,
        "cache_hit_percent": float(price.cache_hit_percent or 0),
        "display": price.display or "usd",
    }


def priced_in(pricing: dict[str, Any] | None) -> list[str]:
    """Which currencies this price list actually has numbers for."""
    return [c for c in CURRENCIES if (pricing or {}).get(c)]


def revenue_per_day(
    scenario: dict[str, Any] | None, pricing: dict[str, Any] | None, currency: str
) -> float | None:
    """24 h at this scenario's reported level, on one 8-card machine, at list
    price — or None when either side is missing.

    Input tokens are the scenario's `input_tpm_card_norm` (total minus output,
    which is tokens over wall clock); the cache-hit share splits those and
    nothing else. Deliberately flat: no utilization curve, no queueing, no
    demand. It is a price list, not a forecast.
    """
    prices = (pricing or {}).get(currency)
    if not prices or not scenario:
        return None
    input_tpm = scenarios.as_number(scenario.get("input_tpm_card_norm"))
    output_tpm = scenarios.as_number(scenario.get("output_tpm_card_norm"))
    if input_tpm is None or output_tpm is None:
        return None
    hit = scenarios.as_number((pricing or {}).get("cache_hit_percent")) or 0.0
    share = min(max(hit, 0.0), 100.0) / 100
    per_minute = (
        input_tpm * (1 - share) * (scenarios.as_number(prices.get("input")) or 0.0)
        + input_tpm * share * (scenarios.as_number(prices.get("cached_input")) or 0.0)
        + output_tpm * (scenarios.as_number(prices.get("output")) or 0.0)
    ) / PER_MILLION
    return per_minute * MINUTES_PER_DAY


def revenue_of(
    scenario: dict[str, Any] | None, pricing: dict[str, Any] | None
) -> dict[str, float | None]:
    """Every currency this price list carries, for one scenario."""
    return {c: revenue_per_day(scenario, pricing, c) for c in priced_in(pricing)}
