"""Facts for the agent to steer by: how noisy the measurement is, which
directions of change the search has measured, and the figures beside each
score. References, never verdicts: nothing here calls a result "within
noise" or "no effect", and nothing is hidden because of them.

Ported from TuningAgent's control plane (exploration and reference figures),
with the same names and the same rules, so a recorded decision reads the same
facts from either source.

- `range within this run`: the benchmark's own requests resampled (LLMBench
  reports it). How much the score depends on which requests and response
  lengths happened; misses whatever moves a whole run.
- `spread between runs of this config`: how far runs of the same config,
  measured the same way, landed apart. Exists once a config has run twice.
- `score at recorded output lengths`: a second score, not a noise figure; a
  replay's throughput rescaled to the lengths production answered with.
- Directions: families of engine flags (sglang and vllm spellings). A flag
  belongs to the first direction whose pattern matches it, so the order
  matters. An image's flags the rules do not know are classified once per
  image by the agent (it reads each flag's help) and kept with the image's
  vocabulary, so no flag is silently left out.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import as_utc, now
from app.control.recipe.model import Recipe
from app.db.models import (
    ConfigRecord,
    EngineVocabulary,
    Job,
    JobMode,
    JobStatus,
    Result,
    Workspace,
    WorkspaceResult,
)
from app.evaluation.measurement_comparison import (
    MeasurementEvidence,
    compare_measurements,
    protocol_differences,
)
from app.evaluation.track_metrics import comparison

NOT_TUNING = "not tuning"
UNCLASSIFIED = "unclassified"

_RULES: list[tuple[str, str]] = [
    # Clearly not performance: serving plumbing, logging, adapters, inputs.
    (NOT_TUNING, r"^(host|port|api_key|admin_api_key|served_model_name|model|model_path|tokenizer_path|tokenizer_mode|revision|code_revision|trust_remote_code|download_dir|load_format|config_format|seed|random_seed|chat_template|completion_template|hf_chat_template_name|file_storage_path|weight_version|device|base_gpu_id|gpu_id_step|node_rank|nnodes_rank|dist_init_addr|dist_timeout|master_addr|master_port|tool_server|tool_call_parser|reasoning_parser|watchdog_timeout|soft_watchdog_timeout|crash_dump_folder|numa_node|gc_threshold|fastapi_root_path|uvicorn_access_log_exclude_prefixes)$|^(log_|ssl_|grpc_|otlp_|lora_|enable_lora|max_lora|max_loras|max_loaded_loras|debug_|trace_|enable_trace|kv_events|export_metrics|bucket_|mm_|limit_mm|enable_mm|media_|allowed_media|allowed_local_media|video_|hf_|sidecar|smg_|decoupled_spec_|kv_canary|disaggregation_|encoder_|remote_instance_|checkpoint_engine|modelexpress|weight_loader|weight_cache|custom_weight|delete_ckpt|decrypted_|dllm_|asr_|forward_pass_metrics|structured_outputs|watermark|pooler|profiler|logging|show_hidden|collect_detailed|enable_layerwise_nvtx|ray_workers|worker_cls|worker_extension|io_processor|logits_processors|reasoning_|override_generation|generation_config|model_loader|model_impl|model_class|model_config|json_model_override|tokens_only|shutdown_timeout|fault_tolerance|use_tqdm|pt_load|ignore_patterns|safetensors_|enable_sleep|sleep_)|(_metrics|_metrics_.*|_stats|_logging|_log_level|_parser|_template)$|metrics$|enable_metrics|enable_cache_report|stream_response_default_include_usage|enable_return_|return_hidden|enable_request_time|decode_log_interval|show_time_cost|enable_memory_saver|enable_weights_cpu_backup|enable_custom_logit_processor|enable_deterministic|enable_streaming_session|incremental_streaming_output|stream_output|skip_server_warmup|warmups|enable_http2|http2_|enable_multimodal|is_embedding|enable_tower_connector|default_mm|fully_sharded_loras|specialize_active_lora|experts_shared_outer_loras|lora$"),  # noqa: E501
    ("communication", r"^env\.(deepep_)?hccl_"),
    ("memory and KV cache", r"^env\.pytorch_npu_alloc_conf$"),
    ("kernels and backends", r"mlapo|fia_nz|npu_use_multi_stream"),
    ("speculative decoding", r"^speculative|^num_speculative|eagle|^spec_|draft|^ngram|replayssm_spec"),  # noqa: E501
    ("kernels and backends", r"_backend$|^backend$|attention_backend"),
    ("MoE experts", r"eplb|expert_location|expert_placement|redundant_expert|ep_dispatch|expert_distribution|shared_experts?_fusion|moe_runner|moe_a2a|deepep|ep_num|elastic_ep|expert_backup|balancedness|^num_experts|^kt_|enable_moe|fuseep|max_ep_size|ep_join"),  # noqa: E501
    ("communication", r"all_?reduce|symm_mem|nccl|nvls|mscclpp|batch_overlap|^tbo_|^enable_dbo|^dbo_|ubatch|^enable_pdmux|all_to_all|p2p|custom_ar|^enable_cp_decode"),  # noqa: E501
    ("precision", r"quant|^dtype$|kv_cache_dtype|fp4|int4|int8|fp8_scale|fp32|tf32|modelopt|^env\..*(quant|fp8|fp4|int4|int8|precision|_dtype)"),  # noqa: E501
    ("parallel layout", r"^(tp|dp|pp|ep|cp|dcp)(_size)?$|tensor_parallel|data_parallel|pipeline_parallel|expert_parallel|context_parallel|dp_attention|dense_tp|dp_lm_head|tp_lm_head|^nnodes$|^enable_ep|attn_cp|_cp_size|^cp_|dcp_|pp_|moe_dp|dwdp|attn_tp|dense_mlp|layernorm_sp|load_balance|^enable_hc_sp|batch_sharded|dp_sync|enable_dp_|^sm_group|data_parallel"),  # noqa: E501
    ("batching and scheduling", r"max_running_requests|schedul|max_num_seqs|max_num_batched_tokens|continuous_decode|max_queued|max_num_queued|max_num_active|stream_interval|priority|retraction|batch_notify|min_free_slots|num_reserved_decode"),  # noqa: E501
    ("prefill and chunking", r"chunk|prefill"),
    ("CUDA graphs and compilation", r"cuda_?graph|torch_compile|compilation|enforce_eager|piecewise|optimization_level|^compile"),  # noqa: E501
    ("memory and KV cache", r"mem_fraction|gpu_memory_utilization|page_size|block_size|max_total_tokens|radix|prefix_cach|prefix_match|hicache|hierarchical|hisparse|kv_cache|mamba|^swa_|offload|lmcache|flexkv|max_model_len|context_length|num_gpu_blocks|kv_layout|page_major|unified_memory|cumem|sliding_window|cascade_attn|kv_transfer|replayssm|mem_|memory"),  # noqa: E501
    ("kernels and backends", r"flashinfer|triton|cutlass|deep_?gemm|fused|fusion|kernel|^enable_fa|attention|^moe_|_attn_|jit"),  # noqa: E501
    ("host side", r"tokenizer|api_server_count|^api_process|renderer_num_workers|^env\.(omp|mkl|tokenizers)|numa_bind|cpu_offload_threads"),  # noqa: E501
]
RULES = [(name, re.compile(pattern)) for name, pattern in _RULES]

# The directions a search can go in, before the image's own list says which
# it has flags for.
DIRECTION_NAMES = (
    "precision", "parallel layout", "MoE experts", "batching and scheduling",
    "prefill and chunking", "memory and KV cache", "CUDA graphs and compilation",
    "kernels and backends", "communication", "host side", "speculative decoding",
)
_ALWAYS = tuple(d for d in DIRECTION_NAMES if d != "precision")
ENGINE_VERSION = "engine version"
FILES = "files in the engine"
OTHER = "other"
# A config's mean is settled to about cv/sqrt(n): past this many runs one
# more barely moves it.
SETTLED_RUNS = 5

REFERENCE_NOTE = ("Reference values, not verdicts: weigh them with the mechanism, the "
                  "engine's own numbers and repeats.")
RANGE_COVERS = (
    "this run's requests resampled with replacement: the 5th to 95th percentile of the "
    "throughput, as a change against this run's. It shows how much the score depends on "
    "which requests and response lengths happened; it misses what moves a whole run "
    "(placement, clocks, warm-up, neighbours), so it reads smaller than the spread between runs")
SPREAD_COVERS = (
    "runs of the same config measured by the same benchmark, on any launch of it: lowest to "
    "highest as a share of their mean, and the mean with its CV (standard deviation over the "
    "mean). Judge a config by its mean, and a new one against that mean, never against the "
    "best run: with many runs the best is luck")
RECORDED_COVERS = (
    "the score with each response at the length production answered with: each request's "
    "time modelled as its time to first token plus its time per output token times its "
    "length. A second score, not a noise figure")


def normal_flag(flag: str) -> str:
    out = re.sub(r"^--?", "", flag).replace("-", "_")
    out = re.sub(r"^env\.", "env.", out, flags=re.IGNORECASE)
    return out.lower()


def rule_direction(flag: str) -> str:
    """A flag's direction by the rules alone: a direction, NOT_TUNING, or
    UNCLASSIFIED when no rule knows it."""
    f = normal_flag(flag)
    return next((name for name, pattern in RULES if pattern.search(f)), UNCLASSIFIED)


def direction_of(flag: str, known: dict[str, str] | None = None) -> str:
    """What the image's classification says (the agent's answer for flags the
    rules did not know), else the rules."""
    f = normal_flag(flag)
    return (known or {}).get(f) or rule_direction(f)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def config_levers(config: ConfigRecord) -> dict[str, Any]:
    """What a config sets: its engine flags, and its environment as env.*."""
    recipe = Recipe.model_validate(config.recipe or {})
    out: dict[str, Any] = {normal_flag(k): v for k, v in recipe.flags().items()}
    out.update({f"env.{k}": v for k, v in recipe.env().items()})
    return out


def image_of(config: ConfigRecord) -> str:
    return Recipe.model_validate(config.recipe or {}).image


# -- one run's own figures ------------------------------------------------------------


def _pick(metrics: dict[str, Any], name: str) -> float | None:
    value = metrics.get(name)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    for key, value in metrics.items():
        if key.endswith(f".{name}") and isinstance(value, (int, float)) and (
            not isinstance(value, bool)
        ):
            return float(value)
    return None


def run_figures(metrics: dict[str, Any]) -> dict[str, Any]:
    """What a finished benchmark reported about itself."""
    low = _pick(metrics, "throughput_resample_p05_change_pct")
    high = _pick(metrics, "throughput_resample_p95_change_pct")
    factor = _pick(metrics, "recorded_length_score_factor")
    out: dict[str, Any] = {}
    if low is not None and high is not None:
        out["range_within_run"] = {"low_pct": low, "high_pct": high,
                                   "requests": _pick(metrics, "throughput_resample_requests")}
    if factor is not None:
        out["recorded_length"] = {"factor": factor,
                                  "requests": _pick(metrics, "recorded_length_requests")}
    if _pick(metrics, "fixed_output_lengths") == 1:
        out["fixed_output_lengths"] = True
        out["output_length_match_rate"] = _pick(metrics, "output_length_match_rate")
    return out


# -- the workspace's measurements ------------------------------------------------------


@dataclass
class Measured:
    job: Job
    result: Result
    value: float | None  # the objective's value
    engine: int | None  # the launch it ran on (a job's own run, or its deployment)
    evidence: MeasurementEvidence
    qualified: bool
    metrics: dict


def measurements(session: Session, ws: Workspace) -> list[Measured]:
    """The workspace's clean measurements, oldest first: jobs and benchmarks
    of deployments that ran to the end; not final checks."""
    from app.workspaces import core  # the results' own reading of a job

    if ws.target_id is None:  # A Setup draft has no objective or jobs yet.
        return []
    doc = core.target_document(session, ws)
    metric = doc["objective"]["metric"]
    out = []
    for job in session.scalars(select(Job).where(
        Job.workspace_id == ws.id, Job.mode != JobMode.DEPLOY.value, Job.final.is_(False),
        Job.status == JobStatus.DONE.value,
    ).order_by(Job.id)):
        result = core._measured(session, job)
        if result is None:
            continue
        reader = core._reader(job, result)
        verdict = core._judgement(doc, job, result, reader=reader)
        out.append(Measured(
            job, result, verdict["value"], job.deployment_id or job.id,
            core._evidence(job, result, reader, verdict, metric),
            verdict["status"] == "qualified", verdict["metrics"],
        ))
    return out


def _cv(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    mean = statistics.fmean(values)
    return statistics.stdev(values) / abs(mean) if mean else None


def _r(x: float | None, places: int = 2) -> float | None:
    return None if x is None else round(x, places)


def reference(session: Session, ws: Workspace, job: Job,
              known: list[Measured] | None = None) -> dict[str, Any] | None:
    """The figures beside one finished measurement's score (`for_reference`)."""
    rows = measurements(session, ws) if known is None else known
    mine = next((m for m in rows if m.job.id == job.id), None)
    if mine is None:
        return None
    from app.workspaces import core

    doc = core.target_document(session, ws)
    figures = run_figures(mine.result.metrics or {})
    out: dict[str, Any] = {"note": REFERENCE_NOTE}
    span = figures.get("range_within_run")
    out["range within this run"] = (
        {**span, "covers": RANGE_COVERS} if span else
        {"note": "not reported by this benchmark (a replay reports it)"})
    same = [m for m in rows if m.job.config_id == job.config_id and m.value is not None
            and not protocol_differences(mine.evidence, m.evidence)]
    if len(same) >= 2:
        values = [m.value for m in same]
        mean = statistics.fmean(values)
        out["spread between runs of this config"] = {
            "runs": len(values), "launches": len({m.engine for m in same}),
            "jobs": [str(m.job.id) for m in same],
            "values": values if len(values) <= 20 else None,
            "mean": round(mean, 2), "cv_pct": _r(100 * (_cv(values) or 0), 1),
            "lowest": min(values), "highest": max(values),
            "spread_pct": _r(100 * (max(values) - min(values)) / abs(mean)) if mean else None,
            "covers": SPREAD_COVERS,
        }
    else:
        out["spread between runs of this config"] = {
            "runs": len(same),
            "note": "shown once this config has been measured this way twice (measure it "
                    "again, or deploy it again)"}
    factor = (figures.get("recorded_length") or {}).get("factor")
    objective = doc["objective"]
    throughput = objective["direction"] == "maximize" and re.search(
        r"tpm|tps|throughput|tokens_per", objective["metric"], re.IGNORECASE)
    if factor is not None and mine.value is not None and throughput:
        out["score at recorded output lengths"] = {
            "value": round(mine.value * factor, 2), "factor": factor,
            "requests": figures["recorded_length"].get("requests"), "covers": RECORDED_COVERS}
    if figures.get("fixed_output_lengths"):
        out["fixed output lengths"] = {
            "on": True, "output_length_match_rate": figures.get("output_length_match_rate")}
    return out


