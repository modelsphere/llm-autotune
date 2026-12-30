"""The five parts of a run, built from a loaded RunBundle.

Pure functions: rows in, pydantic out, no session. Each part is the same
object whether served alone or embedded in a document — that is the whole
point of having parts.

Sources, so nobody has to rediscover them:
- launch: the job's recipe or the campaign + candidate. The docker line is the one stored on the
  run; the engine command comes from the same adapter that produced it.
- environment: `Run.env_snapshot` (the in-container version probe) plus the
  machine row.
- benchmark: the module verdicts recomputed from the raw LLMBench submission
  for frozen params and the full metric_configs, the campaign's objective for
  the platform's overlay.
- results: the latest llmbench `Result` (metrics + raw), its scenario
  summary and module verdicts.
"""

from __future__ import annotations

import logging
import re
import shlex
from datetime import datetime
from typing import Any

from app import staging
from app.agent.loader import RunBundle
from app.control.engines import get_adapter
from app.control.engines.flags import render_flag
from app.control.launch.base import LaunchSpec, MachineInfo
from app.control.launch_config import LaunchConfig
from app.core.config import get_settings
from app.db.models import RunStatus
from app.evaluation.gate import Gate
from app.evaluation.llmbench import _keyed_runs, module_reports
from app.evaluation.measurement_comparison import frozen_dataset
from app.evaluation.point_values import MACHINE_GPUS, SWEEP, legacy_auto, normalized_tps, ref_key
from app.evaluation.scenarios import (
    is_bfcl,
    is_replay,
    is_scenario,
    scenario_label,
    scenarios_of,
)
from app.evaluation.track_metrics import evaluate_track, objective_unit
from app.measures import Reader
from app.objective import redlines, target_metric
from app.schemas.agent import (
    BenchmarkLLMBenchOut,
    BenchmarkModuleOut,
    BenchmarkPart,
    BenchmarkPlatformOut,
    EnvironmentPart,
    FailureOut,
    LaunchConfigOut,
    LaunchOrigin,
    LaunchPart,
    LaunchRendered,
    MachineOut,
    ModuleStatusOut,
    QualityOut,
    ResultsHeadline,
    ResultsPart,
    ScenarioLevel,
    ScenarioMeasures,
    ScenarioOut,
    VerdictOut,
)

logger = logging.getLogger(__name__)

_LEVEL_KEY = re.compile(r"^c(\d+)$")
_TERMINAL_FAILED = {RunStatus.FAILED.value, RunStatus.KILLED.value}
_RUNNING = {
    RunStatus.LAUNCHING.value,
    RunStatus.WAITING_READY.value,
    RunStatus.HEALTH_CHECK.value,
    RunStatus.BENCHING.value,
    RunStatus.SERVING.value,
}


def links_for(run_id: int) -> dict[str, str]:
    base = f"/api/agent/v1/runs/{run_id}"
    return {
        "self": base,
        "launch": f"{base}/launch",
        "environment": f"{base}/environment",
        "benchmark": f"{base}/benchmark",
        "results": f"{base}/results",
        "raw": f"{base}/results/raw",
        "log": f"{base}/log",
    }


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _as_int(value: Any) -> int | None:
    n = _number(value)
    return int(n) if n is not None else None


def _first_line(text: str | None, limit: int = 300) -> str:
    if not text:
        return ""
    line = str(text).strip().splitlines()[0] if str(text).strip() else ""
    return line[:limit]


def _llmbench_web_base() -> str:
    settings = get_settings()
    if settings.llmbench_web_url:
        return settings.llmbench_web_url.rstrip("/")
    base = (settings.llmbench_base_url or "").rstrip("/")
    return base.removesuffix("/api") if base else ""


# -- launch ------------------------------------------------------------------


def launch_config_of(b: RunBundle) -> LaunchConfig:
    snapshot = _snapshot(b)
    if b.overlay is not None and b.overlay.launch is not None:
        cfg = b.overlay.launch
    elif b.campaign is not None:
        args = dict(b.candidate.config or {}) if b.candidate is not None else None
        cfg = LaunchConfig.from_campaign(b.campaign, engine_args=args)
        if b.run.service_port:
            cfg = cfg.model_copy(update={"service_port": int(b.run.service_port)})
    elif b.job_launch is not None:
        cfg = b.job_launch
    else:
        cfg = LaunchConfig()
    if not cfg.model_path:
        path = b.campaign.model_path if b.campaign is not None else ""
        cfg = cfg.model_copy(update={"model_path": path or ""})
    if not cfg.gpu_type:
        gpu_type = str(snapshot.get("card_type") or "") or (
            b.machine.gpu_type if b.machine is not None else ""
        )
        cfg = cfg.model_copy(update={"gpu_type": gpu_type})
    return cfg


