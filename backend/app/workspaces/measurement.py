"""The measurement (plan P4, S3): how a dataset is replayed, what is ranked,
which quality tasks guard it, and the checks on those choices.

    {"replay": "timed" | "fixed" | {"timed": {"speed": 1}} | {"fixed": {"concurrency": C}},
     "objective": "<measure>" | {"metric", "direction"},
     "quality": ["gpqa_diamond", {"task", "floor"}],
     "redlines": [{metric, op, value}],
     "equivalent_tpm": false}

The checks never refuse: they say what a choice will and won't measure
(platform.md, Measurement checks). What cannot be compiled at all (a timed
replay of a dataset without timing) is refused by `specs`.

`specs` gives two benchmark specs: the search benchmark every job runs (the
replay) and the final check's (the replay and the quality tasks). Quality
runs take half an hour, so they run on the final check only.
"""

from __future__ import annotations

from typing import Any

from app.db.models import DatasetRecord
from app.evaluation.benchmark_spec import QUALITY_TASKS

DEFAULT_QUALITY = ["gpqa_diamond"]
_LOW_LOAD = ("idle", "moderate")


class MeasurementRefused(ValueError):
    def __init__(self, message: str, problems: list[dict[str, str]] | None = None, *,
                 code: str = "invalid"):
        super().__init__(message)
        self.problems = problems or []
        self.code = code


def replay_of(measurement: dict[str, Any], dataset: DatasetRecord | None) -> tuple[str, int | None]:
    """("timed", None) or ("fixed", C). The default is timed when the dataset
    has timing, else fixed at its C_typ (16 when it has no reading)."""
    raw = measurement.get("replay")
    concurrency = None
    if isinstance(raw, dict):
        if len(raw) != 1 or next(iter(raw)) not in ("timed", "fixed"):
            raise MeasurementRefused("replay is timed or fixed",
                                     [{"path": "/measurement/replay", "message": "unknown"}])
        mode, settings = next(iter(raw.items()))
        settings = settings or {}
        if mode == "timed" and float(settings.get("speed", 1)) != 1:
            raise MeasurementRefused("a timed replay runs at production's own speed (1) in v1",
                                     [{"path": "/measurement/replay/timed/speed",
                                       "message": "only 1"}], code="not_supported")
        if mode == "fixed" and settings.get("concurrency") is not None:
            concurrency = int(settings["concurrency"])
            if concurrency < 1:
                raise MeasurementRefused("concurrency is at least 1", [
                    {"path": "/measurement/replay/fixed/concurrency", "message": "too low"}])
    elif raw in ("timed", "fixed"):
        mode = raw
    elif raw is None:
        mode = "timed" if dataset is not None and dataset.timing else "fixed"
    else:
        raise MeasurementRefused("replay is timed or fixed",
                                 [{"path": "/measurement/replay", "message": "unknown"}])
    if mode == "fixed" and concurrency is None:
        c_typ = (dataset.load or {}).get("c_typ") if dataset is not None else None
        concurrency = max(1, round(float(c_typ))) if c_typ else 16
    return mode, concurrency


def objective_of(measurement: dict[str, Any], mode: str) -> dict[str, Any]:
    raw = measurement.get("objective")
    if raw is None:
        raw = "e2e_latency_ms@p90" if mode == "timed" else "total_tpm_per_gpu"
    if isinstance(raw, str):
        raw = {"metric": raw}
    if not isinstance(raw, dict) or not raw.get("metric"):
        raise MeasurementRefused("objective is a metric name",
                                 [{"path": "/measurement/objective", "message": "invalid"}])
    return {k: v for k, v in raw.items() if k in ("metric", "direction")}


def quality_of(measurement: dict[str, Any]) -> list[dict[str, Any]]:
    raw = measurement.get("quality", DEFAULT_QUALITY)
    out = []
    for i, q in enumerate(raw or []):
        task = q if isinstance(q, str) else (q or {}).get("task")
        if task not in QUALITY_TASKS:
            raise MeasurementRefused(
                f"unknown quality task {task!r}; known: {', '.join(QUALITY_TASKS)}",
                [{"path": f"/measurement/quality/{i}", "message": "unknown task"}])
        floor = None if isinstance(q, str) else q.get("floor")
        out.append({"task": task, "floor": floor})
    return out


# A timed replay longer than the grant over this is too long to compare
# configs on: the search measures a start, a few candidates, and repeats.
_RUNS_PER_GRANT = 8