# -- noise ----------------------------------------------------------------------------


def noise(session: Session, ws: Workspace) -> dict[str, Any]:
    """How far runs of one config land apart in this workspace, config by
    config, and typically; and the start's own figures."""
    rows = measurements(session, ws)
    by_config: dict[int, list[Measured]] = {}
    for m in rows:
        if m.value is not None:
            by_config.setdefault(m.job.config_id, []).append(m)
    configs = []
    for config_id, ms in by_config.items():
        values = [m.value for m in ms]
        cv = _cv(values)
        configs.append({"config": str(config_id), "runs": len(values),
                        "launches": len({m.engine for m in ms}),
                        "mean": round(statistics.fmean(values), 2),
                        "cv": _r(cv, 4), "lowest": min(values), "highest": max(values)})
    cvs = [c["cv"] for c in configs if c["cv"] is not None]
    start_id = int(ws.search["start"])
    start = next((c for c in configs if c["config"] == str(start_id)), None)
    ranges = [run_figures(m.result.metrics or {}).get("range_within_run")
              for m in by_config.get(start_id, [])]
    ranges = [r for r in ranges if r]
    return {
        "start": {"config": str(start_id), "runs": start["runs"] if start else 0,
                  "cv": start["cv"] if start else None,
                  "range_within_run": ranges[-1] if ranges else None},
        # The median of the configs measured at least twice: one unlucky
        # config does not set the workspace's figure.
        "between_runs_cv": _r(statistics.median(cvs), 4) if cvs else None,
        "configs_measured_twice": len(cvs),
        "configs": sorted(configs, key=lambda c: -c["runs"]),
        "note": REFERENCE_NOTE,
    }