def _snapshot(b: RunBundle) -> dict[str, Any]:
    """The run's environment probe, else the one a plugin kept for it."""
    return dict(b.run.env_snapshot or {}) or dict(b.overlay.env_snapshot if b.overlay else {})


def cards_of(b: RunBundle, cfg: LaunchConfig | None = None) -> int:
    """Use the same measured deployment size as the board, including all machines."""
    if b.overlay is not None and b.overlay.cards:
        return int(b.overlay.cards)
    if b.job_cards:
        return b.job_cards
    cfg = cfg or launch_config_of(b)
    if cfg.engine_args:
        return cfg.cards
    return len(getattr(b.run, "gpu_indices", None) or []) or 1


def _engine_command(b: RunBundle, cfg: LaunchConfig) -> str:
    """The in-container server line, from the engine adapter. Empty when the
    engine is unknown rather than guessed."""
    try:
        spec = LaunchSpec(
            run_id=b.run.id,
            machine=(
                MachineInfo.of(b.machine)
                if b.machine
                else MachineInfo(name="machine", host="0.0.0.0")
            ),
            engine=cfg.engine,
            image=cfg.image,
            model_path=cfg.model_path,
            served_model_name=cfg.served_model_name,
            engine_args=dict(cfg.engine_args or {}),
            gpu_indices=list(b.run.gpu_indices or []),
            port=int(cfg.service_port or b.run.service_port or 28200),
            env=dict(cfg.extra_env or {}),
            volumes=dict(cfg.extra_volumes or {}),
        )
        return shlex.join(get_adapter(cfg.engine).build_command(spec))
    except (ValueError, TypeError):
        return ""


# Parallelism leads a serve command, the way people read one: how many cards
# first, then the tuning.
_PARALLEL_KEYS = ("tp", "tp_size", "tensor_parallel_size", "dp", "dp_size",
                  "data_parallel_size", "pp", "pp_size", "pipeline_parallel_size", "ep",
                  "ep_size")


# Env the platform's container needs and a person's own box does not: the
# NVIDIA runtime's knobs, and the device list the platform assigns.
_CONTAINER_ENV = frozenset({
    "NVIDIA_DISABLE_REQUIRE", "NVIDIA_VISIBLE_DEVICES", "NVIDIA_DRIVER_CAPABILITIES",
    "CUDA_VISIBLE_DEVICES",
})


def serve_command(cfg: LaunchConfig) -> str:
    """The command a person runs to serve this config on their own box:
    `sglang serve` / `vllm serve` against the real weights path, one flag per
    line, env vars in front. Nothing the platform adds to run it (container,
    mounts, host/port, the pod) — those are how we ran it, not the config.
    Empty for an engine we cannot spell."""
    from app.control.engines.flags import negated_flag

    if cfg.engine == "sglang":
        head = ["sglang serve", f"--model-path {shlex.quote(cfg.model_path)}"]
    elif cfg.engine == "vllm":
        head = [f"vllm serve {shlex.quote(cfg.model_path)}"]
    else:
        return ""
    if cfg.served_model_name:
        head.append(f"--served-model-name {shlex.quote(cfg.served_model_name)}")
    args = dict(cfg.engine_args or {})
    ordered = [k for k in _PARALLEL_KEYS if k in args] + sorted(
        k for k in args if k not in _PARALLEL_KEYS
    )
    lines = []
    for key in ordered:
        value = args[key]
        flag = render_flag(cfg.engine, key)
        if isinstance(value, bool):
            if value:
                lines.append(flag)
            elif (negated := negated_flag(cfg.engine, key)) is not None:
                lines.append(negated)
        elif value is not None:
            lines.append(f"{flag} {shlex.quote(str(value))}")
    env = [
        f"{k}={shlex.quote(str(v))}"
        for k, v in sorted((cfg.extra_env or {}).items())
        if k not in _CONTAINER_ENV
    ]
    first = " ".join([*env, head[0]])
    return " \\\n  ".join([first, *head[1:], *lines])


