"""Creating and holding the LLMBench benchmark behind a track.

One rule: the platform mutates only benchmarks it created. Creation goes
through LLMBench's own YAML import; the description carries a marker naming
the track, and before anything is locked or adopted the benchmark's creator
is checked against the account the platform is signed in as. Binding an
existing benchmark (a hand-made one such as `sweep-test`) is a read — it is
never locked, edited or deleted from here, and the track records that it does
not manage it.

Why the guard even though creation is "safe": a slug clash is answered by
adopting the benchmark, and adopting somebody else's would quietly make their
leaderboard ours and then lock it. The marker plus the creator id make
adoption exact: only the benchmark this platform made for this very track.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx
from app.plugin_api import (
    LLMBenchClient,
)

from autotune_hub import board
from autotune_hub.templates import (
    Gate,
    apply_floors,
    apply_gate,
    apply_params,
    modules_by_key,
)


def _module_update(mod: dict[str, Any]) -> dict[str, Any]:
    """One exported module as LLMBench's update endpoint wants it. The export
    calls the params `params`; the update schema calls them `params_json`."""
    return {
        "module_name": mod["module_name"],
        "params_json": mod.get("params") or {},
        "metric_configs": mod.get("metric_configs") or [],
        "weight": float(mod.get("weight") or 0),
        "order_index": int(mod.get("order_index") or 0),
        "skip_if_prev_failed": bool(mod.get("skip_if_prev_failed", False)),
    }

logger = logging.getLogger(__name__)

MARKER_PREFIX = "autotune-baseline-hub track:"
ADMIN_BENCHMARKS = "/benchmarks/admin/benchmarks"


class BindingError(RuntimeError):
    """The track is left without a benchmark; the message is for the admin."""


class BindingRefused(BindingError):
    """The slug belongs to a benchmark this platform did not create."""


@dataclass
class Binding:
    benchmark_id: int
    slug: str
    config_hash: str
    locked: bool
    status: str
    # True when the platform created it (and may therefore lock/adopt it);
    # False for an existing benchmark bound read-only.
    managed: bool
    adopted: bool = False
    notes: list[str] = field(default_factory=list)
    document: dict = field(default_factory=dict)


def marker_for(track_id: int) -> str:
    return f"{MARKER_PREFIX}{track_id}"


def description_for(track_id: int, track_name: str, gate_text: str) -> str:
    return (
        f"Created by the autotune platform for Baseline Hub track #{track_id} "
        f"({track_name}). Gate: {gate_text}. Managed by the platform, locked on "
        f"creation — do not edit by hand. [{marker_for(track_id)}]"
    )


class BenchmarkBinder:
    def __init__(self, client: LLMBenchClient | None = None):
        self.client = client or LLMBenchClient()
        self._me: dict[str, Any] | None = None

    # -- reads ----------------------------------------------------------------

    def whoami(self) -> dict[str, Any]:
        """The LLMBench account the platform acts as. Cached per binder; the
        creator check below compares against its id, never a configured one."""
        if self._me is None:
            response = self._call("GET", "/auth/me")
            if response.status_code != 200:
                raise BindingError(
                    f"LLMBench would not say who we are ({response.status_code}); "
                    "the platform's LLMBench credentials may be wrong"
                )
            self._me = response.json()
        return self._me

    def get(self, slug: str) -> dict[str, Any] | None:
        response = self._call("GET", f"/benchmarks/{slug}")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise BindingError(
                f"LLMBench could not read benchmark {slug!r} ({response.status_code}): "
                f"{response.text[:200]}"
            )
        return response.json()

    def live(self, slug: str) -> dict[str, Any] | None:
        """The benchmark as LLMBench holds it right now — config hash, lock,
        status — or None when it cannot be asked. A fact about the platform,
        never a verdict on the track."""
        try:
            bench = self.get(slug)
        except (BindingError, httpx.HTTPError):
            return None
        if bench is None:
            return None
        return {
            "id": bench.get("id"),
            "config_hash": bench.get("config_hash") or "",
            "is_locked": bool(bench.get("is_locked")),
            "status": bench.get("status") or "",
        }

    def verified_export(self, slug: str, benchmark_id: int, config_hash: str) -> dict:
        """Read the exact bound document. Never substitute a newer template."""
        def matches():
            live = self.live(slug) or {}
            return (config_hash and live.get("config_hash") == config_hash
                    and live.get("id") == benchmark_id)

        if not matches():
            return {}
        doc = self.export(benchmark_id)
        if not doc or doc.get("slug") != slug or not matches():
            return {}
        return doc

    def export(self, benchmark_id: int) -> dict[str, Any] | None:
        """The benchmark as its own YAML — the only view that carries module
        params. The read endpoint omits them, so "which module is a 50k
        throughput sweep and which is a quality suite" can only be answered
        from here."""
        import yaml

        try:
            response = self._call("GET", f"{ADMIN_BENCHMARKS}/{benchmark_id}/export")
        except (BindingError, httpx.HTTPError):
            return None
        if response.status_code != 200:
            return None
        try:
            doc = yaml.safe_load(response.text)
        except yaml.YAMLError:
            return None
        return doc if isinstance(doc, dict) else None

    def modules(self, slug: str) -> list[dict[str, Any]]:
        """The benchmark's module runs and the metrics each declares — what a
        board column can be chosen from.

        Keyed exactly as the metrics dict keys them (`instance_keys`), because
        a column is addressed by `<instance>.<metric>` and a benchmark may run
        one module twice.
        """
        from app.plugin_api import instance_keys

        try:
            bench = self.get(slug)
        except (BindingError, httpx.HTTPError):
            return []
        if bench is None:
            return []
        mods = sorted(
            bench.get("modules") or [],
            key=lambda m: (m.get("order_index") if m.get("order_index") is not None else 0),
        )
        doc = self.export(int(bench["id"])) if bench.get("id") is not None else None
        exported = sorted(
            (doc or {}).get("modules") or [],
            key=lambda m: (m.get("order_index") if m.get("order_index") is not None else 0),
        )
        keys = instance_keys(str(m.get("module_name") or "module") for m in mods)
        out = []
        for index, (key, mod) in enumerate(zip(keys, mods, strict=True)):
            params = mod.get("params") or {}
            if not params and index < len(exported):
                params = exported[index].get("params") or {}
            report = {"module_name": mod.get("module_name"), "params": params}
            out.append({
                "input_tokens": params.get("input_tokens"),
                "output_tokens": params.get("output_tokens"),
                "key": key,
                "module_name": str(mod.get("module_name") or ""),
                "order_index": int(mod.get("order_index") or 0),
                "weight": float(mod.get("weight") or 0),
                "is_scenario": board.is_scenario(report),
                "label": board.scenario_label(report),
                "metrics": [
                    {
                        "key": str(entry.get("key") or ""),
                        "role": str(entry.get("role") or ""),
                        "min_val": entry.get("min_val"),
                        "max_val": entry.get("max_val"),
                    }
                    for entry in (mod.get("metric_configs") or [])
                    if isinstance(entry, dict) and entry.get("key")
                ],
            })
        return out

    # -- binding --------------------------------------------------------------

    def bind_existing(self, slug: str, *, track_id: int | None = None) -> Binding:
        """Point a track at a benchmark that already exists. Read-only: the
        platform never locks or edits a benchmark it does not manage.

        Except when the benchmark turns out to be one the platform made for
        THIS track — re-binding a track to its own benchmark (after a retire
        and reopen, say) used to mark it unmanaged, and the track then lost the
        right to re-gate or contest-bind the benchmark it owns. The creator and
        the track marker settle it, exactly as they do for adoption.
        """
        bench = self.get(slug)
        if bench is None:
            raise BindingError(f"no benchmark {slug!r} on LLMBench")
        ours = track_id is not None and self._ours(bench, self.whoami(), track_id)
        return Binding(
            benchmark_id=int(bench["id"]),
            slug=slug,
            config_hash=bench.get("config_hash") or "",
            locked=bool(bench.get("is_locked")),
            status=bench.get("status") or "",
            managed=ours,
            notes=(
                ["re-bound to the benchmark this platform made for this track"]
                if ours
                else ["bound to an existing benchmark; not managed by the platform"]
            ),
        )

    def create(self, *, slug: str, yaml_text: str, track_id: int) -> Binding:
        """Create the benchmark from the filled template and lock it.

        A slug clash is adopted only when the existing benchmark was created
        by this very account for this very track (a retry after a failure
        between create and lock); anything else is refused, never touched.
        """
        me = self.whoami()
        response = self._call(
            "POST",
            f"{ADMIN_BENCHMARKS}/import",
            files={"file": (f"{slug}.yaml", yaml_text.encode("utf-8"), "application/x-yaml")},
        )
        adopted = False
        if response.status_code == 201:
            bench = response.json()
        elif response.status_code == 409:
            bench = self.get(slug)
            if bench is None:
                raise BindingError(
                    f"LLMBench reported that {slug!r} exists but would not show it"
                )
            if not self._ours(bench, me, track_id):
                raise BindingRefused(
                    f"benchmark {slug!r} already exists on LLMBench and was not created "
                    "by this platform for this track; choose another track slug rather "
                    "than touching it"
                )
            adopted = True
        else:
            raise BindingError(
                f"LLMBench refused the benchmark ({response.status_code}): "
                f"{response.text[:300]}"
            )
        locked = self._ensure_locked(bench, me, track_id)
        notes = ["adopted the benchmark created earlier for this track"] if adopted else []
        return Binding(
            benchmark_id=int(bench["id"]),
            slug=str(bench.get("slug") or slug),
            config_hash=bench.get("config_hash") or "",
            locked=locked,
            status=bench.get("status") or "",
            managed=True,
            adopted=adopted,
            notes=notes,
        )

    # -- rewriting an existing benchmark in place -----------------------------

    def reapply_gate(self, *, slug: str, gate: Gate, track_id: int) -> tuple[str, list[str]]:
        """Rewrite the track's EXISTING benchmark to a new gate, in place.

        In place, not a replacement, for two reasons. The benchmark id is what
        an external contest board is bound to, and a track that swapped ids
        mid-season would silently stop forwarding. And the platform already
        knows how to handle the consequence: the config hash changes, so rows
        measured under the old gate keep their recorded hash and stop ranking,
        which is exactly what "the rules changed" should mean.

        Works off the benchmark's own export rather than the track's template,
        so a benchmark that was hand-tuned after creation keeps its params, and
        a track whose template is no longer recorded can still be re-gated.

        Returns (config_hash, notes). Raises BindingRefused for a benchmark
        this platform did not create.
        """
        return self._rewrite(
            slug=slug, track_id=track_id, mutate=lambda doc: apply_gate(doc, gate),
            what="the new gate",
        )

    def set_floors(
        self, *, slug: str, floors: dict[str, float], track_id: int,
        expected_config_hash: str = "",
    ) -> tuple[str, list[str]]:
        """Move (or add) minimum redlines on the track's existing benchmark,
        in place — `floors` maps `<module key>.<metric>` to the least passing
        value. Same mechanics as re-gating; the difference is what it means
        for the board, and that is the track's business, not this one's: a
        floor changes who passes, not what is measured, so the caller keeps
        the old hash in the track's lineage instead of un-ranking rows.

        Returns (config_hash, notes). Raises BindingRefused for a benchmark
        this platform did not create.
        """
        return self._rewrite(
            slug=slug, track_id=track_id, mutate=lambda doc: apply_floors(doc, floors),
            what="the new floors", expected_config_hash=expected_config_hash,
        )

    def set_params(
        self, *, slug: str, params: dict[str, Any], track_id: int
    ) -> tuple[str, list[str]]:
        """Change module params on the track's existing benchmark, in place —
        `params` maps `<module key>.<param>` to its new value. What the
        benchmark measures moves, so unlike a floor this is only comparable
        with what came before if the admin says it is; the track decides that,
        not this class.

        The names are checked against LLMBench's live module schema first.
        Its params model ignores extras, so an unknown name would be accepted
        with a 200 and then silently not applied — the one failure mode worth
        spending a round trip to rule out.

        Returns (config_hash, notes). Raises BindingRefused for a benchmark
        this platform did not create.
        """
        def mutate(doc: dict[str, Any]) -> list[str]:
            self._check_param_names(doc, params)
            return apply_params(doc, params)

        return self._rewrite(
            slug=slug, track_id=track_id, mutate=mutate, what="the new params",
        )

    def module_param_names(self, module_name: str) -> set[str] | None:
        """The params LLMBench's live copy of `module_name` accepts, or None
        when it will not say (an old platform, an unreachable one) — in which
        case the write itself is the only check there is."""
        try:
            response = self._call("GET", f"/modules/{module_name}")
        except (BindingError, httpx.HTTPError):
            return None
        if response.status_code != 200:
            return None
        properties = ((response.json() or {}).get("params_schema") or {}).get("properties")
        if not isinstance(properties, dict) or not properties:
            return None
        return set(properties)

    def _check_param_names(self, doc: dict[str, Any], params: dict[str, Any]) -> None:
        by_key = modules_by_key(doc)
        wanted: dict[str, set[str]] = {}
        for full_key in params:
            module_key, _, name = str(full_key).rpartition(".")
            mod = by_key.get(module_key)
            if mod is None or not name:
                continue  # apply_params says it better, and says it first
            wanted.setdefault(str(mod.get("module_name") or ""), set()).add(name)
        for module_name, names in sorted(wanted.items()):
            accepted = self.module_param_names(module_name)
            if accepted is None:
                logger.warning(
                    "LLMBench would not describe module %r; writing its params unchecked",
                    module_name,
                )
                continue
            unknown = sorted(n for n in names if n not in accepted)
            if unknown:
                raise BindingError(
                    f"module {module_name!r} on this LLMBench has no param "
                    f"{', '.join(repr(n) for n in unknown)} — it would be dropped in "
                    "silence rather than refused. Check the spelling, or update "
                    "LLMBench first."
                )

    def _open(self, *, slug: str, track_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """(benchmark, exported doc) for a benchmark this platform created for
        this track — the read half of a rewrite, shared with the previews so a
        dry run is refused for exactly the reasons the real write would be."""
        me = self.whoami()
        bench = self.get(slug)
        if bench is None:
            raise BindingError(f"LLMBench does not have a benchmark {slug!r}")
        if not self._ours(bench, me, track_id):
            raise BindingRefused(
                f"refusing to rewrite benchmark {slug!r}: not created by this "
                "platform for this track"
            )
        doc = self.export(int(bench["id"]))
        if not doc or not doc.get("modules"):
            raise BindingError(
                f"LLMBench would not export benchmark {slug!r}; cannot rewrite it "
                "without knowing what it currently runs"
            )
        return bench, doc

    def read(self, *, slug: str, track_id: int) -> dict[str, Any]:
        """The benchmark exactly as LLMBench holds it — the only view carrying
        module params, and so the only one an editor can be loaded from or a
        write verified against."""
        return self._open(slug=slug, track_id=track_id)[1]

    def preview_params(
        self, *, slug: str, params: dict[str, Any], track_id: int
    ) -> list[str]:
        """What `set_params` WOULD change here, against this track's own
        current values, without writing. Runs the same name check, so a param
        this LLMBench does not know fails the dry run rather than the roll."""
        _, doc = self._open(slug=slug, track_id=track_id)
        self._check_param_names(doc, params)
        return apply_params(doc, params)  # doc is our own export, not shared

    def _rewrite(
        self, *, slug: str, track_id: int, mutate, what: str, expected_config_hash: str = "",
    ) -> tuple[str, list[str]]:
        """Export the benchmark, let `mutate(doc)` edit its modules, and write
        them back under a momentarily lifted lock. Only ever on a benchmark
        this platform created for this track."""
        bench, doc = self._open(slug=slug, track_id=track_id)
        if expected_config_hash and bench.get("config_hash") != expected_config_hash:
            raise BindingRefused(
                f"benchmark {slug!r} changed since it was recorded on the track"
            )
        benchmark_id = int(bench["id"])
        notes = mutate(doc)

        # The lock blocks module edits, so it comes off for exactly this write
        # and goes back on even if the write fails — an unlocked track
        # benchmark is editable by anyone with an LLMBench admin account.
        was_locked = bool(bench.get("is_locked"))
        if was_locked:
            self._toggle_lock(benchmark_id, slug)
        try:
            response = self._call(
                "PUT",
                f"{ADMIN_BENCHMARKS}/{benchmark_id}",
                json={"modules": [_module_update(m) for m in doc["modules"]]},
            )
            if response.status_code != 200:
                raise BindingError(
                    f"LLMBench refused {what} ({response.status_code}): "
                    f"{response.text[:300]}"
                )
            self.written_document = doc
            return str(response.json().get("config_hash") or ""), notes
        finally:
            if was_locked:
                self._toggle_lock(benchmark_id, slug)

    def _toggle_lock(self, benchmark_id: int, slug: str) -> None:
        response = self._call("PUT", f"{ADMIN_BENCHMARKS}/{benchmark_id}/lock")
        if response.status_code != 200:
            raise BindingError(
                f"could not toggle the lock on benchmark {slug!r} "
                f"({response.status_code}): {response.text[:200]}"
            )

    # -- contest binding ------------------------------------------------------

    def set_contest(
        self, *, slug: str, contest_benchmark_id: int | None, track_id: int
    ) -> list[str]:
        """Point the track's benchmark at an external contest board (or clear it).

        LLMBench decides forwarding from the BENCHMARK, not the submission, so
        this is the whole binding — a per-entry field would have no effect. The
        push also asks it to forward only runs where every module passed; a
        baseline that breached the track's gate must not reach a contest board,
        and LLMBench's own default is to forward anything that merely finished.

        Only ever called on a benchmark this platform created for this track —
        the same rule as locking. Raises BindingRefused otherwise, and
        BindingError when LLMBench will not take it.

        Returns notes worth showing the admin — empty when the board is bound
        with the all-pass gate actually in force.
        """
        me = self.whoami()
        # Read by SLUG: LLMBench has no single-benchmark admin GET, and the
        # public read carries the creator and description the guard needs.
        bench = self.get(slug)
        if bench is None:
            raise BindingError(f"LLMBench does not have a benchmark {slug!r}")
        if not self._ours(bench, me, track_id):
            raise BindingRefused(
                f"refusing to set the contest board on benchmark {slug!r}: not "
                "created by this platform for this track"
            )
        benchmark_id = int(bench["id"])
        # 0 is LLMBench's "clear it" sentinel; None there means "leave alone".
        body: dict[str, Any] = {
            "contest_benchmark_id": contest_benchmark_id or 0,
            "only_forward_when_all_pass": True,
        }
        response = self._call("PUT", f"{ADMIN_BENCHMARKS}/{benchmark_id}", json=body)
        if response.status_code != 200:
            raise BindingError(
                f"LLMBench refused the contest board ({response.status_code}): "
                f"{response.text[:300]}"
            )

        # Confirm the gate actually took. An LLMBench that has not shipped it
        # yet drops the unknown field silently (its update schema ignores
        # extras) and answers 200 — so a successful PUT is NOT evidence, and
        # trusting it would leave a board quietly accepting failed entries.
        saved = response.json() if response.content else {}
        if not contest_benchmark_id:
            return []
        if saved.get("only_forward_when_all_pass") is not True:
            logger.warning(
                "benchmark %r is bound to contest board %s but LLMBench did not "
                "confirm only_forward_when_all_pass",
                slug, contest_benchmark_id,
            )
            return [
                "bound to the contest board, but this LLMBench did not accept the "
                "all-pass gate — until it does, an entry that FAILS the gate is "
                "still forwarded to the contest"
            ]
        return []

    # -- guard ----------------------------------------------------------------

    @staticmethod
    def _ours(bench: dict[str, Any], me: dict[str, Any], track_id: int) -> bool:
        return (
            bench.get("created_by_user_id") == me.get("id")
            and marker_for(track_id) in str(bench.get("description") or "")
        )

    def _ensure_locked(self, bench: dict[str, Any], me: dict[str, Any], track_id: int) -> bool:
        if bench.get("is_locked"):
            return True
        if not self._ours(bench, me, track_id):
            raise BindingRefused(
                f"refusing to lock benchmark {bench.get('slug')!r}: not created by this "
                "platform for this track"
            )
        # The lock endpoint TOGGLES; it is only ever called on a benchmark
        # just read as unlocked, so one call means "lock".
        response = self._call("PUT", f"{ADMIN_BENCHMARKS}/{bench['id']}/lock")
        if response.status_code != 200:
            raise BindingError(
                f"benchmark {bench.get('slug')!r} was created but could not be locked "
                f"({response.status_code}): {response.text[:200]}"
            )
        return bool(response.json().get("is_locked"))

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise BindingError(f"LLMBench unreachable: {exc}") from exc