def _fewer(requests: int, minutes: float, hours: float) -> int:
    return max(50, int(requests * (hours * 60 / _RUNS_PER_GRANT) / minutes) // 50 * 50)


def _may_share(a: DatasetRecord, b: DatasetRecord) -> bool:
    """Whether two online samples may hold the same requests: the same
    replica, frozen within the window either sampled."""
    on_a, on_b = (a.origin or {}).get("online") or {}, (b.origin or {}).get("online") or {}
    if not on_a or on_a.get("endpoint") != on_b.get("endpoint"):
        return False
    if a.frozen_at is None or b.frozen_at is None:
        return True
    hours = max(float(on_a.get("window_hours") or 24), float(on_b.get("window_hours") or 24))
    return abs((a.frozen_at - b.frozen_at).total_seconds()) < hours * 3600


def checks(dataset: DatasetRecord | None, measurement: dict[str, Any], *,
           hours: float | None = None,
           search: list[DatasetRecord] | tuple = ()) -> list[dict[str, Any]]:
    """What the platform says about these choices. Never a refusal."""
    out: list[dict[str, Any]] = []
    for row in search:
        if dataset is not None and row.id != dataset.id and _may_share(row, dataset):
            out.append({"level": "warn", "code": "search_overlaps_validation",
                        "message": f"Search dataset {row.id} was sampled from the same replica "
                                   "within the validation dataset's window, so they may share "
                                   "requests: the final check would then not be held out.",
                        "suggest": [f"dataset:{row.id}"]})
    try:
        mode, concurrency = replay_of(measurement, dataset)
        objective = objective_of(measurement, mode)
    except MeasurementRefused:
        return out
    load = (dataset.load if dataset is not None else None) or {"category": "unclear"}
    category = load.get("category") or "unclear"
    metric = str(objective["metric"])
    if dataset is not None and mode == "timed" and not dataset.timing:
        out.append({"level": "error", "code": "timed_needs_timing",
                    "message": "This dataset has no timing, so it cannot be replayed timed. "
                               "Use a fixed concurrency.",
                    "suggest": ["fixed"]})
    if mode == "timed" and category in _LOW_LOAD and "tpm" in metric:
        out.append({"level": "warn", "code": "tpm_on_timed_low_load",
                    "message": "The request schedule fixes how many tokens are sent, so TPM "
                               "barely moves. Tune on end-to-end latency, or turn on "
                               "equivalent_tpm.",
                    "suggest": ["e2e_latency_ms@p90", "equivalent_tpm"]})
    if measurement.get("equivalent_tpm"):
        out.append({"level": "note", "code": "equivalent_tpm_surrogate",
                    "message": "equivalent_tpm stands in for throughput at production's "
                               "concurrency. It is not the TPM production will see."})
    c_typ = load.get("c_typ")
    if mode == "fixed" and c_typ and concurrency and not (
        float(c_typ) / 2 <= concurrency <= 2 * float(c_typ)
    ):
        out.append({"level": "warn", "code": "concurrency_off_traffic",
                    "message": f"Concurrency {concurrency} is a load production doesn't run "
                               f"at: its typical number of requests in flight is {c_typ:g}.",
                    "suggest": [f"fixed:{max(1, round(float(c_typ)))}"]})
    minutes = ((dataset.summary or {}).get("replay_minutes") if dataset is not None else None)
    if mode == "timed" and minutes and hours and minutes > hours * 60 / _RUNS_PER_GRANT:
        fits = int(hours * 60 // minutes)
        out.append({"level": "warn", "code": "timed_replay_long",
                    "message": f"One timed replay of this dataset takes {minutes:g} minutes, so "
                               f"a {hours:g}-hour run measures about {fits} config(s). Sample "
                               "fewer requests, or replay at a fixed concurrency.",
                    "suggest": [f"requests:{_fewer(dataset.requests, minutes, hours)}", "fixed"]})
    if dataset is not None and "synthetic" not in (dataset.origin or {}) and category == "unclear":
        out.append({"level": "note", "code": "load_unclear",
                    "message": "The traffic's load reading is unclear, so nothing here says "
                               "which replay fits it best. Your choice stands."})
    return out


def specs(dataset: DatasetRecord,
          measurement: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The search benchmark's spec, and the final check's (None without
    quality tasks)."""
    if measurement.get("equivalent_tpm"):
        raise MeasurementRefused("equivalent_tpm comes with the equivalent throughput measure",
                                 [{"path": "/measurement/equivalent_tpm",
                                   "message": "not available yet"}], code="not_supported")
    mode, concurrency = replay_of(measurement, dataset)
    if mode == "timed" and not dataset.timing:
        raise MeasurementRefused("this dataset has no timing: replay it at a fixed concurrency",
                                 [{"path": "/measurement/replay", "message": "timed unavailable"}])
    synthetic = (dataset.origin or {}).get("synthetic")
    if synthetic:
        search: dict[str, Any] = {
            "kind": "sweep", "input_tokens": synthetic["input_tokens"],
            "output_tokens": synthetic["output_tokens"], "concurrencies": [concurrency or 16],
            "requests_per_concurrency": max(1, synthetic["requests"] // (concurrency or 16)),
            "report_level": "fixed", "fixed_level": concurrency or 16,
        }
    else:
        if not dataset.frozen_name:
            raise MeasurementRefused("the dataset is not frozen yet",
                                     [{"path": "/workload", "message": dataset.status}],
                                     code="state_conflict")
        search = {"kind": "replay", "dataset_frozen": dataset.frozen_name, "requests": 0,
                  "schedule": "timed" if mode == "timed" else "closed"}
        if mode == "fixed":
            search["concurrency"] = concurrency
    quality = quality_of(measurement)
    final = None
    if quality:
        final = {**search, "quality": {"tasks": [q["task"] for q in quality]}}
    return search, final