def launch_part(b: RunBundle) -> LaunchPart:
    cfg = launch_config_of(b)
    docker = (b.overlay.launch_command if b.overlay else "") or ""
    if b.run.job_id is None:
        docker = b.run.launch_command or docker
    elif docker == b.run.launch_command:
        # A Job manifest can contain secrets, even when mirrored by a plugin.
        docker = ""
    source = (b.overlay.source if b.overlay else "") or "campaign"
    extensions = dict(b.overlay.origin if b.overlay else {})
    if b.job_launch is not None and b.overlay is None:
        job = b.run.job
        source = "workspace_job" if job.workspace_id is not None else "job"
        extensions.update(
            job_id=job.id, config_id=job.config_id, workspace_id=job.workspace_id, final=job.final,
        )
    origin = LaunchOrigin(
        source=source,
        campaign_id=b.campaign.id if b.campaign else None,
        campaign_name=b.campaign.name if b.campaign else "",
        candidate_id=b.candidate.id if b.candidate else None,
        extensions=extensions,
    )
    return LaunchPart(
        run_id=b.run.id,
        config=LaunchConfigOut(**cfg.model_dump()),
        cards=cards_of(b, cfg),
        rendered=LaunchRendered(
            docker_command=docker,
            engine_command=_engine_command(b, cfg),
            serve_command=serve_command(cfg),
            engine_flags={k: render_flag(cfg.engine, k) for k in sorted(cfg.engine_args or {})},
        ),
        origin=origin,
    )


def run_label(b: RunBundle) -> str:
    """How a run is named in a comparison: what a plugin calls it, else the
    campaign and the run id."""
    if b.overlay is not None and b.overlay.label:
        return b.overlay.label
    if b.campaign is not None:
        return f"{b.campaign.name} · run {b.run.id}"
    return f"run {b.run.id}"


# -- environment -------------------------------------------------------------


def _duration(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 1)


def environment_part(b: RunBundle) -> EnvironmentPart:
    snapshot = _snapshot(b)

    def lifted(key: str) -> str | None:
        value = snapshot.get(key)
        return str(value) if value not in (None, "") else None

    return EnvironmentPart(
        run_id=b.run.id,
        machine=MachineOut(
            name=b.machine.name if b.machine else (b.overlay.machine_name if b.overlay else ""),
            gpu_type=b.machine.gpu_type if b.machine else "",
            gpu_count=b.machine.gpu_count if b.machine else 0,
            driver=(b.machine.driver if b.machine else "") or "ssh_docker",
        ),
        gpu_indices=list(b.run.gpu_indices or snapshot.get("gpu_indices") or []),
        card_type=lifted("card_type") or lifted("machine_gpu_type"),
        engine_version=lifted("engine_version"),
        torch_version=lifted("torch_version"),
        cuda_version=lifted("cuda_version"),
        gpu_name=lifted("gpu_name"),
        image_digest=lifted("image_digest"),
        started_at=b.run.started_at,
        finished_at=b.run.finished_at,
        duration_seconds=_duration(b.run.started_at, b.run.finished_at),
        snapshot=snapshot,
    )


# -- benchmark -----------------------------------------------------------------


def frozen_reports(b: RunBundle) -> list[dict[str, Any]]:
    """The module verdicts as a plugin froze them at harvest, else recomputed
    from the raw benchmark payload."""
    if b.overlay is not None and b.overlay.module_reports:
        return [r for r in b.overlay.module_reports if isinstance(r, dict)]
    if b.result is not None and b.result.raw:
        return module_reports(b.result.raw)
    return []


def _raw_runs(b: RunBundle) -> dict[str, dict[str, Any]]:
    raw = (b.result.raw if b.result is not None else None) or {}
    if not isinstance(raw, dict) or not raw.get("runs"):
        return {}
    return {key: run for key, run in _keyed_runs(raw)}


def modules_of(b: RunBundle) -> list[BenchmarkModuleOut]:
    raw_runs = _raw_runs(b)
    out: list[BenchmarkModuleOut] = []
    for index, report in enumerate(frozen_reports(b)):
        key = str(report.get("module") or report.get("module_name") or "")
        params = dict(report.get("params") or {})
        raw_run = raw_runs.get(key) or {}
        configs = raw_run.get("metric_configs_json")
        if not isinstance(configs, list):
            configs = [
                {
                    "key": bound.get("metric"),
                    "role": bound.get("role"),
                    "min_val": bound.get("min"),
                    "max_val": bound.get("max"),
                }
                for bound in report.get("bounds") or []
                if isinstance(bound, dict)
            ]
        out.append(
            BenchmarkModuleOut(
                key=key,
                module_name=str(report.get("module_name") or key.split("#")[0]),
                order_index=int(raw_run.get("order_index", index) or index),
                weight=_number(raw_run.get("weight")),
                # A sweep or a traffic replay: the board's rule, so the two
                # never disagree about what a scenario is.
                is_scenario=is_scenario(report),
                label=scenario_label(report),
                params=params,
                metric_configs=[c for c in configs if isinstance(c, dict)],
            )
        )
    return out