# -- directions -------------------------------------------------------------------------


def vocabulary(session: Session, image: str) -> EngineVocabulary | None:
    return session.scalars(
        select(EngineVocabulary).where(EngineVocabulary.image == image)
        .order_by(EngineVocabulary.id.desc()).limit(1)
    ).first()


def image_flags(row: EngineVocabulary | None) -> dict[str, str] | None:
    """The image's flags, each with its direction: the agent's answers for
    the ones the rules did not know, else the rules. None when the image's
    list was never read."""
    if row is None or row.status == "failed":
        return None
    known = {normal_flag(k): v for k, v in (row.directions or {}).items()}
    out = {}
    for entry in row.entries or []:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not name:
            continue
        kind = entry.get("kind", "flag")
        flag = normal_flag(name if kind != "env" else f"env.{name}")
        out[flag] = direction_of(flag, known)
    return out


def save_directions(session: Session, image: str, answers: dict[str, str],
                    ws: Workspace | None = None) -> int:
    """Keep the agent's classification of an image's flags. Only flags the
    image has, and only into a known direction (or NOT_TUNING)."""
    from app.workspaces import engines

    row = engines.scoped_row(session, ws, image) if ws else vocabulary(session, image)
    if row is None:
        raise ValueError(f"no vocabulary for image {image!r}: it has not been read yet")
    allowed = {*DIRECTION_NAMES, NOT_TUNING}
    flags = set(image_flags(row) or {})
    bad = [f for f, d in answers.items() if d not in allowed or normal_flag(f) not in flags]
    if bad:
        raise ValueError(f"not flags of the image, or not a direction: {', '.join(bad[:10])}; "
                         f"directions are: {', '.join(sorted(allowed))}")
    row.directions = {**(row.directions or {}),
                      **{normal_flag(f): d for f, d in answers.items()}}
    return len(answers)


