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

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import yaml
from app.plugin_api import (
    LLMBenchClient,
    checked_metric_catalog,
    checked_preview,
    metric_choices,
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


class UnavailableMetric(BindingRefused):
    """The proposed benchmark cannot supply a required reading."""


def _check_contract(receipt, document, contract):
    try:
        choices = metric_choices(receipt["metric_catalog"], document)
    except (KeyError, ValueError) as exc:
        raise BindingRefused("No consistent measurement catalog") from exc
    rank = {k for c in choices if "ranking" in c["uses"] for k in (c["key"], *c["aliases"])}
    available = {k for c in choices for k in (c["key"], *c["aliases"])}
    if contract["objective"] not in rank:
        raise UnavailableMetric(f"/ranking_metric: unavailable {contract['objective']}")
    if missing := set(contract["rules"]) - available:
        raise UnavailableMetric(f"/metric_rules: unavailable {sorted(missing)}")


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
    digest: str = ""
    metric_catalog: dict = field(default_factory=dict)
    generated_rules: dict = field(default_factory=dict)


def _catalog(bench: dict) -> dict:
    try:
        return checked_metric_catalog(bench) or {}
    except ValueError as exc:
        raise BindingRefused("LLMBench returned an inconsistent metric catalog") from exc


def marker_for(track_id: int) -> str:
    return f"{MARKER_PREFIX}{track_id}"


def description_for(track_id: int) -> str:
    # Track titles, rule versions and the scope of a rate can all change
    # independently of a sealed benchmark. Keep this ownership marker stable.
    return (
        f"Managed by Baseline Hub for track #{track_id}. "
        "See the module parameters for the workload and the track revision for scoring. "
        f"[{marker_for(track_id)}]"
    )


def prepare_gate(doc, gate, rules):
    # A managed export contains collection requirements only. Recover the
    # gated BFCL instances from the Track contract, never from telemetry.
    if doc.get("measurement_only"):
        for name, mod in modules_by_key(doc).items():
            if mod["module_name"] != "bfcl_v4" or not rules:
                continue
            if rules.get(name + ".request_output_tps", {}).get("min") is None:
                continue
            mod["metric_configs"] = [
                {"key": "request_output_tps", "role": "redline"},
                {
                    "key": "uptime",
                    "role": "redline",
                    "min_val": rules.get(name + ".uptime", {}).get("min"),
                },
            ]
    return apply_gate(doc, gate)

class BenchmarkBinder:
    def __init__(self, client: LLMBenchClient | None = None):
        self.client = client or LLMBenchClient()
        self._me: dict[str, Any] | None = None
        self.written_binding: Binding | None = None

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
        catalog = _catalog(bench)
        document = {}
        if bench.get("measurement_only"):
            if not catalog:
                raise BindingRefused("Missing sealed measurement catalog")
            document = self.verified_export(slug, bench["id"], bench.get("config_hash") or "")
            if document.get("measurement_only") is not True or not document.get("modules"):
                raise BindingRefused("Cannot verify the measurement-only export")
        return Binding(
            benchmark_id=int(bench["id"]),
            slug=slug,
            config_hash=bench.get("config_hash") or "",
            locked=bool(bench.get("is_locked")),
            status=bench.get("status") or "",
            managed=ours,
            digest=bench.get("sealed_digest") or "",
            metric_catalog=catalog,
            document=document,
            notes=(
                ["re-bound to the benchmark this platform made for this track"]
                if ours
                else ["bound to an existing benchmark; not managed by the platform"]
            ),
        )

    @staticmethod
    def prepare_template(document):
        from app.plugin_api import compile_measurement

        return compile_measurement(document)

    def preview_measurement(self, wanted: dict, contract=None) -> dict:
        """Resolve collection capabilities without importing or sealing a benchmark."""
        if wanted.get("contest_benchmark_id"):
            raise BindingRefused("Measurement-only benchmarks cannot forward native verdicts")
        modules = [
            _module_update({"order_index": i, **mod}) for i, mod in enumerate(wanted["modules"])
        ]
        response = self._call(
            "POST", f"{ADMIN_BENCHMARKS}/metric-preview",
            json={"measurement_only": True, "modules": modules},
        )
        try:
            data = response.json() if response.status_code == 200 else {}
        except ValueError as exc:
            raise BindingRefused("LLMBench returned an invalid measurement preview") from exc
        if not isinstance(data, dict) or data.get("measurement_only") is not True:
            raise BindingRefused("LLMBench did not confirm measurement-only support")
        if contract or "metric_catalog" in data:
            try:
                preview = checked_preview(data, modules)
            except (KeyError, ValueError) as exc:
                raise BindingRefused("No consistent measurement catalog in preview") from exc
            if contract:
                _check_contract(preview, wanted, contract)
            return preview
        preview_digest = data.get("preview_digest")
        if not preview_digest:
            raise BindingRefused("LLMBench did not provide a measurement preview digest")
        return data

    def create(self, *, slug: str, yaml_text: str, track_id: int, contract=None) -> Binding:
        """Create the benchmark from the filled template and lock it.

        A slug clash is adopted only when the existing benchmark was created
        by this very account for this very track (a retry after a failure
        between create and lock); anything else is refused, never touched.
        """
        me = self.whoami()
        wanted = yaml.safe_load(yaml_text)
        only = wanted.get("measurement_only", False)
        if type(only) is not bool:
            raise BindingRefused("Invalid benchmark measurement mode")
        preview_digest = None
        if only:
            preview = self.preview_measurement(wanted, contract)
            preview_digest = preview["preview_digest"]
            expected = (contract or {}).get("preview_digest")
            if expected and preview_digest != expected:
                raise BindingRefused("Measurement capabilities changed. Preview again.")
        group = f"llm-autotune/track-{track_id}"
        wanted["group_tags"] = list(dict.fromkeys([*(wanted.get("group_tags") or []), group]))
        wanted.setdefault("version", "v0")
        yaml_text = yaml.safe_dump(wanted, sort_keys=False, allow_unicode=True)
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
        if not self._ours(bench, me, track_id) or bench.get("slug") != slug:
            raise BindingRefused("LLMBench returned an unexpected benchmark owner or slug")
        if bench.get("measurement_only", False) is not only:
            raise BindingRefused("LLMBench returned a different measurement mode")
        document = wanted
        if adopted:
            current = self.verified_export(slug, bench["id"], bench.get("config_hash") or "")
            if (not current or current.get("measurement_only", False) is not only
                    or str(current.get("version")) != str(wanted["version"])
                    or current.get("status") != wanted.get("status", "draft")
                    or [_module_update(m) for m in current["modules"]]
                    != [_module_update(m) for m in wanted["modules"]]):
                raise BindingRefused("Existing benchmark has a different definition")
            # A retry may cross a deployment. Retain the actual sealed metadata.
            document = current
        sealed = self._seal(bench, preview_digest=preview_digest)
        receipt = _catalog(sealed)
        if only and contract:
            _check_contract(receipt, document, contract)
        locked = True
        notes = ["adopted the benchmark created earlier for this track"] if adopted else []
        return Binding(
            benchmark_id=int(bench["id"]),
            slug=str(bench.get("slug") or slug),
            config_hash=bench.get("config_hash") or "",
            locked=locked,
            status=bench.get("status") or "",
            managed=True,
            adopted=adopted,
            document=document,
            digest=sealed["sealed_digest"],
            metric_catalog=receipt,
            notes=notes,
        )

    def reapply_gate(
        self,
        *,
        slug: str,
        gate: Gate,
        track_id: int,
        expected_config_hash: str = "",
        rules: dict | None = None,
        contract: dict | None = None,
    ) -> tuple[str, list[str]]:
        return self._rewrite(
            slug=slug, track_id=track_id, mutate=lambda doc: prepare_gate(doc, gate, rules),
            what="the new gate", expected_config_hash=expected_config_hash, contract=contract,
        )

    def set_floors(
        self, *, slug: str, floors: dict[str, float], track_id: int,
        expected_config_hash: str = "",
    ) -> tuple[str, list[str]]:
        return self._rewrite(
            slug=slug, track_id=track_id, mutate=lambda doc: apply_floors(doc, floors),
            what="the new floors", expected_config_hash=expected_config_hash,
        )

    def set_params(
        self, *, slug: str, params: dict[str, Any], track_id: int, expected_config_hash: str = "",
        contract: dict | None = None,
    ) -> tuple[str, list[str]]:
        def mutate(doc: dict[str, Any]) -> list[str]:
            self._check_param_names(doc, params)
            return apply_params(doc, params)

        return self._rewrite(
            slug=slug, track_id=track_id, mutate=mutate, what="the new params",
            expected_config_hash=expected_config_hash, contract=contract,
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
        contract: dict | None = None,
    ) -> tuple[str, list[str]]:
        """Publish a sibling from the exact export. Never open the old lock."""
        bench, doc = self._open(slug=slug, track_id=track_id)
        if expected_config_hash and bench.get("config_hash") != expected_config_hash:
            raise BindingRefused(f"benchmark {slug!r} changed since it was recorded on the track")
        if bench.get("contest_benchmark_id"):
            raise BindingRefused("External contest forwarding must be unbound before replacement")
        if not bench.get("config_hash") or not bench.get("is_locked"):
            raise BindingRefused(f"Cannot verify the previous definition for {what}")
        notes = mutate(doc)
        generated = {}
        if doc.get("measurement_only"):
            from app.plugin_api import compile_measurement

            try:
                doc, generated = compile_measurement(doc)
            except ValueError as exc:
                raise BindingRefused(str(exc)) from exc
        version = str(doc.get("version") or "0").removeprefix("v")
        number = int(version) + 1 if version.isdecimal() else 1
        doc["version"] = f"v{number}"
        doc["description"] = description_for(track_id)
        suffix = hashlib.sha256(json.dumps(
            [bench["id"], bench["config_hash"], doc["modules"]], sort_keys=True,
        ).encode()).hexdigest()[:12]
        stem = re.sub(r"-v[0-9]+-[0-9a-f]{12}$", "", slug)
        doc["slug"] = f"{stem[:72]}-v{number}-{suffix}"
        current = self.live(slug)
        if (not current or current["id"] != bench["id"]
                or current["config_hash"] != bench["config_hash"] or not current["is_locked"]):
            raise BindingRefused("Benchmark changed during export")
        binding = self.create(
            slug=doc["slug"], yaml_text=yaml.safe_dump(doc), track_id=track_id,
            **({"contract": contract} if contract else {}),
        )
        binding.generated_rules = generated
        self.written_binding = binding
        return binding.config_hash, notes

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
        if contest_benchmark_id and bench.get("measurement_only"):
            raise BindingRefused("Measurement-only benchmarks cannot forward native verdicts")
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
            and f"[{marker_for(track_id)}]" in str(bench.get("description") or "")
        )

    def _seal(self, bench: dict[str, Any], *, preview_digest=None) -> dict[str, Any]:
        if not preview_digest and bench.get("sealed_digest") and bench.get("is_locked"):
            return bench
        response = self._call(
            "PUT", f"{ADMIN_BENCHMARKS}/{bench['id']}/seal",
            params={"expected_config_hash": bench["config_hash"],
                    **({"expected_preview_digest": preview_digest} if preview_digest else {})},
        )
        if response.status_code != 200:
            raise BindingError(f"LLMBench could not seal the definition ({response.status_code})")
        sealed = response.json()
        if (not sealed.get("is_locked") or not sealed.get("sealed_digest")
                or sealed.get("measurement_only", False) is not bench.get("measurement_only", False)
                or sealed.get("id") != bench["id"]
                or sealed.get("config_hash") != bench["config_hash"]):
            raise BindingError("LLMBench did not confirm the sealed definition")
        return sealed

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise BindingError(f"LLMBench unreachable: {exc}") from exc