def platform_overlay(campaign, *, stage: str = staging.SCREEN) -> BenchmarkPlatformOut:
    """What the PLATFORM says about this benchmark, next to what the benchmark
    itself reported: which metric decides better, and the SLO the objective's
    redlines imply."""
    if campaign is None:
        return BenchmarkPlatformOut()
    objective = staging.objective(campaign, stage)
    gate = Gate.from_objective(objective)
    return BenchmarkPlatformOut(
        ranking_metric=target_metric(objective),
        objective=dict(objective),
        slo=gate.to_dict() if gate else {},
        gate_text=gate.describe() if gate else "",
        max_run_minutes=staging.max_run_minutes(campaign, stage, 0),
        quality_floors=_quality_floors(objective),
    )


def benchmark_part(b: RunBundle) -> BenchmarkPart:
    raw = (b.result.raw if b.result is not None else None) or {}
    told = dict(b.overlay.benchmark if b.overlay else {})
    stage = staging.stage_of(b.candidate)
    slug = str(
        told.get("slug") or raw.get("benchmark_slug") or b.run.benchmark_slug
        or (staging.benchmark_slug(b.campaign, stage) if b.campaign else "")
    )
    frozen = str(told.get("config_hash_frozen") or raw.get("benchmark_config_hash") or "")
    recorded = str(told.get("config_hash_recorded") or "")
    web = _llmbench_web_base()
    llmbench_submission = b.run.llmbench_submission_id or str(told.get("submission_id") or "")
    platform = b.overlay.platform if b.overlay is not None else None
    pin = (b.run.job.benchmark_pin or {}) if b.job_launch is not None else {}
    build, _ = frozen_dataset(raw, (b.result.metrics if b.result else None) or {}, pin)
    if platform is None and b.job_launch is not None:
        if b.workspace_decision and not slug:
            slug = b.run.job.benchmark_slug
        objective = ranking_objective_of(b)
        platform = BenchmarkPlatformOut(
            ranking_metric=objective.get("target_metric", ""), objective=objective,
        )
        told.setdefault("benchmark_id", pin.get("benchmark_id"))
        recorded = recorded or str(pin.get("benchmark_hash") or "")
    return BenchmarkPart(
        run_id=b.run.id,
        llmbench=BenchmarkLLMBenchOut(
            slug=slug,
            url=f"{web}/benchmarks/{slug}" if web and slug else "",
            submission_id=llmbench_submission or "",
            submission_url=(
                f"{web}/submissions/{llmbench_submission}" if web and llmbench_submission else ""
            ),
            benchmark_id=told.get("benchmark_id"),
            config_hash_frozen=frozen,
            config_hash_recorded=recorded,
            drifted=bool(frozen and recorded and frozen != recorded),
            dataset_build_id=str(told.get("dataset_build_id") or "")
            or build or (b.campaign.dataset_build_id if b.campaign else "")
            or "",
        ),
        modules=modules_of(b),
        platform=platform or platform_overlay(b.campaign, stage=stage),
    )


# -- results -----------------------------------------------------------------


def results_status(b: RunBundle) -> str:
    if b.result is not None:
        return "measured"
    status = b.run.status
    if status in _TERMINAL_FAILED or status == RunStatus.SUCCEEDED.value:
        return "failed"
    if status in _RUNNING:
        return "running"
    return "queued"


def ttft_percentile_of(campaign) -> str:
    gate = Gate.from_objective(campaign.objective) if campaign is not None else None
    return (gate.ttft_percentile if gate else "") or "p50"


def _meets(level: dict[str, Any], gate: Gate | None, pct: str) -> bool:
    """Did this level meet the SLO: the sweep's own per-level verdict when it
    gave one, else the campaign's gate applied to the level's numbers."""
    flag = level.get("meets_slo")
    if isinstance(flag, bool | int | float) and flag is not None:
        return bool(flag)
    if gate is None:
        return False
    ttft = _number(level.get(f"ttft_{pct}_ms"))
    tps = _number(level.get("request_output_tps"))
    if gate.ttft_ms and (ttft is None or ttft > gate.ttft_ms):
        return False
    return not (gate.min_request_output_tps and (tps is None or tps < gate.min_request_output_tps))