def _gains(session: Session, ws: Workspace) -> dict[int, float | None]:
    from app.workspaces import core

    main = core.search_datasets(ws)[0]
    return {int(r["config"]["id"]): (r.get("objective") or {}).get("gain")
            for r in core.results(session, ws) if r["dataset"] == main}


def directions(session: Session, ws: Workspace, image: str | None = None,
               moment: datetime | None = None) -> dict[str, Any]:
    """Which directions of change the measured configs touched, with how many
    configs and runs, the best gain in each, and the image's flags in each."""
    from app.workspaces import core

    moment = moment or now()
    rows = [m for m in measurements(session, ws) if m.value is not None]
    start = session.get(ConfigRecord, int(ws.search["start"]))
    base_image = image_of(start)
    image = image or base_image
    from app.workspaces import engines

    hw = engines.hardware(session, ws)
    from app.control.engines import vocabulary as vocab

    row = engines.scoped_row(session, ws, image)
    flags = image_flags(row)
    if row and flags and hw["card_type"]:
        visible = vocab.annotate(vocab.from_row(row), hw["card_type"])
        keys = {normal_flag(("env." if e["kind"] == "env" else "") + e["name"])
                for e in visible}
        flags = {key: d for key, d in flags.items() if key in keys}
    known = {f: d for f, d in (flags or {}).items()}
    levers = ws.search.get("levers") or {}
    precision_allowed = bool((levers.get("precision") or {}).get("allowed"))
    files_allowed = bool((levers.get("files") or {}).get("allowed"))
    images = core.target_document(session, ws).get("images") or []
    gains = _gains(session, ws)

    configs: dict[int, ConfigRecord] = {}
    runs: dict[int, int] = {}
    for m in rows:
        configs[m.job.config_id] = m.job.config
        runs[m.job.config_id] = runs.get(m.job.config_id, 0) + 1
    start_levers = config_levers(start)
    groups: dict[str, dict[str, Any]] = {}
    tried: set[str] = set()

    def add(name: str, config_id: int) -> None:
        g = groups.setdefault(name, {"configs": set(), "runs": 0, "best_gain": None})
        if config_id in g["configs"]:
            return
        g["configs"].add(config_id)
        g["runs"] += runs[config_id]
        gain = gains.get(config_id)
        if gain is not None and (g["best_gain"] is None or gain > g["best_gain"]):
            g["best_gain"] = gain

    for config_id, config in configs.items():
        if config_id == start.id:
            continue
        set_here = config_levers(config)
        changed = [f for f, v in set_here.items()
                   if canonical(start_levers.get(f)) != canonical(v)]
        changed += [f for f in start_levers if f not in set_here]
        for flag in changed:
            d = direction_of(flag, known)
            add(OTHER if d in (NOT_TUNING, UNCLASSIFIED) else d, config_id)
            tried.add(normal_flag(flag))
        if image_of(config) != base_image:
            add(ENGINE_VERSION, config_id)
        if canonical(config.files or {}) != canonical(start.files or {}):
            add(FILES, config_id)

    in_image: dict[str, list[str]] = {}
    for flag, d in (flags or {}).items():
        in_image.setdefault(d, []).append(flag)

    def has(d: str) -> bool:
        return flags is None or bool(in_image.get(d))

    wanted = [d for d in _ALWAYS if has(d)]
    if precision_allowed and has("precision"):
        wanted.append("precision")
    if len(images) > 1:
        wanted.append(ENGINE_VERSION)
    if files_allowed:
        wanted.append(FILES)
    names = list(dict.fromkeys([*groups, *wanted]))
    out_groups = []
    for name in names:
        g = groups.get(name)
        image_list = sorted(in_image.get(name, []))
        out_groups.append({
            "name": name,
            "display_name": ("NPU graphs and compilation" if hw["vendor"] == "ascend"
                             and name == "CUDA graphs and compilation" else name),
            "flags": image_list,
            "tried": g is not None,
            "configs": len(g["configs"]) if g else 0,
            "runs": g["runs"] if g else 0,
            "best_gain": g["best_gain"] if g else None,
            **({"flags_tried": sum(1 for f in image_list if f in tried)} if flags is not None
               else {}),
        })
    out_groups.sort(key=lambda g: (-g["configs"], names.index(g["name"])))
    untried = [w for w in wanted if w not in groups]
    unclassified = in_image.get(UNCLASSIFIED, [])

    best = None
    declared = session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id, WorkspaceResult.declared.in_(["best", "final"]),
    ).order_by(WorkspaceResult.declared_at.desc())).first()
    if declared is not None and declared.declared_at is not None:
        values = [m.value for m in rows if m.job.config_id == declared.config_id]
        at = as_utc(declared.declared_at)
        if values:
            cv = _cv(values)
            best = {"config": str(declared.config_id), "config_runs": len(values),
                    "mean": statistics.fmean(values), "cv_pct": _r(100 * cv, 1) if cv else None,
                    "set_at": at.isoformat(),
                    "hours_ago": round((moment - at).total_seconds() / 3600, 1),
                    "runs_since": sum(1 for m in rows if m.result.created_at is not None
                                      and as_utc(m.result.created_at) > at)}
    return {
        "image": image,
        "groups": out_groups,
        "untried": untried,
        "unclassified": len(unclassified),
        "unclassified_flags": sorted(unclassified),
        "best": best,
        "lines": _lines(out_groups, untried, unclassified, best, configs, runs, flags is not None,
                        in_image),
    }


