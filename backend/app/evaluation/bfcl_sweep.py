"""BFCL scan plans and selection shared by reports and plugins."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Concurrency = Annotated[int, Field(strict=True, ge=1, le=128)]

# Matches LLMBench's BFCL scan cap (48h Dramatiq actor limit minus 1h headroom).
BFCL_SCAN_MAX_SECONDS = 47 * 3600
BFCL_SCAN_METRIC_KEYS = frozenset({
    "reported_concurrency", "sweep_complete", "sweep_canceled", "sweep_timed_out",
    "sweep_points_attempted", "sweep_points_completed", "sweep_points_planned",
    "sweep_stop_reason",
})


class BFCLSweepPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["linear"] = "linear"
    min: Concurrency
    max: Concurrency
    points: int = Field(default=5, strict=True, ge=2, le=16)

    @model_validator(mode="after")
    def validate_range(self):
        if self.max - self.min + 1 < self.points:
            raise ValueError("the range must contain at least points distinct integers")
        return self

    def resolved(self) -> list[int]:
        denominator = self.points - 1
        return [self.min + (2 * i * (self.max - self.min) + denominator) // (2 * denominator)
                for i in range(self.points)]

    def snapshot(self) -> dict:
        return {**self.model_dump(), "resolved_concurrencies": self.resolved(),
                "sampling_version": 1}


def bfcl_levels(metrics: dict, key: str) -> list[dict]:
    """Recover all points from the platform's lossless flattened metrics."""
    levels: dict[int, dict] = {}
    prefix = f"{key}."
    for name, value in metrics.items():
        if not name.startswith(prefix):
            continue
        match = re.fullmatch(r"c(\d+)\.(.+)", name[len(prefix):])
        if match:
            levels.setdefault(int(match[1]), {})[match[2]] = value
    return [{"concurrency": c, "metrics": {k: v for k, v in values.items() if k != "error"},
             "error": str(values.get("error") or "")} for c, values in sorted(levels.items())]


def select_bfcl_level(metrics: dict, report: dict, floors: dict | None = None) -> dict | None:
    """Compatibility view of the shared judgement, preserving the original level payload."""
    from app.evaluation.track_metrics import evaluate_track

    key = str(report.get("module") or report.get("module_name") or "bfcl_v4")
    evidence = {k: v for k, v in metrics.items() if k.startswith(key + ".")}
    limits = {k: v for k, v in (floors or {}).items() if k.startswith((key + ".", key + "/"))}
    verdict = evaluate_track(evidence, [dict(report, module=key)], None, "", limits)
    selected = verdict["selected"].get(key)
    if verdict["failures"] or not selected:
        return None
    levels = bfcl_levels(metrics, key) or bfcl_levels(verdict["metrics"], key)
    return next((p for p in levels if p["concurrency"] == selected["concurrency"]), None)