def highest_slo_concurrency(b: RunBundle) -> int | None:
    """The largest measured request concurrency that passed a sweep's SLO."""
    gate = _gate(b)
    if gate is not None and not (gate.ttft_ms or gate.min_request_output_tps):
        gate = None
    pct = (gate.ttft_percentile if gate else "") or "p50"
    passing: list[int] = []
    for scenario in results_part(b).scenarios:
        if scenario.kind == "bfcl":
            # BFCL scans concurrent cases. The router limits HTTP requests.
            for level in scenario.levels:
                if level.error or level.metrics.get("eligible") != 1:
                    continue
                peak = _number(level.metrics.get("active_http_peak"))
                if peak is not None and peak > 0 and peak.is_integer():
                    passing.append(int(peak))
            continue
        if scenario.kind != "sweep":
            continue
        if scenario.summary.get("search_mode") == "auto":
            confirmed = _number(scenario.best_level.get("concurrency"))
            if confirmed is not None and confirmed > 0 and confirmed.is_integer():
                passing.append(int(confirmed))
            continue
        reported = _number(scenario.summary.get("concurrency"))
        if (
            scenario.summary.get("meets_gate") is True
            and reported is not None and reported > 0 and reported.is_integer()
        ):
            passing.append(int(reported))
        passing.extend(
            level.concurrency for level in scenario.levels
            if level.concurrency > 0 and not level.error and _meets(level.metrics, gate, pct)
        )
    return max(passing, default=None)


def best_level_of(
    scenario: ScenarioOut, *, cards: int, ttft_percentile: str, gate: Gate | None = None,
) -> dict[str, Any]:
    """Format the chosen scalars. Never search the diagnostic levels for a substitute."""
    pct = ttft_percentile
    m, summary = scenario.metrics, scenario.summary
    if summary.get("schedule") == "timed":
        return {}
    if summary.get("selection_status") in ("insufficient_evidence", "failed", "cancelled"):
        return {}
    if scenario.kind == "sweep" and (
        summary.get("selected_point_id") is None or summary.get("meets_gate") is False
    ):
        return {}
    if scenario.kind == "bfcl" and m.get("sweep_canceled") in (1, True, "1", "true"):
        return {}
    if scenario.kind == "bfcl" and scenario.levels and summary.get("case_concurrency") is None:
        return {}

    rates = {}
    for key in ("total", "input", "output"):
        rate = normalized_tps(m, key + "_tpm", cards)
        rates[key + "_tps_per_machine"] = rate
        rates[key + "_tps_per_gpu"] = rate / MACHINE_GPUS if rate is not None else None
    if scenario.kind == "bfcl":
        return {
            **rates, "case_concurrency": _number(summary.get("case_concurrency")),
            "generation_ttft_ms": _number(m.get(f"first_token_{pct}_ms")),
            "answer_ttft_ms": _number(m.get(f"ttft_{pct}_ms")),
            "passed_cases_per_hour": _number(m.get("passed_cases_per_hour")),
            "accuracy": _number(m.get("accuracy")), "ttft_ms": _number(m.get(f"ttft_{pct}_ms")),
        }
    if rates["total_tps_per_gpu"] is None:
        return {}
    return {
        **rates, "concurrency": _number(summary.get("concurrency")),
        "ttft_ms": _number(summary.get("ttft_ms")),
        "request_output_tps": _number(summary.get("request_output_tps")),
    }


def _levels(metrics_json: dict[str, Any]) -> list[ScenarioLevel]:
    levels: list[ScenarioLevel] = []
    for key, value in metrics_json.items():
        match = _LEVEL_KEY.match(str(key))
        if match and isinstance(value, dict):
            levels.append(ScenarioLevel(concurrency=int(match.group(1)), metrics=dict(value),
                                        error=str(value.get("error") or "")))
    levels.sort(key=lambda lv: lv.concurrency)
    return levels


def _levels_from_flat(metrics: dict[str, Any], key: str) -> list[ScenarioLevel]:
    """The per-concurrency levels of one scenario instance, rebuilt from the flat
    harvested metrics (`<key>.c<N>.<metric>`) when the run's raw LLMBench payload
    does not carry that instance — a row completed from another run's sweep, or
    a raw payload that was not kept. The harvest is what the board ranks on."""
    grouped: dict[int, dict[str, Any]] = {}
    prefix = f"{key}."
    for k, v in metrics.items():
        if not k.startswith(prefix):
            continue
        rest = k[len(prefix):]
        level, _, metric = rest.partition(".")
        match = _LEVEL_KEY.match(level)
        if match and metric and v is not None:
            grouped.setdefault(int(match.group(1)), {})[metric] = v
    return [ScenarioLevel(concurrency=c, metrics=m, error=str(m.get("error") or ""))
            for c, m in sorted(grouped.items())]


def _scalars(metrics_json: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v for k, v in metrics_json.items() if not isinstance(v, dict | list) and v is not None
    }


