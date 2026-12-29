"""Where an entry came from, and what a reader of the board should know.

Every entry TuningAgent sends carries a mark (`source.kind == "tuning_agent"`),
and next to it the warnings that apply:

- it was tuned under another version of the track's benchmark than the one it
  was measured under (the benchmark changed after the workspace was bound). A
  result is always measured anyway: an expensive run deserves a measurement.
- its image or its files are not the track reference's. Those are not engine
  config, so a config that wins with them won with something else too.

Typed-in entries and runs entered by hand carry no warnings: a person chose
what they entered.
"""

from __future__ import annotations

from typing import Any

from app.plugin_api import file_digests

TUNING_AGENT = "tuning_agent"


def is_tuning_agent(entry: Any) -> bool:
    return (getattr(entry, "source", None) or {}).get("kind") == TUNING_AGENT


def warnings_for(entry: Any, *, benchmark_hash: str, reference: Any | None) -> list[str]:
    """The warnings shown next to a TuningAgent entry's mark.

    `benchmark_hash` is the hash it is judged against: the one its measurement
    ran under, or for an entry not measured yet, the track's current one.
    `reference` is the track's reference measurement, if it has one."""
    if not is_tuning_agent(entry):
        return []
    out = []
    tuned = str((entry.source or {}).get("benchmark_hash") or "")
    if tuned and benchmark_hash and tuned != benchmark_hash:
        out.append(
            f"tuned under benchmark {tuned}, measured under {benchmark_hash}: the track's "
            "benchmark changed after the workspace was bound"
        )
    if reference is not None:
        if (entry.image or "") != (reference.image or ""):
            out.append(f"another image than the reference's: {entry.image} (reference: "
                       f"{reference.image})")
        mine, theirs = file_digests(entry.files or {}), file_digests(reference.files or {})
        if mine != theirs:
            changed = sorted(set(mine) ^ set(theirs)
                             | {p for p in set(mine) & set(theirs) if mine[p] != theirs[p]})
            out.append("other files than the reference's: " + ", ".join(changed))
    return out