def _fmt(x: float) -> str:
    return f"{round(x):,}"


def _lines(groups, untried, unclassified, best, configs, runs, with_image, in_image) -> list[str]:
    lines = []
    measured = [g for g in groups if g["tried"]]
    if measured or configs:
        def count(name: str) -> str:
            f = in_image.get(name)
            return f" ({len(f)} flag{'' if len(f) == 1 else 's'})" if f else ""

        text = ", ".join(
            f"{g['name']} {g['configs']}"
            + (f" ({g['flags_tried']}/{len(g['flags'])} flags)" if "flags_tried" in g else "")
            for g in measured) or "none beyond the start"
        line = (f"Directions measured (configs with a measurement"
                f"{'; flags set of the image' + chr(39) + 's flags' if with_image else ''}): "
                f"{text}.")
        if untried:
            line += f" Not tried yet: {', '.join(u + count(u) for u in untried)}."
        lines.append(line)
    if unclassified:
        n = len(unclassified)
        lines.append(f"{n} of the image's flags {'is' if n == 1 else 'are'} in no direction yet: "
                     "classify them (PUT insights/directions).")
    if best:
        lines.append(
            f"Best so far set {best['hours_ago']} h ago, {best['runs_since']} measurement(s) "
            f"since; its config: {best['config_runs']} run(s), mean {_fmt(best['mean'])}"
            + (f", spread {best['cv_pct']}% CV" if best["cv_pct"] is not None else "") + ".")
    repeated = sorted(((c, n) for c, n in runs.items() if n >= 2 * SETTLED_RUNS),
                      key=lambda x: -x[1])
    if repeated:
        lines.append(f"Configs with {2 * SETTLED_RUNS}+ runs (their means are settled): "
                     + "; ".join(f"{n} runs of config {c}" for c, n in repeated[:3]) + ".")
    return lines