def _gate(b: RunBundle) -> Gate | None:
    """The SLO a run's levels are judged against: a plugin's, else the
    campaign objective's."""
    if b.overlay is not None and b.overlay.gate is not None:
        return b.overlay.gate
    if b.campaign is None:
        return None
    return Gate.from_objective(staging.objective(b.campaign, staging.stage_of(b.candidate)))


def ranking_objective_of(b: RunBundle) -> dict:
    if b.overlay is not None and b.overlay.ranking_metric:
        objective = b.overlay.platform.objective if b.overlay.platform is not None else {}
        track = b.overlay.origin.get("track_evaluation") or {}
        objective = {**objective, **{k: track[k] for k in ("direction", "unit") if track.get(k)}}
        return {**objective, "target_metric": b.overlay.ranking_metric}
    if b.campaign is not None:
        return staging.objective(b.campaign, staging.stage_of(b.candidate))
    if b.job_launch is not None:
        evaluation = (b.run.job.benchmark_pin or {}).get("evaluation") or {}
        objective = (b.workspace_decision or evaluation).get("objective") or {}
        if metric := objective.get("metric"):
            key = ref_key(metric)
            explicit = objective.get("unit") or (b.workspace_decision or {}).get("unit")
            unit = objective_unit(key, explicit, evaluation.get("metric_rules"))
            return {"target_metric": key, "direction": objective.get("direction"),
                    **({"unit": unit} if unit else {})}
    return {}


def _floor_rules(objective: dict | None):
    """Keep the position of each floor in the result's stored constraint vector."""
    for index, rule in enumerate(redlines(objective)):
        if not isinstance(rule, dict) or rule.get("op") not in (">=", ">"):
            continue
        metric = str(rule.get("metric") or "")
        leaf = metric.rsplit(".", 1)[-1]
        if metric and not leaf.startswith("ttft_") and leaf != "request_output_tps":
            yield index, rule


def _quality_floors(objective: dict | None) -> dict[str, float]:
    return {rule["metric"]: value for _, rule in _floor_rules(objective)
            if not rule.get("relative_to") and (value := _number(rule.get("value"))) is not None}


def _floor_verdicts(b: RunBundle, reader: Reader) -> list[VerdictOut]:
    objective = staging.objective(b.campaign, staging.stage_of(b.candidate)) if b.campaign else {}
    overlay = b.overlay.quality_floors if b.overlay is not None else None
    slacks = (b.result.constraints or []) if b.result is not None else []
    rules = list(_floor_rules(objective))
    if overlay is not None:
        rules = [(i, r) for i, r in rules if r.get("relative_to") and r["metric"] not in overlay]
        rules.extend((-1, {"metric": k, "op": ">=", "value": v}) for k, v in overlay.items())

    out = []
    for index, rule in rules:
        ref = rule["metric"]
        actual = _number(reader.get(ref))
        if rule.get("relative_to"):
            # The signed slack is the resolved minimum minus the observed value.
            slack = _number(slacks[index]) if index < len(slacks) else None
            limit = actual + slack if actual is not None and slack is not None else None
            ok = slack is not None and (slack < 0 if rule["op"] == ">" else slack <= 0)
        else:
            limit = _number(rule.get("value"))
            ok = None
            if actual is not None and limit is not None:
                ok = actual > limit if rule["op"] == ">" else actual >= limit
        module, _, metric = ref.replace("/", ".", 1).partition(".")
        if not metric:
            scenario = reader.scenario_for(ref)
            module, metric = (scenario.key if scenario else ""), ref
        out.append(VerdictOut(module=module, metric=metric, role="quality_floor",
                              min=limit, actual=actual, ok=ok))
    return out


def _measures(b: RunBundle, metrics: dict[str, Any], reports: list[dict]) -> list[ScenarioMeasures]:
    from app.measures import measures_of, scenarios_out

    try:
        cards = cards_of(b) or None
    except Exception:
        cards = None
    try:
        return [ScenarioMeasures(**s) for s in scenarios_out(measures_of(metrics, reports, cards))]
    except Exception:
        logger.exception("run %s: results not readable as measures", b.run.id)
        return []


