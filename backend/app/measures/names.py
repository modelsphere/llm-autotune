"""Spellings for pre-catalogue objectives. No arithmetic or operating-point selection."""

from app.evaluation.point_values import (
    BFCL,
    LEGACY_OPENCOMPASS_TASKS,
    OPENCOMPASS_TASKS,
    SWEEP,
    TOKEN_DIRECTIONS,
)
from app.measures.catalog import PROMPT_BUCKETS

FAMILIES = (
    SWEEP,
    "perf_guidellm",
    "replay",
    BFCL,
    "opencompass",
    "agentic",
    "functional_acceptance",
    "tool_call_success",
    "hallucination",
    "case_truncation",
)


def family_of(
    module: str, replay_names: tuple[str, ...] = (), aliases: dict[str, str] | None = None
) -> str:
    """Resolve deployment-specific module names before looking up historical keys."""
    if module in ("replay", *replay_names):
        return "replay"
    mapped = (aliases or {}).get(module, module)
    return mapped if mapped in FAMILIES else "unknown"


KINDS = {
    "perf_guidellm_sweep": "sweep",
    "perf_guidellm": "single",
    "replay": "replay",
    "bfcl_v4": "bfcl",
}


def _identity(*names):
    return {k: k for k in names}


def _latencies(*metrics, stats=("mean", "p50", "p90", "p99")):
    return {f"{metric}_ms@{stat}": f"{metric}_{stat}_ms" for metric in metrics for stat in stats}


def _throughput(*directions):
    return _identity(*(d + "_tpm" + suffix for d in directions for suffix in ("", "_per_gpu")))


_GUIDE = {
    **_throughput("input", "output", "total"),
    **_latencies("ttft", "tpot", "itl"),
    **_identity(
        "request_rate",
        "error_rate",
        "requests_total",
        "requests_completed",
        "requests_failed",
        "prompt_tokens_mean",
        "completion_tokens_mean",
    ),
    "concurrency": "reported_concurrency",
    "success_rate": "uptime",
    "request_output_tps@mean": "request_output_tps",
    "window_s": "duration_seconds",
}
_COUNTS = {
    "requests_total": "total_requests",
    "requests_completed": "completed_requests",
    "requests_failed": "error_requests",
}
_BFCL_TASKS = (
    "simple_python",
    "multiple",
    "parallel",
    "irrelevance",
    "multi_turn_base",
    "multi_turn_long_context",
)
_NAMES = {
    "perf_guidellm": _GUIDE,
    SWEEP: {**_GUIDE, "meets_slo": "meets_slo"},
    BFCL: {
        **_throughput("input", "output", "total"),
        # Historical ttft_ms was time to answer. The new /ttft is time to generation.
        **_latencies("ttft", stats=("p50", "p90", "p99")),
        **_identity(
            "cache_hit_rate",
            "passed_cases_per_hour",
            "case_count",
            "ttft_coverage",
            "input_usage_coverage",
            "output_usage_coverage",
            "cache_usage_coverage",
            "active_cases_peak",
            "active_http_peak",
            "http_attempt_count",
            "request_error_count",
            "retry_count",
            "infra_error_count",
        ),
        "e2e_latency_ms@p90": "request_e2e_p90_ms",
        "request_rate": "successful_request_rps",
        "window_s": "generation_wall_seconds",
        "accuracy[overall]": "accuracy",
        **{f"accuracy[{task}]": f"accuracy_{task}" for task in _BFCL_TASKS},
    },
    "replay": {
        **_throughput(*TOKEN_DIRECTIONS),
        **_latencies("ttft"),
        **{
            f"request_{phase}_tps@{stat}": f"{name}_tps_{stat}"
            for stat in ("mean", "p10", "p50", "p90")
            for phase, name in (("output", "output"), ("prefill", "input"))
        },
        **{
            f"ttft_ms@{stat}[{b}]": f"ttft_{b}_{'avg' if stat == 'mean' else stat}_ms"
            for b in PROMPT_BUCKETS
            for stat in ("mean", "p50", "p90")
        },
        **{f"prompt_bucket_requests[{b}]": f"ttft_{b}_count" for b in PROMPT_BUCKETS},
        **{f"e2e_latency_ms@{stat}": f"total_time_{stat}_ms" for stat in ("p50", "p90", "p99")},
        **_identity(
            "request_rate",
            "error_rate",
            "unfinished_rate",
            "truncated_rate",
            "not_started_rate",
            "requests_runaway",
            "cache_hit_rate",
            "score_per_gpu",
        ),
        **_COUNTS,
        "concurrency": "reported_concurrency",
        "success_rate": "uptime",
        "requests_completed": "successful_requests",
        "requests_not_started": "not_started_requests",
        "requests_unfinished": "unfinished_requests",
        "requests_truncated": "finish_reason_length_count",
        "window_s": "wall_time_s",
        "prompt_tokens_mean": "avg_prompt_tokens",
        "completion_tokens_mean": "avg_completion_tokens",
        "answer_quality_rate": "judge_good_acc_rate",
        "hallucination_rate": "judge_halluc_clear_rate",
        "poor_answer_rate": "judge_poor_rate",
    },
    "opencompass": {
        **_latencies("ttft", "tpot", stats=("mean",)),
        "request_output_tps@mean": "output_tps",
        "output_tpm": "output_tpm",
        **{f"accuracy[{task}]": f"accuracy[{task}]" for task in OPENCOMPASS_TASKS},
    },
    "agentic": {
        "success_rate": "uptime",
        "error_rate": "error_rate",
        "requests_total": "total_queries",
        "requests_failed": "errored_queries",
        "requests_unfinished": "incomplete_queries",
    },
    "functional_acceptance": _identity("pass_rate"),
    "tool_call_success": {
        **_COUNTS,
        "requests_truncated": "truncated_requests",
        "tool_call_success_rate": "valid_response_rate",
        "error_rate": "error_rate",
    },
    "hallucination": {**_COUNTS, "hallucination_rate": "hallucination_rate"},
    "case_truncation": {
        "requests_total": "total_requests",
        "error_rate": "error_rate",
        "long_output_completion_rate": "completion_ratio",
        "truncated_rate": "truncation_rate",
    },
}


def measure_names(family, params, fields):
    names = {"score": "score", **_NAMES.get(family, {})}
    if family == "replay" and params.get("schedule") == "timed":
        names = {k: v for k, v in names.items() if "_tpm" not in k and k != "concurrency"}
        names["e2e_latency_ms@p90"] = "e2e_p90_ms"
    if family == "opencompass":
        # An archived task is only available when recorded or explicitly declared.
        declared = params.get("selected_benchmarks") or params.get("datasets") or []
        legacy = (task for task in LEGACY_OPENCOMPASS_TASKS if task in fields)
        for task in (*declared, *legacy):
            names[f"accuracy[{task}]"] = f"accuracy[{task}]"
    return names
