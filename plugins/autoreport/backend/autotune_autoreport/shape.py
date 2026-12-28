"""What a report is made of: each scenario's kind, and the quality scores.

A benchmark combines a few LLMBench modules, and a report reads each one
differently. The kinds are a closed list, decided from how the module was
configured — never from what happened to be measured — so a quick check at one
concurrency is never read as a sweep whose search stopped early:

    sweep    perf_guidellm_sweep, SLO-best over several concurrencies
    point    perf_guidellm_sweep at one fixed concurrency (report_level: fixed,
             or a single concurrency)
    replay   recorded traffic at fixed concurrency or following timestamps
    bfcl     BFCL V4 tool calling at a fixed case concurrency or across a scan
    quality  a question-set score (opencompass), held to a floor

A module outside this list makes the benchmark unreportable, with the reason:
adding one is a deliberate change here, an outline section for it
(outline.py), its facts (facts.py) and its prompt guidance (prompts/).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

SCENARIO_MODULES = {"perf_guidellm_sweep": "sweep", "replay": "replay", "bfcl_v4": "bfcl"}
QUALITY_MODULES = {"opencompass"}


@dataclass
class Scenario:
    key: str
    kind: str  # sweep | point | replay | bfcl
    module: str
    label: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    concurrency: int | None = None
    schedule: str | None = None
    window: str | None = None


@dataclass
class Shape:
    scenarios: list[Scenario] = field(default_factory=list)
    quality: list[str] = field(default_factory=list)  # headline.quality keys
    unsupported: list[str] = field(default_factory=list)
    has_quality_module: bool = False

    @property
    def bfcl_only(self) -> bool:
        return (not self.has_quality_module and bool(self.scenarios)
                and all(s.kind == "bfcl" for s in self.scenarios))

    @property
    def kinds(self) -> list[str]:
        return [s.kind for s in self.scenarios]

    def of(self, kind: str) -> list[Scenario]:
        return [s for s in self.scenarios if s.kind == kind]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _concurrencies(params: dict[str, Any]) -> list[int]:
    raw = params.get("concurrencies")
    if isinstance(raw, list):
        items = raw
    else:
        items = [p for p in str(raw or "").replace(" ", "").split(",") if p]
    out = []
    for item in items:
        try:
            out.append(int(float(item)))
        except (TypeError, ValueError):
            continue
    return out


def _int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def kind_of(module_name: str, params: dict[str, Any]) -> str | None:
    """A scenario module's kind, from its configuration; None when no outline
    covers the module."""
    kind = SCENARIO_MODULES.get(module_name.split("#", 1)[0])
    if kind != "sweep":
        return kind
    if params.get("search_mode") == "auto":
        return "sweep"
    if str(params.get("report_level") or "") == "fixed" or len(_concurrencies(params)) == 1:
        return "point"
    return "sweep"


def shape_of(doc: dict[str, Any]) -> Shape:
    """The shape of a comparison (the agent API's comparison document)."""
    modules = {m["key"]: m for m in doc.get("benchmark", {}).get("modules", [])}
    shape = Shape(has_quality_module=any(
        m.get("module_name") in QUALITY_MODULES for m in modules.values()
    ))
    for s in doc["baseline"]["results"].get("scenarios", []):
        module = modules.get(s["key"], {})
        name = module.get("module_name") or s["key"].split("#", 1)[0]
        params = module.get("params") or {}
        kind = "replay" if s.get("kind") == "replay" else kind_of(name, params)
        if kind is None:
            shape.unsupported.append(f"scenario {s['key']}: module {name} has no report kind")
            continue
        concurrency = None
        summary = s.get("summary") or {}
        schedule = (summary.get("schedule") or params.get("schedule") or "closed"
                    if kind == "replay" else None)
        window = None
        if schedule == "closed":
            window = summary.get("window") or (
                "steady_state" if params.get("steady_state_only") else "full_run"
            )
            concurrency = _int(summary.get("concurrency")) or _int(params.get("concurrency"))
        if kind == "point":
            concurrency = _int(params.get("fixed_level")) or (_concurrencies(params) or [None])[0]
        elif kind == "bfcl" and not (
            params.get("concurrency_grid") or (s.get("summary") or {}).get("concurrency_grid")
        ):
            concurrency = _int(params.get("concurrency")) or _int(
                (s.get("best_level") or {}).get(
                    "case_concurrency" if kind == "bfcl" else "concurrency"
                )
            )
        shape.scenarios.append(Scenario(
            key=s["key"], kind=kind, module=name, label=s.get("label") or "",
            input_tokens=s.get("input_tokens"), output_tokens=s.get("output_tokens"),
            concurrency=concurrency, schedule=schedule, window=window,
        ))
    scenario_keys = {s.key for s in shape.scenarios}
    for key, module in modules.items():
        if module.get("is_scenario") or key in scenario_keys:
            continue
        if module.get("module_name") not in QUALITY_MODULES:
            shape.unsupported.append(
                f"module {key} ({module.get('module_name')}) has no report section"
            )
    # Quality: the scores the report's quality table shows — those held by a
    # redline or a quality floor (the renderer's rule), not every number a
    # quality module reports (its elapsed time, token counts, latencies).
    results = doc["baseline"]["results"]
    quality = (results.get("headline") or {}).get("quality") or {}
    keys: list[str] = []
    bfcl_keys = {s.key for s in shape.of("bfcl")}
    for v in results.get("verdicts") or []:
        if v.get("module") in bfcl_keys:
            continue
        key = f"{v.get('module')}.{v.get('metric')}"
        if v.get("role") in ("redline", "quality_floor") and key in quality and key not in keys:
            keys.append(key)
    if shape.bfcl_only:
        available_keys = {
            key
            for run in (doc["baseline"], *doc.get("attempts", []))
            for key in ((run["results"].get("headline") or {}).get("quality") or {})
        }
        keys.extend(
            f"{scenario.key}.accuracy" for scenario in shape.of("bfcl")
            if f"{scenario.key}.accuracy" in available_keys
        )
    shape.quality = keys
    if not shape.scenarios:
        shape.unsupported.append("the benchmark has no performance scenario")
    return shape