def results_part(b: RunBundle) -> ResultsPart:
    status = results_status(b)
    links = links_for(b.run.id)
    # The raw result's metrics, and what a plugin harvested on top: it can
    # carry more than the raw payload (a scenario completed from another run).
    metrics: dict[str, Any] = {
        **((b.result.metrics if b.result is not None else None) or {}),
        **(b.overlay.metrics if b.overlay is not None else {}),
    }
    reports = frozen_reports(b)
    floors = dict(b.overlay.quality_floors or {}) if b.overlay else {}
    pin = (getattr(getattr(b.run, "job", None), "benchmark_pin", None) or {}).get(
        "evaluation"
    ) or {}
    if b.overlay is None:
        floors = {
            q["task"]: q["floor"] for q in pin.get("quality", []) if q.get("floor") is not None
        }
    rules = b.overlay.metric_rules if b.overlay else pin.get("metric_rules")
    objective = ranking_objective_of(b)
    ranking_metric = target_metric(objective) if b.campaign is not None or objective else ""
    if not ranking_metric and pin:
        ranking_metric = ref_key((pin.get("objective") or {}).get("metric") or "")
    auto_modules = {
        key for r in reports if (key := r.get("module") or r.get("module_name"))
        and legacy_auto(r.get("params") or {}, metrics, key + ".")
    }
    # Existing report documents are served from their snapshots. Only a newly
    # generated comparison reads live evidence and the current evaluation.
    current = bool(b.workspace_decision or auto_modules) or any(
        r.get("measurement") is not None for r in reports
    )
    cards = cards_of(b)
    decision = (b.overlay.evaluation if b.overlay else b.workspace_decision) or evaluate_track(
        metrics, reports, cards, ranking_metric, floors, rules,
        redlines=(pin.get("redlines") or ()) if b.overlay is None else (),
    )
    # Legacy grids can carry separate campaign feasibility constraints. Keep
    # those constraints, but never quote an objective from a different level.
    judged_grid = any(key.split("#")[0] == SWEEP for key in decision["rejected"])
    metrics = decision["metrics"]
    # Legacy flat fields may mention other modules. Only the report instances
    # declared by the run or its overlay can influence a published route.
    reports = decision["reports"][: len(reports)]
    raw_runs = _raw_runs(b)
    gate = _gate(b)
    pct = (gate.ttft_percentile if gate else "") or "p50"
    summaries = {s["key"]: s for s in scenarios_of(metrics, reports, pct)}

    scenarios: list[ScenarioOut] = []
    quality: list[QualityOut] = []
    modules: list[ModuleStatusOut] = []
    verdicts: list[VerdictOut] = []
    for report in reports:
        key = str(report.get("module") or report.get("module_name") or "")
        params = dict(report.get("params") or {})
        raw_run = raw_runs.get(key) or {}
        metrics_json = raw_run.get("metrics_json") if isinstance(raw_run, dict) else None
        metrics_json = metrics_json if isinstance(metrics_json, dict) else {}
        if report.get("measurement") is not None:
            metrics_json = {}
        modules.append(
            ModuleStatusOut(
                key=key,
                module_name=str(report.get("module_name") or key.split("#")[0]),
                status=str(report.get("status") or ""),
                passed=report.get("passed") if isinstance(report.get("passed"), bool) else None,
                score=_number(report.get("score")),
                error=_first_line(report.get("error")),
            )
        )
        for bound in report.get("bounds") or []:
            if not isinstance(bound, dict):
                continue
            verdicts.append(
                VerdictOut(
                    module=key,
                    metric=str(bound.get("metric") or ""),
                    role=str(bound.get("role") or "redline"),
                    min=_number(bound.get("min")),
                    max=_number(bound.get("max")),
                    actual=_number(bound.get("actual")),
                    ok=bound.get("ok") if isinstance(bound.get("ok"), bool) else None,
                )
            )
        if is_scenario(report):
            summary = dict(summaries.get(key) or {})
            for drop in ("key", "kind", "label", "input_tokens", "output_tokens"):
                summary.pop(drop, None)
            chosen = decision["selected"].get(key)
            if chosen:
                summary["selected_point_id"] = chosen["point_id"]
            if key in auto_modules:
                summary["search_mode"] = "auto"
            if key in decision["failures"]:
                summary["selection_status"] = decision["status"]
            # When a judgement was attempted, even an empty projection is authoritative.
            module_scalars = {k[len(key) + 1:]: v for k, v in metrics.items()
                              if k.startswith(key + ".") and k.count(".") == 1}
            if key not in decision["rejected"] and report.get("measurement") is None:
                for name, value in _scalars(metrics_json).items():
                    if name not in ("cached_tpm", "uncached_tpm"):
                        module_scalars.setdefault(name, value)
            scenarios.append(
                ScenarioOut(
                    key=key,
                    kind="bfcl" if is_bfcl(report) else "replay" if is_replay(report) else "sweep",
                    label=scenario_label(report),
                    input_tokens=_as_int(params.get("input_tokens")),
                    output_tokens=_as_int(params.get("output_tokens")),
                    summary=summary,
                    metrics=module_scalars,
                    levels=(
                        _levels_from_flat(metrics, key)
                        if report.get("measurement")
                        else _levels(metrics_json) or _levels_from_flat(metrics, key)
                    ),
                )
            )
            if is_bfcl(report) and scenarios[-1].levels:
                rejected = {p["level"] for p in decision["rejected"].get(key,[])}
                for level in scenarios[-1].levels:
                    level.metrics["eligible"] = int(
                        bool(chosen) and level.concurrency not in rejected
                    )
                scenarios[-1].summary["case_concurrency"] = (
                    chosen["concurrency"] if chosen else None
                )
            scenarios[-1].best_level = best_level_of(
                scenarios[-1], cards=cards, ttft_percentile=pct,
            )
        if not is_scenario(report) or is_bfcl(report):
            scores = {
                k: float(v)
                for k, v in ({
                    k.split(".", 1)[1]: v for k, v in metrics.items()
                    if k.startswith(f"{key}.") and k.count(".") == 1
                } if is_bfcl(report) else (_scalars(metrics_json) or {
                    k.split(".", 1)[1]: v for k, v in metrics.items()
                    if k.startswith(f"{key}.") and k.count(".") == 1
                })).items()
                if _number(v) is not None
                and (not is_bfcl(report) or k == "accuracy" or k.startswith("accuracy_"))
            }
            quality.append(
                QualityOut(
                    key=key,
                    module_name=str(report.get("module_name") or key.split("#")[0]),
                    scores=scores,
                    passed=report.get("passed") if isinstance(report.get("passed"), bool) else None,
                    error=_first_line(report.get("error")),
                )
            )

    reader = Reader(metrics, reports, cards)
    verdicts.extend(_floor_verdicts(b, reader))

    first = scenarios[0] if scenarios else None
    ranking_value = _number(reader.get(ranking_metric)) if ranking_metric else None
    if ranking_value is None and not scenarios:
        # Older measurements may have the literal target key but no module report.
        ranking_value = _number(metrics.get(ranking_metric))
    if current or judged_grid:
        ranking_value = _number(decision["value"])
    elif b.overlay is not None and b.overlay.ranking_value is not None:
        ranking_value = b.overlay.ranking_value
    headline = ResultsHeadline(
        ranking_metric=ranking_metric,
        ranking_value=ranking_value,
        total_tpm_card_norm=_number(first.summary.get("tpm_card_norm")) if first else None,
        output_tpm_card_norm=_number(first.summary.get("output_tpm_card_norm")) if first else None,
        peak_concurrency=_number(metrics.get(f"{first.key}.peak_concurrency")) if first else None,
        reported_concurrency=_number(first.summary.get("concurrency")) if first else None,
        meets_gate=first.summary.get("meets_gate") if first else None,
        quality={f"{q.key}.{k}": v for q in quality for k, v in q.scores.items()},
    )

    failure = None
    if status == "failed":
        failure = FailureOut(
            failure_class=b.run.failure_class or "",
            error=_first_line(b.run.error) or "no benchmark result was recorded for this run",
            run_status=b.run.status,
            log=links["log"],
        )
    result = b.result
    kept = dict(b.overlay.verdict if b.overlay is not None else {})
    scan_overlay = b.overlay is not None and any(s.kind == "bfcl" and s.levels for s in scenarios)
    if current or (judged_grid and decision["status"] != "qualified"):
        passed = feasible = decision["status"] == "qualified"
    elif scan_overlay:
        passed = kept.get("passed", result.passed if result else None)
        feasible = kept.get("feasible", result.feasible if result else None)
    else:
        passed = result.passed if result else kept.get("passed")
        feasible = bool(result.feasible) if result else kept.get("feasible")
    objective_value = headline.ranking_value
    if not (current or judged_grid or scan_overlay):
        objective_value = (result.objective_value if result and result.objective_value is not None
                           else kept.get("objective_value"))
    # A plugin can attach additional diagnostics to a native run without
    # replacing its evidence. These fields are display-only, after judgement.
    display = metrics
    if b.overlay and not b.overlay.module_reports and not current and not decision["failures"]:
        display = {**b.overlay.metrics, **metrics}
    return ResultsPart(
        run_id=b.run.id,
        status=status,  # type: ignore[arg-type]
        passed=passed,
        feasible=feasible,
        score=result.score if result is not None else kept.get("score"),
        objective_value=objective_value,
        headline=headline,
        scenarios=scenarios,
        measures=_measures(b, metrics, reports),
        quality=quality,
        verdicts=verdicts,
        modules=modules,
        metrics=display,
        failure=failure,
        links={"raw": links["raw"], "log": links["log"]},
    )
