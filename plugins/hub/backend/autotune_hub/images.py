"""Matching a pasted image against a track's verified list.

Exact reference only. A mirror of the same tag on another registry is not
provably the same bytes (a site's own builds may be patched), so the most
the platform offers for a near miss is a suggestion the submitter confirms.
"""

from __future__ import annotations

from typing import Any


def _bare(reference: str) -> str:
    """`registry/org/name:tag` → `name:tag`."""
    return reference.strip().rsplit("/", 1)[-1]


def match_image(images: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    wanted = (wanted or "").strip()
    if not wanted:
        return None
    for entry in images or []:
        if str(entry.get("image", "")).strip() == wanted:
            return entry
    return None


def suggest_image(images: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    """The verified image with the same `name:tag` on a different registry, if
    there is exactly one — a hint, never an automatic substitution."""
    wanted = (wanted or "").strip()
    if not wanted:
        return None
    hits = [e for e in images or [] if _bare(str(e.get("image", ""))) == _bare(wanted)]
    return hits[0] if len(hits) == 1 else None