def settled_note(runs: int, cv: float | None) -> str | None:
    """Said when a config is measured again past the point it tells much."""
    if runs < SETTLED_RUNS:
        return None
    cv_pct = 100 * (cv or 0)
    return (f"this config already has {runs} runs (spread {cv_pct:.1f}% CV): its mean is known "
            f"to about {cv_pct / math.sqrt(runs):.2f}%, and one more run moves it by about "
            f"{cv_pct / math.sqrt(runs + 1):.2f}%. Repeat it only for a question its mean does "
            "not answer; otherwise measure a direction not tried yet")


# -- side by side ---------------------------------------------------------------------


def _delta(a: float, b: float) -> float | None:
    raw_change = comparison(b, a)["gain"]
    return round(raw_change * 100, 2) if raw_change is not None else None


def compare(session: Session, ws: Workspace, job_ids: list[int], filter_: str = "") -> dict:
    """Finished measurements side by side, each metric's change against the
    first: computed here, so the agent quotes it instead of working it out."""
    if not 2 <= len(job_ids) <= 8:
        raise ValueError("compare takes 2 to 8 job ids; the first is the reference")
    rows = measurements(session, ws)
    by = {m.job.id: m for m in rows}
    missing = [j for j in job_ids if j not in by]
    if missing:
        raise LookupError(f"no finished measurement in this workspace for job(s) "
                          f"{', '.join(map(str, missing))}")
    picked = [by[j] for j in job_ids]
    tables = [{k: float(v) for k, v in m.metrics.items()
               if type(v) in (int, float) and math.isfinite(v)} for m in picked]
    keys = sorted(k for k in tables[0] if all(k in t for t in tables)
                  and (not filter_ or filter_ in k))
    first = picked[0]
    changes = [compare_measurements(
        first.evidence, m.evidence, direction=first.evidence.direction,
        reference=first.value if first.qualified else None,
        value=m.value if m.qualified else None,
    ) for m in picked]
    return {
        "reference": str(job_ids[0]),
        "jobs": [{
            "id": str(m.job.id), "config": str(m.job.config_id),
            "deployment": str(m.job.deployment_id) if m.job.deployment_id else None,
            "objective_value": m.value,
            "objective_change_pct": _delta(first.value, m.value)
            if change["gain"] is not None else None,
            "comparison": {**change, "direction": m.evidence.direction, "unit": m.evidence.unit},
            "feasible": m.qualified,
            "for_reference": reference(session, ws, m.job, rows),
        } for m, change in zip(picked, changes, strict=True)],
        "metrics": [{"metric": k, "values": [t[k] for t in tables],
                     "change_pct": [_delta(tables[0][k], t[k]) if c["gain"] is not None else None
                                    for t, c in zip(tables[1:], changes[1:], strict=True)]}
                    for k in keys],
        "missing": len({k for t in tables for k in t if not filter_ or filter_ in k} - set(keys)),
    }


def note_for(session: Session, ws: Workspace, config_id: int) -> str | None:
    """Said beside a new measurement of a config whose mean is already known."""
    values = [m.value for m in measurements(session, ws)
              if m.job.config_id == config_id and m.value is not None]
    return settled_note(len(values), _cv(values))
